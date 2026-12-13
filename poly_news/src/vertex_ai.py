from __future__ import annotations

import asyncio
import base64
import json
import logging
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping, Sequence

import httpx
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding

from .config import VertexConfig

logger = logging.getLogger(__name__)

VALID_EVENT_TYPES = frozenset({"CONFIRMED_RESOLUTION", "STRONG_CATALYST", "RUMOR_OR_OPINION", "IRRELEVANT"})
VALID_SIDES = frozenset({"YES", "NO", "NONE"})
HARD_BLOCK_SKEPTIC_FLAGS = frozenset({"STALE_PRICE_POTENTIAL", "LONG_TIMEFRAME_RISK"})


def get_blocking_skeptic_flags(risk_flags: Sequence[str] | None) -> list[str]:
    """Return any Stage 2 risk flags that must hard-block trade entry regardless of formal edge."""
    blocked: list[str] = []
    for flag in risk_flags or ():
        norm = str(flag or "").strip().upper()
        if not norm:
            continue
        if norm in HARD_BLOCK_SKEPTIC_FLAGS or any(b in norm for b in HARD_BLOCK_SKEPTIC_FLAGS):
            blocked.append(norm)
    return blocked

_JSON_FENCE_RE = re.compile(r"```(?:json)?\s*(\{.*?\})\s*```", re.DOTALL | re.IGNORECASE)


class VertexAIError(RuntimeError):
    """Raised when Vertex AI cannot return a valid response across configured models."""


@dataclass(slots=True)
class LLMUsage:
    model_name: str
    tokens_in: int = 0
    tokens_out: int = 0
    thinking_tokens: int = 0
    est_cost_usd: float = 0.0
    latency_ms: int = 0
    used_grounding: bool = False


@dataclass(slots=True)
class Stage1Verdict:
    event_type: str  # CONFIRMED_RESOLUTION | STRONG_CATALYST | RUMOR_OR_OPINION | IRRELEVANT
    affected_side: str  # YES | NO | NONE
    estimated_prob: float
    confidence: float
    rule_check: str
    summary_ru: str
    usage: LLMUsage


@dataclass(slots=True)
class Stage2Verdict:
    approve: bool
    adjusted_prob: float
    risk_flags: list[str]
    grounding_urls: list[str]
    skeptic_note_ru: str
    usage: LLMUsage


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def normalize_pem_private_key(raw_pk: str) -> bytes:
    """Normalize both standard PEM keys and single-line/escaped keys (e.g. n8n googleApi JSON)."""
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


def extract_json_object(raw_text: str) -> dict[str, Any]:
    """Robustly parse a JSON object from LLM text (handles direct JSON, code fences, or extra text)."""
    if not raw_text or not raw_text.strip():
        raise ValueError("Empty LLM response text")
    s = raw_text.strip()

    # 1. Direct JSON parse
    try:
        obj = json.loads(s)
        if isinstance(obj, dict):
            return obj
    except json.JSONDecodeError:
        pass

    # 2. Markdown ```json ... ``` fence
    m = _JSON_FENCE_RE.search(s)
    if m:
        try:
            obj = json.loads(m.group(1))
            if isinstance(obj, dict):
                return obj
        except json.JSONDecodeError:
            pass

    # 3. Outermost { ... } slice
    start = s.find("{")
    end = s.rfind("}")
    if start != -1 and end != -1 and end > start:
        try:
            obj = json.loads(s[start : end + 1])
            if isinstance(obj, dict):
                return obj
        except json.JSONDecodeError:
            pass

    raise ValueError(f"Could not parse JSON object from LLM output: {s[:200]}")


def _clamp_prob(val: Any, default: float = 0.0) -> float:
    try:
        f = float(val)
    except (TypeError, ValueError):
        return default
    if f > 1.0 and f <= 100.0:
        f = f / 100.0
    return max(0.0, min(1.0, f))


def parse_stage1_response(raw_text: str, usage: LLMUsage) -> Stage1Verdict:
    data = extract_json_object(raw_text)
    event_type = str(data.get("event_type") or "IRRELEVANT").strip().upper()
    if event_type not in VALID_EVENT_TYPES:
        event_type = "IRRELEVANT"

    affected_side = str(data.get("affected_side") or "NONE").strip().upper()
    if affected_side not in VALID_SIDES:
        affected_side = "NONE"

    estimated_prob = _clamp_prob(data.get("estimated_prob"), default=0.0)
    confidence = _clamp_prob(data.get("confidence"), default=0.0)
    rule_check = str(data.get("rule_check") or "").strip()[:500]
    summary_ru = str(data.get("summary_ru") or "").strip()[:600]

    return Stage1Verdict(
        event_type=event_type,
        affected_side=affected_side,
        estimated_prob=estimated_prob,
        confidence=confidence,
        rule_check=rule_check,
        summary_ru=summary_ru,
        usage=usage,
    )


def parse_stage2_response(
    raw_text: str,
    grounding_metadata: Mapping[str, Any] | None,
    usage: LLMUsage,
) -> Stage2Verdict:
    data = extract_json_object(raw_text)
    raw_approve = data.get("approve", False)
    if isinstance(raw_approve, bool):
        approve = raw_approve
    elif isinstance(raw_approve, str):
        approve = raw_approve.strip().lower() in ("true", "1", "yes")
    else:
        approve = bool(raw_approve)

    adjusted_prob = _clamp_prob(data.get("adjusted_prob"), default=0.0)

    raw_flags = data.get("risk_flags") or []
    if isinstance(raw_flags, str):
        risk_flags = [raw_flags.strip()] if raw_flags.strip() else []
    elif isinstance(raw_flags, list):
        risk_flags = [str(x).strip() for x in raw_flags if str(x).strip()]
    else:
        risk_flags = []

    urls: list[str] = []
    seen_urls: set[str] = set()

    def _add_url(u: Any) -> None:
        s = str(u or "").strip()
        if s.startswith(("http://", "https://")) and s not in seen_urls:
            seen_urls.add(s)
            urls.append(s)

    # 1. Verified URLs from Vertex AI groundingMetadata.groundingChunks
    if isinstance(grounding_metadata, Mapping):
        for chunk in grounding_metadata.get("groundingChunks") or []:
            if isinstance(chunk, Mapping):
                web = chunk.get("web")
                if isinstance(web, Mapping):
                    _add_url(web.get("uri"))

    # 2. Any additional URLs listed by model in JSON
    raw_urls = data.get("grounding_urls") or []
    if isinstance(raw_urls, list):
        for u in raw_urls:
            _add_url(u)

    skeptic_note_ru = str(data.get("skeptic_note_ru") or "").strip()[:700]

    return Stage2Verdict(
        approve=approve,
        adjusted_prob=adjusted_prob,
        risk_flags=risk_flags[:10],
        grounding_urls=urls[:10],
        skeptic_note_ru=skeptic_note_ru,
        usage=usage,
    )


_STAGE1_SCHEMA: dict[str, Any] = {
    "type": "OBJECT",
    "properties": {
        "event_type": {
            "type": "STRING",
            "enum": ["CONFIRMED_RESOLUTION", "STRONG_CATALYST", "RUMOR_OR_OPINION", "IRRELEVANT"],
        },
        "affected_side": {
            "type": "STRING",
            "enum": ["YES", "NO", "NONE"],
        },
        "estimated_prob": {"type": "NUMBER"},
        "confidence": {"type": "NUMBER"},
        "rule_check": {"type": "STRING"},
        "summary_ru": {"type": "STRING"},
    },
    "required": [
        "event_type",
        "affected_side",
        "estimated_prob",
        "confidence",
        "rule_check",
        "summary_ru",
    ],
}

_STAGE2_SCHEMA: dict[str, Any] = {
    "type": "OBJECT",
    "properties": {
        "approve": {"type": "BOOLEAN"},
        "adjusted_prob": {"type": "NUMBER"},
        "risk_flags": {"type": "ARRAY", "items": {"type": "STRING"}},
        "grounding_urls": {"type": "ARRAY", "items": {"type": "STRING"}},
        "skeptic_note_ru": {"type": "STRING"},
    },
    "required": [
        "approve",
        "adjusted_prob",
        "risk_flags",
        "grounding_urls",
        "skeptic_note_ru",
    ],
}


class VertexAIClient:
    """Async Google Vertex AI client supporting fast JSON verification and Google Search Grounding."""

    def __init__(self, cfg: VertexConfig) -> None:
        self.cfg = cfg
        self._client: httpx.AsyncClient | None = None
        self._token: str = ""
        self._token_exp: float = 0.0
        self._token_lock = asyncio.Lock()
        self._sa_email: str = ""
        self._sa_pem: bytes = b""
        self._token_uri: str = "https://oauth2.googleapis.com/token"
        self._project_id: str = cfg.project_id

    @property
    def project_id(self) -> str:
        return self._project_id

    @property
    def is_configured(self) -> bool:
        return bool(self._project_id and self._sa_email and self._sa_pem)

    def load_credentials(self) -> None:
        cred_path = self.cfg.credentials_path
        if not cred_path:
            logger.warning("GOOGLE_APPLICATION_CREDENTIALS не задан")
            return
        p = Path(cred_path)
        if not p.exists():
            logger.warning("Файл сервисного аккаунта не найден: %s", cred_path)
            return
        data = json.loads(p.read_text(encoding="utf-8"))
        self._sa_email = str(data.get("client_email") or data.get("email") or "").strip()
        raw_pk = str(data.get("private_key") or data.get("privateKey") or "").strip()
        if raw_pk:
            self._sa_pem = normalize_pem_private_key(raw_pk)
        if not self._project_id and data.get("project_id"):
            self._project_id = str(data["project_id"]).strip()
        if data.get("token_uri"):
            self._token_uri = str(data["token_uri"]).strip()

    async def start(self) -> None:
        self.load_credentials()
        if self._client is None:
            self._client = httpx.AsyncClient(
                timeout=httpx.Timeout(self.cfg.timeout_seconds, connect=10.0),
                limits=httpx.Limits(max_connections=15, max_keepalive_connections=5),
            )

    async def close(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    @property
    def client(self) -> httpx.AsyncClient:
        if self._client is None:
            raise RuntimeError("VertexAIClient not started. Call start() first.")
        return self._client

    async def _get_access_token(self) -> str:
        now = time.time()
        if self._token and now < self._token_exp - 90:
            return self._token

        async with self._token_lock:
            now = time.time()
            if self._token and now < self._token_exp - 90:
                return self._token
            if not self.is_configured:
                raise VertexAIError("Vertex AI credentials or GOOGLE_CLOUD_PROJECT missing")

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

            resp = await self.client.post(
                self._token_uri,
                data={
                    "grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer",
                    "assertion": assertion,
                },
                timeout=12.0,
            )
            if resp.status_code != 200:
                raise VertexAIError(f"OAuth2 token exchange failed HTTP {resp.status_code}: {resp.text[:220]}")
            tok = resp.json()
            self._token = str(tok["access_token"])
            self._token_exp = now + int(tok.get("expires_in", 3600))
            return self._token

    def _endpoint_url(self, model: str) -> str:
        loc = self.cfg.location or "global"
        host = "aiplatform.googleapis.com" if loc == "global" else f"{loc}-aiplatform.googleapis.com"
        return (
            f"https://{host}/v1/projects/{self._project_id}"
            f"/locations/{loc}/publishers/google/models/{model}:generateContent"
        )

    def _estimate_cost(self, tokens_in: int, tokens_out: int, used_grounding: bool) -> float:
        tok_cost = (
            (tokens_in / 1_000_000.0) * self.cfg.input_cost_per_1m_usd
            + (tokens_out / 1_000_000.0) * self.cfg.output_cost_per_1m_usd
        )
        g_cost = self.cfg.grounding_cost_per_call_usd if used_grounding else 0.0
        return round(tok_cost + g_cost, 6)

    async def _generate_raw(
        self,
        *,
        models: Sequence[str],
        system_instruction: str,
        user_prompt: str,
        response_schema: dict[str, Any] | None,
        use_google_search: bool,
        thinking_budget: int,
    ) -> tuple[str, Mapping[str, Any] | None, LLMUsage]:
        token = await self._get_access_token()
        last_error = ""

        for model in models:
            gen_cfg: dict[str, Any] = {
                "temperature": self.cfg.temperature,
                "responseMimeType": "application/json",
                "thinkingConfig": {"thinkingBudget": thinking_budget},
            }
            if response_schema is not None:
                gen_cfg["responseSchema"] = response_schema

            body: dict[str, Any] = {
                "systemInstruction": {"parts": [{"text": system_instruction}]},
                "contents": [{"role": "user", "parts": [{"text": user_prompt}]}],
                "generationConfig": gen_cfg,
            }
            if use_google_search:
                body["tools"] = [{"google_search": {}}]

            url = self._endpoint_url(model)
            t0 = time.perf_counter()
            try:
                resp = await self.client.post(
                    url,
                    json=body,
                    headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
                )
                latency_ms = int((time.perf_counter() - t0) * 1000)

                # Retry once without responseSchema if a fallback model rejects schema + google_search combo
                if resp.status_code == 400 and response_schema is not None and use_google_search:
                    body["generationConfig"].pop("responseSchema", None)
                    t0 = time.perf_counter()
                    resp = await self.client.post(
                        url,
                        json=body,
                        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
                    )
                    latency_ms = int((time.perf_counter() - t0) * 1000)

                if resp.status_code in (429, 500, 502, 503, 504):
                    last_error = f"{model} HTTP {resp.status_code}: {resp.text[:180]}"
                    logger.warning("Vertex transient error (%s), trying fallback", last_error)
                    await asyncio.sleep(0.5)
                    continue

                if resp.status_code != 200:
                    last_error = f"{model} HTTP {resp.status_code}: {resp.text[:220]}"
                    logger.warning("Vertex error: %s", last_error)
                    continue

                payload = resp.json()
                candidates = payload.get("candidates") or []
                if not candidates:
                    last_error = f"{model}: empty candidates"
                    continue

                cand = candidates[0]
                parts = (cand.get("content") or {}).get("parts") or []
                text = "".join(
                    str(p.get("text") or "") for p in parts if not p.get("thought")
                ).strip()
                if not text:
                    last_error = f"{model}: empty text"
                    continue

                um = payload.get("usageMetadata") or {}
                tokens_in = int(um.get("promptTokenCount") or 0)
                cand_out = int(um.get("candidatesTokenCount") or 0)
                think_out = int(um.get("thoughtsTokenCount") or 0)
                total_out = cand_out + think_out
                gm = cand.get("groundingMetadata")

                usage = LLMUsage(
                    model_name=model,
                    tokens_in=tokens_in,
                    tokens_out=total_out,
                    thinking_tokens=think_out,
                    est_cost_usd=self._estimate_cost(tokens_in, total_out, use_google_search),
                    latency_ms=latency_ms,
                    used_grounding=use_google_search,
                )
                return text, gm if isinstance(gm, Mapping) else None, usage

            except Exception as exc:
                last_error = f"{model}: {exc}"
                logger.warning("Vertex call exception for %s: %s", model, exc)
                continue

        raise VertexAIError(f"All Vertex AI models failed: {last_error}")

    async def verify_stage1(
        self,
        *,
        news_title: str,
        news_summary: str,
        news_published_utc: str,
        news_source: str,
        market_question: str,
        market_description: str,
        yes_price: float,
        no_price: float,
        market_end_date: str = "",
    ) -> Stage1Verdict:
        """Stage 1: Fast fact vs. exact Polymarket Resolution Criteria check (no web search)."""
        system_prompt = (
            "You are a ruthless, conservative Polymarket prediction-market fact-checker. "
            "Your job is to compare a fresh news item against the EXACT fine print of a Polymarket market's Resolution Criteria. "
            "Strict classification rules:\n"
            "- CONFIRMED_RESOLUTION: The reported verified fact LITERALLY satisfies the exact Resolution Criteria (including required source, deadline, official action, and exact metric). Only use this when the outcome is effectively settled (>= 0.92).\n"
            "- STRONG_CATALYST: A verified concrete development (official filing, vote, court ruling, executive announcement, confirmed M&A/product launch) that materially shifts the true probability vs current market odds.\n"
            "- RUMOR_OR_OPINION: Speculation, analyst forecasts, anonymous unconfirmed rumors, opinion columns, or vague commentary.\n"
            "- IRRELEVANT: The news is unrelated to the exact question/deadline/entity, or does not meaningfully move probability.\n"
            "Be skeptical of date mismatches, wrong entities, preliminary steps when final enactment/signing is required, and already-priced-in news. "
            "Return STRICT JSON matching the schema. `estimated_prob` is your true probability (0.0..1.0) for `affected_side` (YES or NO). "
            "`summary_ru` must be 1-2 concise sentences in Russian."
        )
        now_iso = datetime.now(timezone.utc).isoformat(timespec="seconds")
        user_prompt = (
            f"CURRENT UTC TIME: {now_iso}\n\n"
            f"=== NEWS ITEM ===\n"
            f"Source: {news_source}\n"
            f"Published UTC: {news_published_utc}\n"
            f"Headline: {news_title}\n"
            f"Snippet: {news_summary[:1000]}\n\n"
            f"=== POLYMARKET MARKET ===\n"
            f"Question: {market_question}\n"
            f"Market End Date UTC: {market_end_date or 'unknown'}\n"
            f"Current Prices: YES={yes_price:.4f}, NO={no_price:.4f}\n"
            f"FULL Resolution Criteria (Description):\n{market_description[:3500]}\n\n"
            f"Evaluate carefully and return strict JSON."
        )
        models = [self.cfg.stage1_model] + [
            m for m in self.cfg.stage1_fallback_models if m != self.cfg.stage1_model
        ]
        text, _, usage = await self._generate_raw(
            models=models,
            system_instruction=system_prompt,
            user_prompt=user_prompt,
            response_schema=_STAGE1_SCHEMA,
            use_google_search=False,
            thinking_budget=self.cfg.stage1_thinking_budget,
        )
        return parse_stage1_response(text, usage)

    async def verify_stage2_skeptic(
        self,
        *,
        news_title: str,
        news_summary: str,
        news_published_utc: str,
        news_source: str,
        market_question: str,
        market_description: str,
        yes_price: float,
        no_price: float,
        stage1: Stage1Verdict,
        market_end_date: str = "",
    ) -> Stage2Verdict:
        """Stage 2: Devil's Advocate verification with live Google Search Grounding."""
        system_prompt = (
            "You are the 'Devil's Advocate' risk officer for a Polymarket trading desk. "
            "Stage 1 proposed a trade based on a news article. Your job is to try to DISPROVE or find hidden flaws using Google Search. "
            "You MUST verify three things via Google Search:\n"
            "1) Is this news genuine and corroborated, with NO retraction, denial, hoax, or newer contradicting development?\n"
            "2) Did Stage 1 miss ANY fine print in the Resolution Criteria (e.g. requires formal signing, specific official publication, specific deadline/timezone, or exact threshold not yet met)?\n"
            "3) STALE / RETROSPECTIVE NEWS CHECK (CRITICAL): Verify via Google Search the exact timestamp/date of the underlying real-world event (e.g. SEC 8-K filing, official statement, court ruling, executive decision) compared to the article's Published UTC date. "
            "If the underlying event occurred MORE THAN 24 HOURS before the article was published, this is NOT breaking news (it is a retrospective recap, explainer, podcast, or reprint) and the market has ALREADY priced it in! "
            "In that case you MUST include \"STALE_PRICE_POTENTIAL\" in `risk_flags`, set `approve: false`, and lower `adjusted_prob` close to the current market price (do NOT claim a large edge on stale news).\n"
            "4) TIMEFRAME RISK: If the market resolution deadline is far away and this news does not promptly settle it, include \"LONG_TIMEFRAME_RISK\" in `risk_flags` and set `approve: false`.\n"
            "If you find serious doubt, contradiction, unresolved fine print, stale/priced-in info (>24h old underlying event), or long timeframe risk, set `approve: false`. "
            "CRITICAL: `adjusted_prob` MUST be your conservative posterior probability (0.0..1.0) that the market resolves to the EXACT `affected_side` proposed by Stage 1 "
            "(if affected_side is YES, give P(YES); if affected_side is NO, give P(NO) — NEVER invert it!). "
            "Return ONLY valid JSON matching the schema. Write `skeptic_note_ru` in concise Russian (1-2 sentences)."
        )
        now_iso = datetime.now(timezone.utc).isoformat(timespec="seconds")
        side_price = yes_price if stage1.affected_side == "YES" else no_price
        user_prompt = (
            f"CURRENT UTC TIME: {now_iso}\n\n"
            f"=== NEWS ITEM ===\n"
            f"Source: {news_source}\n"
            f"Published UTC: {news_published_utc}\n"
            f"Headline: {news_title}\n"
            f"Snippet: {news_summary[:1000]}\n\n"
            f"=== POLYMARKET MARKET ===\n"
            f"Question: {market_question}\n"
            f"Market End Date UTC: {market_end_date or 'unknown'}\n"
            f"Current Prices: YES={yes_price:.4f}, NO={no_price:.4f}\n"
            f"FULL Resolution Criteria:\n{market_description[:3500]}\n\n"
            f"=== STAGE 1 PROPOSAL ===\n"
            f"event_type: {stage1.event_type}\n"
            f"affected_side: {stage1.affected_side} (current price={side_price:.4f})\n"
            f"estimated_prob: {stage1.estimated_prob:.3f}\n"
            f"confidence: {stage1.confidence:.3f}\n"
            f"rule_check: {stage1.rule_check}\n"
            f"summary_ru: {stage1.summary_ru}\n\n"
            f"Use Google Search to fact-check and adversarially audit this trade. Return strict JSON: "
            f"{{\"approve\": bool, \"adjusted_prob\": float, \"risk_flags\": [str], \"grounding_urls\": [str], \"skeptic_note_ru\": str}}"
        )
        models = [self.cfg.stage2_model] + [
            m for m in self.cfg.stage2_fallback_models if m != self.cfg.stage2_model
        ]
        text, gm, usage = await self._generate_raw(
            models=models,
            system_instruction=system_prompt,
            user_prompt=user_prompt,
            response_schema=_STAGE2_SCHEMA,
            use_google_search=True,
            thinking_budget=self.cfg.stage2_thinking_budget,
        )
        return parse_stage2_response(text, gm, usage)
