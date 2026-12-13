"""Async Google Vertex AI Gemini chat client using Service Account RS256 JWT (no heavy SDK)."""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Sequence

import httpx
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding

logger = logging.getLogger("ai_analyst.vertex")


class VertexAIError(RuntimeError):
    """Raised when Google Vertex AI request fails across configured models."""


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def normalize_pem_private_key(raw_pk: str) -> bytes:
    """Normalize standard PEM keys as well as single-line/escaped keys (n8n googleApi JSON)."""
    body = (
        raw_pk.replace("-----BEGIN PRIVATE KEY-----", "")
        .replace("-----END PRIVATE KEY-----", "")
        .replace("\\n", "")
        .replace("\n", "")
        .replace("\r", "")
        .replace(" ", "")
        .strip()
    )
    lines = [body[i : i + 64] for i in range(0, len(body), 64)]
    pem = "-----BEGIN PRIVATE KEY-----\n" + "\n".join(lines) + "\n-----END PRIVATE KEY-----\n"
    return pem.encode("ascii")


def _infer_project_from_email(email: str) -> str:
    m = re.search(r"@([a-z0-9-]+)\.iam\.gserviceaccount\.com$", email.strip().lower())
    return m.group(1) if m else ""


@dataclass(slots=True)
class VertexConfig:
    credentials_path: str = ""
    project_id: str = ""
    location: str = "global"
    model: str = "gemini-3-flash-preview"
    fallback_models: tuple[str, ...] = ("gemini-2.5-flash", "gemini-3.1-pro-preview")
    temperature: float = 0.25
    max_output_tokens: int = 1600
    timeout_seconds: float = 35.0

    @classmethod
    def from_env(cls) -> VertexConfig:
        cred_path = (
            os.getenv("GOOGLE_APPLICATION_CREDENTIALS")
            or os.getenv("VERTEX_SA_PATH")
            or "/app/secrets/vertex_sa.json"
        ).strip()
        project_id = (
            os.getenv("VERTEX_PROJECT_ID")
            or os.getenv("GOOGLE_CLOUD_PROJECT")
            or ""
        ).strip()
        location = (os.getenv("VERTEX_LOCATION") or "global").strip()
        model = (os.getenv("VERTEX_MODEL") or "gemini-3-flash-preview").strip()
        fb_raw = (os.getenv("VERTEX_FALLBACK_MODELS") or "gemini-3-flash-preview,gemini-2.5-flash,gemini-3.1-pro-preview").strip()
        fallbacks: list[str] = []
        for item in fb_raw.split(","):
            s = item.strip()
            if s and s != model and s not in fallbacks:
                fallbacks.append(s)
        return cls(
            credentials_path=cred_path,
            project_id=project_id,
            location=location,
            model=model,
            fallback_models=tuple(fallbacks),
        )


@dataclass(slots=True)
class VertexReply:
    text: str
    model: str
    tokens_in: int = 0
    tokens_out: int = 0
    latency_ms: int = 0


class VertexChatClient:
    """Lightweight async Google Vertex AI generateContent client with JWT OAuth2 token caching."""

    def __init__(self, cfg: VertexConfig | None = None) -> None:
        self.cfg = cfg or VertexConfig.from_env()
        self._sa_email: str = ""
        self._sa_pem: bytes = b""
        self._token_uri: str = "https://oauth2.googleapis.com/token"
        self._project_id: str = self.cfg.project_id
        self._token: str = ""
        self._token_exp: float = 0.0
        self._token_lock = asyncio.Lock()
        self._client: httpx.AsyncClient | None = None
        self._load_error: str = ""
        self._load_credentials()

    def _load_credentials(self) -> None:
        p = Path(self.cfg.credentials_path) if self.cfg.credentials_path else None
        if p is None or not p.exists():
            self._load_error = f"missing_credentials:{self.cfg.credentials_path}"
            return
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            self._sa_email = str(data.get("client_email") or data.get("email") or "").strip()
            raw_pk = str(data.get("private_key") or data.get("privateKey") or "").strip()
            if raw_pk:
                self._sa_pem = normalize_pem_private_key(raw_pk)
            if not self._project_id:
                self._project_id = str(data.get("project_id") or "").strip() or _infer_project_from_email(
                    self._sa_email
                )
            if data.get("token_uri"):
                self._token_uri = str(data["token_uri"]).strip()
            if not (self._sa_email and self._sa_pem and self._project_id):
                self._load_error = "incomplete_credentials"
            else:
                self._load_error = ""
        except Exception as exc:
            self._load_error = f"credentials_parse_error:{type(exc).__name__}"

    @property
    def is_configured(self) -> bool:
        if not (self._sa_email and self._sa_pem and self._project_id):
            # Re-check on disk in case vertex_sa.json was mounted after startup
            self._load_credentials()
        return bool(self._sa_email and self._sa_pem and self._project_id)

    @property
    def status_detail(self) -> str:
        if self.is_configured:
            return "ready"
        return self._load_error or "not_configured"

    def _get_http(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(
                timeout=httpx.Timeout(self.cfg.timeout_seconds, connect=10.0),
                limits=httpx.Limits(max_connections=10, max_keepalive_connections=4),
            )
        return self._client

    async def aclose(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    async def _get_access_token(self) -> str:
        now = time.time()
        if self._token and now < self._token_exp - 90:
            return self._token
        async with self._token_lock:
            now = time.time()
            if self._token and now < self._token_exp - 90:
                return self._token
            if not self.is_configured:
                raise VertexAIError(f"Vertex AI not configured ({self.status_detail})")

            pk = serialization.load_pem_private_key(self._sa_pem, password=None)
            iat = int(now)
            header = {"alg": "RS256", "typ": "JWT"}
            payload = {
                "iss": self._sa_email,
                "scope": "https://www.googleapis.com/auth/cloud-platform",
                "aud": self._token_uri,
                "iat": iat,
                "exp": iat + 3600,
            }
            signing_input = f"{_b64url(json.dumps(header).encode())}.{_b64url(json.dumps(payload).encode())}"
            sig = pk.sign(signing_input.encode("ascii"), padding.PKCS1v15(), hashes.SHA256())
            assertion = f"{signing_input}.{_b64url(sig)}"

            resp = await self._get_http().post(
                self._token_uri,
                data={
                    "grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer",
                    "assertion": assertion,
                },
                timeout=12.0,
            )
            if resp.status_code != 200:
                raise VertexAIError(f"OAuth2 token exchange failed HTTP {resp.status_code}")
            tok = resp.json()
            self._token = str(tok["access_token"])
            self._token_exp = now + int(tok.get("expires_in", 3600))
            return self._token

    def _endpoint_url(self, model: str, location: str) -> str:
        loc = location or "global"
        host = "aiplatform.googleapis.com" if loc == "global" else f"{loc}-aiplatform.googleapis.com"
        return (
            f"https://{host}/v1/projects/{self._project_id}"
            f"/locations/{loc}/publishers/google/models/{model}:generateContent"
        )

    async def generate_chat(
        self,
        *,
        system_instruction: str,
        messages: Sequence[dict[str, str]],
        max_output_tokens: int | None = None,
    ) -> VertexReply:
        token = await self._get_access_token()

        contents: list[dict[str, Any]] = []
        for m in messages:
            role = "model" if str(m.get("role") or "").lower() in ("assistant", "model") else "user"
            txt = str(m.get("content") or "").strip()
            if not txt:
                continue
            contents.append({"role": role, "parts": [{"text": txt}]})
        if not contents:
            raise VertexAIError("No user message provided")

        candidate_models: list[tuple[str, str]] = []
        primary_loc = self.cfg.location or "global"
        for mdl in (self.cfg.model, *self.cfg.fallback_models):
            if mdl and (primary_loc, mdl) not in candidate_models:
                candidate_models.append((primary_loc, mdl))
        if primary_loc != "global":
            for mdl in (self.cfg.model, *self.cfg.fallback_models):
                if mdl and ("global", mdl) not in candidate_models:
                    candidate_models.append(("global", mdl))

        last_err = ""
        for loc, mdl in candidate_models:
            gen_cfg: dict[str, Any] = {
                "temperature": self.cfg.temperature,
                "maxOutputTokens": max_output_tokens or self.cfg.max_output_tokens,
            }
            if "gemini-3" in mdl or "2.5" in mdl:
                gen_cfg["thinkingConfig"] = {"thinkingBudget": 256}

            body: dict[str, Any] = {
                "systemInstruction": {"parts": [{"text": system_instruction}]},
                "contents": contents,
                "generationConfig": gen_cfg,
            }
            url = self._endpoint_url(mdl, loc)
            t0 = time.perf_counter()
            try:
                resp = await self._get_http().post(
                    url,
                    json=body,
                    headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
                )
                latency_ms = int((time.perf_counter() - t0) * 1000)
                if resp.status_code == 400 and "thinkingConfig" in gen_cfg:
                    body["generationConfig"].pop("thinkingConfig", None)
                    t0 = time.perf_counter()
                    resp = await self._get_http().post(
                        url,
                        json=body,
                        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
                    )
                    latency_ms = int((time.perf_counter() - t0) * 1000)

                if resp.status_code in (404, 429, 500, 502, 503, 504):
                    last_err = f"{loc}/{mdl} HTTP {resp.status_code}"
                    logger.warning("Vertex fallback triggered: %s", last_err)
                    continue
                if resp.status_code != 200:
                    last_err = f"{loc}/{mdl} HTTP {resp.status_code}: {resp.text[:200]}"
                    raise VertexAIError(last_err)

                data = resp.json()
                cands = data.get("candidates") or []
                parts = (cands[0].get("content") or {}).get("parts") or [] if cands else []
                text = "".join(
                    str(p.get("text") or "")
                    for p in parts
                    if isinstance(p, dict) and not p.get("thought")
                ).strip()
                if not text:
                    last_err = f"{loc}/{mdl} returned empty text"
                    continue
                usage = data.get("usageMetadata") or {}
                return VertexReply(
                    text=text,
                    model=mdl,
                    tokens_in=int(usage.get("promptTokenCount") or 0),
                    tokens_out=int(usage.get("candidatesTokenCount") or 0),
                    latency_ms=latency_ms,
                )
            except VertexAIError:
                raise
            except Exception as exc:
                last_err = f"{loc}/{mdl} {type(exc).__name__}: {exc}"
                logger.warning("Vertex request exception: %s", last_err)
                continue

        raise VertexAIError(last_err or "Vertex AI unavailable")
