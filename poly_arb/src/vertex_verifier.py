"""Async Google Vertex AI formal-logic implication/mutex verifier (RS256 JWT, zero secret leaks)."""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Awaitable, Callable

import httpx
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding

from .config import VertexVerifierConfig
from .pair_discovery import CandidatePair

logger = logging.getLogger("poly_arb.vertex")

VALID_RELATIONS = frozenset({"IMPLICATION_A_TO_B", "IMPLICATION_B_TO_A", "MUTEX", "NONE"})

SYSTEM_PROMPT = """You are a strict formal-logic and Polymarket Resolution Criteria auditor.
You receive two binary prediction markets (Market A and Market B) with their exact questions,
resolution criteria descriptions, and end dates.

Your task is to determine whether there is a 100% MATHEMATICAL logical relationship between them:
1. "IMPLICATION_A_TO_B": Market A resolving YES strictly and mathematically GUARANTEES Market B resolves YES
   under EVERY possible scenario and edge case of both resolution rules.
2. "IMPLICATION_B_TO_A": Market B resolving YES strictly and mathematically GUARANTEES Market A resolves YES
   under EVERY possible scenario and edge case of both resolution rules.
3. "MUTEX": Market A resolving YES and Market B resolving YES are strictly MUTUALLY EXCLUSIVE (it is
   mathematically IMPOSSIBLE for both A=YES and B=YES to happen simultaneously).
4. "NONE": Anything else — including mere high correlation, different oracles/price feeds (e.g., Binance vs
   Coinbase, CoinGecko vs Chainlink), different timezones/cutoff timestamps, ambiguous wording, or edge cases
   where one market could void/resolve differently from the other.

CRITICAL SAFETY RULES:
- Verify that both markets use compatible/identical resolution sources (oracles), dates, and timezones.
- If there is ANY loophole, oracle mismatch, timezone difference, or edge case -> return strict_entailment=false,
  relation_type="NONE".
- Only set strict_entailment=true and confidence >= 0.95 when the logical entailment or mutual exclusion is
  mathematically airtight (e.g., same asset & oracle "hit $110k by Dec 31" => "hit $100k by Dec 31", or
  same event "occur by Dec 20" => "occur by Dec 31", or same tournament "win championship" => "reach finals").

Respond ONLY with a single JSON object matching this exact schema:
{
  "relation_type": "IMPLICATION_A_TO_B" | "IMPLICATION_B_TO_A" | "MUTEX" | "NONE",
  "strict_entailment": true | false,
  "same_oracle": true | false,
  "confidence": 0.0,
  "reason": "short factual justification <= 220 chars"
}"""


class VertexVerifierError(RuntimeError):
    """Raised when Vertex AI verification fails across configured models."""


@dataclass(slots=True)
class PairVerificationResult:
    relation_type: str  # IMPLICATION_A_TO_B | IMPLICATION_B_TO_A | MUTEX | NONE
    strict_entailment: bool
    same_oracle: bool
    confidence: float
    reason: str
    model_name: str
    tokens_in: int = 0
    tokens_out: int = 0
    latency_ms: int = 0

    @property
    def is_accepted(self) -> bool:
        return (
            self.strict_entailment
            and self.same_oracle
            and self.confidence >= 0.95
            and self.relation_type in ("IMPLICATION_A_TO_B", "IMPLICATION_B_TO_A", "MUTEX")
        )


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _normalize_pem_private_key(raw_pk: str) -> bytes:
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


def parse_verifier_json(raw_text: str, *, model_name: str, tokens_in: int = 0, tokens_out: int = 0, latency_ms: int = 0) -> PairVerificationResult:
    """Safely parse and validate Vertex AI JSON output with conservative defaults."""
    txt = (raw_text or "").strip()
    if txt.startswith("```"):
        txt = re.sub(r"^```(?:json)?\s*", "", txt, flags=re.IGNORECASE)
        txt = re.sub(r"\s*```$", "", txt)

    parsed: dict[str, Any] | None = None
    try:
        obj = json.loads(txt)
        if isinstance(obj, dict):
            parsed = obj
    except json.JSONDecodeError:
        m = re.search(r"\{.*\}", txt, flags=re.DOTALL)
        if m:
            try:
                obj = json.loads(m.group(0))
                if isinstance(obj, dict):
                    parsed = obj
            except json.JSONDecodeError:
                parsed = None

    if parsed is None:
        return PairVerificationResult(
            relation_type="NONE",
            strict_entailment=False,
            same_oracle=False,
            confidence=0.0,
            reason="malformed_llm_json",
            model_name=model_name,
            tokens_in=tokens_in,
            tokens_out=tokens_out,
            latency_ms=latency_ms,
        )

    rel = str(parsed.get("relation_type") or "NONE").strip().upper()
    if rel not in VALID_RELATIONS:
        rel = "NONE"

    strict_ent = bool(parsed.get("strict_entailment") is True)
    same_oracle = bool(parsed.get("same_oracle") is True)
    try:
        conf = max(0.0, min(1.0, float(parsed.get("confidence", 0.0))))
    except (TypeError, ValueError):
        conf = 0.0

    if rel == "NONE":
        strict_ent = False

    reason = str(parsed.get("reason") or "").strip()[:300]
    return PairVerificationResult(
        relation_type=rel,
        strict_entailment=strict_ent,
        same_oracle=same_oracle,
        confidence=round(conf, 4),
        reason=reason,
        model_name=model_name,
        tokens_in=tokens_in,
        tokens_out=tokens_out,
        latency_ms=latency_ms,
    )


def build_pair_user_prompt(pair: CandidatePair) -> str:
    ma = pair.market_a
    mb = pair.market_b
    return (
        f"Market A:\n"
        f"- Event: {ma.event_title}\n"
        f"- Question: {ma.question}\n"
        f"- End Date (UTC): {ma.end_date}\n"
        f"- Resolution Criteria: {ma.description[:1400]}\n\n"
        f"Market B:\n"
        f"- Event: {mb.event_title}\n"
        f"- Question: {mb.question}\n"
        f"- End Date (UTC): {mb.end_date}\n"
        f"- Resolution Criteria: {mb.description[:1400]}\n\n"
        f"Evaluate whether Market A and Market B satisfy IMPLICATION_A_TO_B (A=YES => B=YES), "
        f"IMPLICATION_B_TO_A (B=YES => A=YES), MUTEX (cannot both be YES), or NONE."
    )


class VertexPairVerifier:
    """Async Vertex AI structured JSON verifier using Service Account RS256 JWT."""

    def __init__(
        self,
        cfg: VertexVerifierConfig,
        *,
        transport_override: Callable[[CandidatePair], Awaitable[PairVerificationResult]] | None = None,
    ) -> None:
        self.cfg = cfg
        self._transport_override = transport_override
        self._sa_email: str = ""
        self._sa_pem: bytes = b""
        self._token_uri: str = "https://oauth2.googleapis.com/token"
        self._project_id: str = cfg.project_id
        self._token: str = ""
        self._token_exp: float = 0.0
        self._token_lock = asyncio.Lock()
        self._client: httpx.AsyncClient | None = None
        self._load_error: str = ""
        if transport_override is None:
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
                self._sa_pem = _normalize_pem_private_key(raw_pk)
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
        if self._transport_override is not None:
            return True
        if not (self._sa_email and self._sa_pem and self._project_id):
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
                limits=httpx.Limits(max_connections=8, max_keepalive_connections=4),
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
                raise VertexVerifierError(f"Vertex AI not configured ({self.status_detail})")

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
                raise VertexVerifierError(f"OAuth2 token exchange failed HTTP {resp.status_code}")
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

    async def verify_pair(self, pair: CandidatePair) -> PairVerificationResult:
        """Call Vertex AI to verify strict mathematical entailment or mutual exclusion for one pair."""
        if self._transport_override is not None:
            return await self._transport_override(pair)

        token = await self._get_access_token()
        user_prompt = build_pair_user_prompt(pair)

        candidate_models: list[tuple[str, str]] = []
        primary_loc = self.cfg.location or "global"
        for mdl in (self.cfg.model, *self.cfg.fallback_models):
            if mdl and (primary_loc, mdl) not in candidate_models:
                candidate_models.append((primary_loc, mdl))
        if primary_loc != "global":
            for mdl in (self.cfg.model, *self.cfg.fallback_models):
                if mdl and ("global", mdl) not in candidate_models:
                    candidate_models.append(("global", mdl))

        response_schema: dict[str, Any] = {
            "type": "OBJECT",
            "properties": {
                "relation_type": {
                    "type": "STRING",
                    "enum": ["IMPLICATION_A_TO_B", "IMPLICATION_B_TO_A", "MUTEX", "NONE"],
                },
                "strict_entailment": {"type": "BOOLEAN"},
                "same_oracle": {"type": "BOOLEAN"},
                "confidence": {"type": "NUMBER"},
                "reason": {"type": "STRING"},
            },
            "required": ["relation_type", "strict_entailment", "same_oracle", "confidence", "reason"],
        }

        last_err = ""
        for loc, mdl in candidate_models:
            gen_cfg: dict[str, Any] = {
                "temperature": self.cfg.temperature,
                "maxOutputTokens": max(1024, int(self.cfg.max_output_tokens)),
                "responseMimeType": "application/json",
                "responseSchema": response_schema,
            }
            if "gemini-3" in mdl or "2.5" in mdl:
                gen_cfg["thinkingConfig"] = {"thinkingBudget": 128}

            body: dict[str, Any] = {
                "systemInstruction": {"parts": [{"text": SYSTEM_PROMPT}]},
                "contents": [{"role": "user", "parts": [{"text": user_prompt}]}],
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
                if resp.status_code == 400 and ("thinkingConfig" in gen_cfg or "responseSchema" in gen_cfg):
                    body["generationConfig"].pop("thinkingConfig", None)
                    body["generationConfig"].pop("responseSchema", None)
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
                    last_err = f"{loc}/{mdl} HTTP {resp.status_code}"
                    raise VertexVerifierError(last_err)

                data = resp.json()
                cands = data.get("candidates") or []
                parts = (cands[0].get("content") or {}).get("parts") or [] if cands else []
                text = "".join(
                    str(p.get("text") or "")
                    for p in parts
                    if isinstance(p, dict) and not p.get("thought")
                ).strip()
                if not text:
                    last_err = f"{loc}/{mdl} empty_text"
                    continue
                usage = data.get("usageMetadata") or {}
                parsed_res = parse_verifier_json(
                    text,
                    model_name=mdl,
                    tokens_in=int(usage.get("promptTokenCount") or 0),
                    tokens_out=int(usage.get("candidatesTokenCount") or 0),
                    latency_ms=latency_ms,
                )
                if parsed_res.reason == "malformed_llm_json":
                    last_err = f"{loc}/{mdl} malformed_llm_json"
                    logger.warning("Vertex malformed JSON from %s/%s; trying fallback", loc, mdl)
                    continue
                return parsed_res
            except VertexVerifierError:
                raise
            except Exception as exc:
                last_err = f"{loc}/{mdl} {type(exc).__name__}"
                logger.warning("Vertex verifier exception: %s", last_err)
                continue

        raise VertexVerifierError(last_err or "Vertex AI unavailable")
