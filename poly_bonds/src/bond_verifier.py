"""Two-stage Vertex AI + Google Search Grounding verifier for sim_poly_bonds (RS256 JWT, strict JSON)."""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Awaitable, Callable, Mapping
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpx
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding

from .config import VertexBondConfig
from .polymarket_api import parse_iso_utc
from .prefilter import BondCandidate

logger = logging.getLogger("poly_bonds.vertex")

VALID_OUTCOMES = frozenset({"YES", "NO", "NONE"})
VALID_RISKS = frozenset({"LOW", "MEDIUM", "HIGH"})

STAGE1_SYSTEM_PROMPT = """You are a strict real-time Fact Verification Investigator for Polymarket settlement bonds.
You MUST use Google Search Grounding to verify whether the real-world event described by the market has
ALREADY DEFINITIVELY HAPPENED and been OFFICIALLY FINALIZED by the exact authoritative source required
in the market's Resolution Criteria.

CRITICAL RULES:
- "Almost certain to win", "expected tomorrow", "leading in polls", or "likely" is NOT confirmed -> fact_confirmed=false!
- ONLY set fact_confirmed=true if the event has ALREADY occurred/concluded AND official/authoritative confirmation exists now.
- Check whether the deadline/cutoff timestamp in the Resolution Criteria has already been satisfied or passed.
- NEVER treat a price candle, cutoff, or deadline as closed/finalized if the time specified in the Resolution Criteria (in ET/EST/EDT or UTC) is LATER than the current time provided in the prompt! Always compare ET times against Current US Eastern and UTC times against Current UTC — NEVER confuse UTC with US Eastern!
- Include the single best official or authoritative news URL you found in source_url.

Respond ONLY with a valid JSON object matching the schema:
{
  "fact_confirmed": true | false,
  "confirmed_outcome": "YES" | "NO" | "NONE",
  "source_url": "https://...",
  "evidence_summary": "concise factual summary of verified official result <= 300 chars"
}"""

STAGE2_LAWYER_SYSTEM_PROMPT = """You are a ruthless Polymarket UMA Oracle Fine-Print Lawyer auditing a potential post-factum settlement bond.
A single UMA dispute or unexpected flip causes a -95% loss against a +1-3% gain, so false positives are catastrophic.

You receive:
1. The market Question, full Resolution Criteria (description), End Date (UTC), UMA status, and Target Outcome.
2. Stage 1 Google-Search-grounded fact findings and source URLs.

Your job is to audit EVERY fine-print risk:
- Does the Stage 1 fact strictly match the EXACT Resolution Source / Oracle required in the Resolution Criteria?
- Are there any timezone/cutoff ambiguities, pending appeals, recounts, VAR/referee reviews, void/cancellation/postponement clauses, or subjective wording?
- NEVER treat a price candle, cutoff, or deadline as closed/finalized if the time specified in the Resolution Criteria (in ET/EST/EDT or UTC) is LATER than the current time provided in the prompt! Always compare ET times against Current US Eastern and UTC times against Current UTC — NEVER confuse UTC with US Eastern!
- Could an adversarial UMA voter reasonably argue the opposite outcome or trigger a dispute?
- If the event has NOT strictly occurred yet, or is merely "very likely", you MUST return fact_confirmed=false, confirmed_outcome="NONE".
- Set dispute_risk="LOW" and confidence >= 0.98 ONLY when the official result is 100% finalized, unambiguous, matches the exact resolution source, and has negligible dispute risk.
- Set dispute_risk="HIGH" if there is any ambiguity, ongoing controversy, void/cancellation ambiguity, subjective rule, or source conflict.

Respond ONLY with a single JSON object matching the exact schema:
{
  "fact_confirmed": true | false,
  "confirmed_outcome": "YES" | "NO" | "NONE",
  "dispute_risk": "LOW" | "MEDIUM" | "HIGH",
  "confidence": 0.0,
  "source_url": "https://...",
  "expected_settlement_hours": 12.0,
  "reason": "concise legal/factual rationale <= 240 chars"
}"""

STAGE1_SCHEMA: dict[str, Any] = {
    "type": "OBJECT",
    "properties": {
        "fact_confirmed": {"type": "BOOLEAN"},
        "confirmed_outcome": {"type": "STRING", "enum": ["YES", "NO", "NONE"]},
        "source_url": {"type": "STRING"},
        "evidence_summary": {"type": "STRING"},
    },
    "required": ["fact_confirmed", "confirmed_outcome", "source_url", "evidence_summary"],
}

STAGE2_SCHEMA: dict[str, Any] = {
    "type": "OBJECT",
    "properties": {
        "fact_confirmed": {"type": "BOOLEAN"},
        "confirmed_outcome": {"type": "STRING", "enum": ["YES", "NO", "NONE"]},
        "dispute_risk": {"type": "STRING", "enum": ["LOW", "MEDIUM", "HIGH"]},
        "confidence": {"type": "NUMBER"},
        "source_url": {"type": "STRING"},
        "expected_settlement_hours": {"type": "NUMBER"},
        "reason": {"type": "STRING"},
    },
    "required": [
        "fact_confirmed",
        "confirmed_outcome",
        "dispute_risk",
        "confidence",
        "source_url",
        "expected_settlement_hours",
        "reason",
    ],
}


class VertexBondError(RuntimeError):
    """Raised when Vertex AI verification fails across configured models (must NOT be cached)."""


@dataclass(slots=True)
class BondVerificationResult:
    fact_confirmed: bool
    confirmed_outcome: str  # "YES" | "NO" | "NONE"
    dispute_risk: str  # "LOW" | "MEDIUM" | "HIGH"
    confidence: float
    source_url: str
    expected_settlement_hours: float | None
    reason: str
    model_name: str
    tokens_in: int = 0
    tokens_out: int = 0
    used_grounding: bool = False
    grounding_urls: list[str] = field(default_factory=list)
    latency_ms: int = 0

    def is_approved(self, target_outcome: str, *, min_confidence: float = 0.98) -> bool:
        target = str(target_outcome or "").strip().upper()
        return (
            self.fact_confirmed is True
            and self.confirmed_outcome.strip().upper() == target
            and self.dispute_risk.strip().upper() == "LOW"
            and self.confidence >= min_confidence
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


def _parse_json_object(raw_text: str) -> dict[str, Any] | None:
    txt = (raw_text or "").strip()
    if txt.startswith("```"):
        txt = re.sub(r"^```(?:json)?\s*", "", txt, flags=re.IGNORECASE)
        txt = re.sub(r"\s*```$", "", txt)
    try:
        obj = json.loads(txt)
        if isinstance(obj, dict):
            return obj
    except json.JSONDecodeError:
        m = re.search(r"\{.*\}", txt, flags=re.DOTALL)
        if m:
            try:
                obj = json.loads(m.group(0))
                if isinstance(obj, dict):
                    return obj
            except json.JSONDecodeError:
                return None
    return None


def extract_grounding_urls(grounding_metadata: Mapping[str, Any] | None) -> list[str]:
    urls: list[str] = []
    seen: set[str] = set()
    if not isinstance(grounding_metadata, Mapping):
        return urls
    for chunk in grounding_metadata.get("groundingChunks") or []:
        if not isinstance(chunk, Mapping):
            continue
        web = chunk.get("web")
        if isinstance(web, Mapping):
            uri = str(web.get("uri") or "").strip()
            if uri.startswith(("http://", "https://")) and uri not in seen:
                seen.add(uri)
                urls.append(uri)
    return urls


def _pick_best_url(model_url: str, grounding_urls: list[str]) -> str:
    m_url = str(model_url or "").strip()
    if m_url.startswith(("http://", "https://")) and "vertexaisearch.cloud.google.com" not in m_url:
        return m_url[:400]
    for u in grounding_urls:
        if u.startswith(("http://", "https://")):
            return u[:400]
    if m_url.startswith(("http://", "https://")):
        return m_url[:400]
    return ""


def parse_bond_verdict_json(
    raw_text: str,
    *,
    model_name: str,
    grounding_urls: list[str] | None = None,
    tokens_in: int = 0,
    tokens_out: int = 0,
    used_grounding: bool = False,
    latency_ms: int = 0,
) -> BondVerificationResult:
    """Safely parse Stage 2 structured JSON verdict. Returns `reason='malformed_llm_json'` on invalid JSON."""
    parsed = _parse_json_object(raw_text)
    g_urls = list(grounding_urls or [])
    if parsed is None:
        return BondVerificationResult(
            fact_confirmed=False,
            confirmed_outcome="NONE",
            dispute_risk="HIGH",
            confidence=0.0,
            source_url="",
            expected_settlement_hours=None,
            reason="malformed_llm_json",
            model_name=model_name,
            tokens_in=tokens_in,
            tokens_out=tokens_out,
            used_grounding=used_grounding,
            grounding_urls=g_urls,
            latency_ms=latency_ms,
        )

    fact_confirmed = bool(parsed.get("fact_confirmed") is True)
    outcome = str(parsed.get("confirmed_outcome") or "NONE").strip().upper()
    if outcome not in VALID_OUTCOMES:
        outcome = "NONE"
    if not fact_confirmed:
        outcome = "NONE"
    elif outcome == "NONE":
        fact_confirmed = False

    risk = str(parsed.get("dispute_risk") or "HIGH").strip().upper()
    if risk not in VALID_RISKS:
        risk = "HIGH"

    try:
        conf = max(0.0, min(1.0, float(parsed.get("confidence", 0.0))))
    except (TypeError, ValueError):
        conf = 0.0

    exp_hrs_raw = parsed.get("expected_settlement_hours")
    exp_hrs: float | None = None
    if exp_hrs_raw is not None:
        try:
            v = float(exp_hrs_raw)
            if v >= 0.0 and v < 10000.0:
                exp_hrs = round(v, 2)
        except (TypeError, ValueError):
            exp_hrs = None

    source_url = _pick_best_url(str(parsed.get("source_url") or ""), g_urls)
    reason = str(parsed.get("reason") or "").strip()[:350]

    result = BondVerificationResult(
        fact_confirmed=fact_confirmed,
        confirmed_outcome=outcome,
        dispute_risk=risk,
        confidence=round(conf, 4),
        source_url=source_url,
        expected_settlement_hours=exp_hrs,
        reason=reason,
        model_name=model_name,
        tokens_in=tokens_in,
        tokens_out=tokens_out,
        used_grounding=used_grounding,
        grounding_urls=g_urls,
        latency_ms=latency_ms,
    )
    return enforce_unfinished_reason_guard(result)


UNFINISHED_REASON_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("before_full_time", re.compile(r"\bbefore\s+full[\s-]?time\b", re.IGNORECASE)),
    ("still_in_progress", re.compile(r"\bstill\s+in\s+progress\b", re.IGNORECASE)),
    ("in_progress", re.compile(r"\bin\s+progress\b", re.IGNORECASE)),
    ("not_yet_ended", re.compile(r"\bnot\s+yet\s+ended\b", re.IGNORECASE)),
    ("has_not_ended", re.compile(r"\b(?:has|have)\s+not\s+ended\b", re.IGNORECASE)),
    ("ongoing", re.compile(r"\bongoing\b", re.IGNORECASE)),
    ("in_play", re.compile(r"\bin[\s-]play\b", re.IGNORECASE)),
    ("scheduled", re.compile(r"(?<!\bas\s)(?<!\bper\s)\bscheduled\b", re.IGNORECASE)),
    ("has_not_concluded", re.compile(r"\b(?:has|have)\s+not\s+concluded\b", re.IGNORECASE)),
    ("not_yet_concluded", re.compile(r"\bnot\s+yet\s+concluded\b", re.IGNORECASE)),
    ("not_yet_finished", re.compile(r"\bnot\s+yet\s+finished\b", re.IGNORECASE)),
    ("has_not_finished", re.compile(r"\b(?:has|have)\s+not\s+finished\b", re.IGNORECASE)),
    ("still_underway", re.compile(r"\bstill\s+underway\b", re.IGNORECASE)),
    ("not_yet_started", re.compile(r"\b(?:not\s+yet|has\s+not|have\s+not)\s+started\b", re.IGNORECASE)),
)


def find_unfinished_reason_marker(reason: str | None) -> str | None:
    """Detect unfinished-event language in LLM rationale (e.g. 'before full-time', 'still in progress')."""
    txt = str(reason or "").strip()
    if not txt:
        return None
    for label, pat in UNFINISHED_REASON_PATTERNS:
        if pat.search(txt):
            return label
    return None


def enforce_unfinished_reason_guard(verdict: BondVerificationResult) -> BondVerificationResult:
    """Programmatic contradiction guard: reject LLM approvals whose `reason` indicates an unfinished event.

    Preserves legitimate non-confirmed (`fact_confirmed=False, dispute_risk='MEDIUM'`) 4h-TTL results,
    while forcing any contradictory approval or LOW-risk verdict with unfinished-event markers to
    `fact_confirmed=False, confirmed_outcome='NONE', dispute_risk='HIGH', confidence=0.0`.
    """
    marker = find_unfinished_reason_marker(verdict.reason)
    if marker is None:
        return verdict
    if verdict.fact_confirmed or verdict.confirmed_outcome != "NONE" or verdict.dispute_risk.upper() == "LOW":
        verdict.fact_confirmed = False
        verdict.confirmed_outcome = "NONE"
        verdict.dispute_risk = "HIGH"
        verdict.confidence = 0.0
        tag = f"[unfinished_guard:{marker}]"
        if tag not in verdict.reason:
            verdict.reason = f"{tag} {verdict.reason}".strip()[:350]
    return verdict


def format_utc_and_eastern(dt_utc: datetime) -> str:
    """Format a UTC timestamp simultaneously in UTC and US Eastern (`EST`/`EDT`) to prevent UTC/ET confusion."""
    utc = dt_utc.astimezone(timezone.utc) if dt_utc.tzinfo is not None else dt_utc.replace(tzinfo=timezone.utc)
    try:
        et_tz = ZoneInfo("America/New_York")
        et = utc.astimezone(et_tz)
        et_abbr = et.tzname() or "ET"
    except ZoneInfoNotFoundError:
        # Deterministic US Eastern fallback if host lacks tzdata: EST (UTC-5) Nov-Feb, EDT (UTC-4) Apr-Oct
        is_dst = 4 <= utc.month <= 10
        et_tz_fb = timezone(timedelta(hours=-4 if is_dst else -5))
        et = utc.astimezone(et_tz_fb)
        et_abbr = "EDT" if is_dst else "EST"
    return (
        f"Current UTC: {utc.strftime('%Y-%m-%d %H:%M UTC')} | "
        f"Current US Eastern: {et.strftime('%Y-%m-%d %H:%M')} {et_abbr}"
    )


def _format_end_date_dual(end_date_raw: str) -> str:
    end_dt = parse_iso_utc(end_date_raw)
    if end_dt is None:
        return end_date_raw or "unspecified"
    dual = format_utc_and_eastern(end_dt)
    parts = dual.replace("Current UTC: ", "").replace("Current US Eastern: ", "")
    return parts


def build_stage1_prompt(cand: BondCandidate, now_utc: datetime) -> str:
    return (
        f"{format_utc_and_eastern(now_utc)}\n"
        f"STRICT TIMEZONE RULE: NEVER treat a candle or deadline as closed if the time specified in the "
        f"Resolution Criteria in ET/UTC is later than the current time above.\n"
        f"Market Question: {cand.question}\n"
        f"Target Outcome to Verify: {cand.target_outcome} (current price ~${cand.gamma_target_price:.3f})\n"
        f"Market End Date (UTC | US Eastern): {_format_end_date_dual(cand.end_date)}\n"
        f"UMA Resolution Status: {cand.uma_status or 'none'}\n"
        f"Resolution Criteria:\n{cand.description[:2200]}\n\n"
        f"Use Google Search to verify whether this event has ALREADY definitively occurred and been officially "
        f"finalized according to the Resolution Criteria above. Return JSON only."
    )


def build_stage2_lawyer_prompt(
    cand: BondCandidate,
    now_utc: datetime,
    *,
    stage1_evidence: str,
    stage1_outcome: str,
    stage1_urls: list[str],
) -> str:
    urls_text = "\n".join(f"- {u}" for u in stage1_urls[:6]) if stage1_urls else "- (none)"
    return (
        f"{format_utc_and_eastern(now_utc)}\n"
        f"STRICT TIMEZONE RULE: NEVER treat a candle or deadline as closed if the time specified in the "
        f"Resolution Criteria in ET/UTC is later than the current time above.\n"
        f"Market Question: {cand.question}\n"
        f"Target Outcome Being Bought: {cand.target_outcome} (price ~${cand.gamma_target_price:.3f})\n"
        f"Market End Date (UTC | US Eastern): {_format_end_date_dual(cand.end_date)}\n"
        f"UMA Resolution Status: {cand.uma_status or 'none'}\n"
        f"Full Resolution Criteria:\n{cand.description[:2400]}\n\n"
        f"--- Stage 1 Google Search Grounded Findings ---\n"
        f"Preliminary Confirmed Outcome: {stage1_outcome}\n"
        f"Evidence Summary: {stage1_evidence[:600]}\n"
        f"Grounded URLs:\n{urls_text}\n\n"
        f"Perform the Fine-Print Lawyer & UMA Dispute Risk audit and return the strict JSON verdict."
    )


class VertexBondVerifier:
    """Two-stage async Vertex AI verifier (Stage 1: Google Search Grounding; Stage 2: Fine-Print Lawyer)."""

    def __init__(
        self,
        cfg: VertexBondConfig,
        *,
        transport_override: Callable[[BondCandidate, datetime], Awaitable[BondVerificationResult]] | None = None,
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
                raise VertexBondError(f"Vertex AI not configured ({self.status_detail})")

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
                raise VertexBondError(f"OAuth2 token exchange failed HTTP {resp.status_code}")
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

    def _candidate_models(self) -> list[tuple[str, str]]:
        out: list[tuple[str, str]] = []
        primary_loc = self.cfg.location or "global"
        for mdl in (self.cfg.model, *self.cfg.fallback_models):
            if not mdl:
                continue
            loc = "us-central1" if ("2.5" in mdl and primary_loc == "global") else primary_loc
            if (loc, mdl) not in out:
                out.append((loc, mdl))
            if (primary_loc, mdl) not in out:
                out.append((primary_loc, mdl))
        if primary_loc != "global":
            for mdl in (self.cfg.model, *self.cfg.fallback_models):
                if mdl and ("global", mdl) not in out:
                    out.append(("global", mdl))
        return out

    async def _call_vertex_json(
        self,
        *,
        system_prompt: str,
        user_prompt: str,
        response_schema: dict[str, Any],
        use_google_search: bool,
    ) -> tuple[dict[str, Any], list[str], str, int, int, int]:
        """Call Vertex AI with strict responseSchema (optional Google Search Grounding).

        Never returns malformed JSON silently — falls back to next model or raises `VertexBondError`.
        """
        token = await self._get_access_token()
        last_err = ""

        for loc, mdl in self._candidate_models():
            gen_cfg: dict[str, Any] = {
                "temperature": self.cfg.temperature,
                "maxOutputTokens": max(1024, int(self.cfg.max_output_tokens)),
                "responseMimeType": "application/json",
                "responseSchema": response_schema,
            }
            if "gemini-3" in mdl or "2.5" in mdl:
                gen_cfg["thinkingConfig"] = {"thinkingBudget": 128}

            body: dict[str, Any] = {
                "systemInstruction": {"parts": [{"text": system_prompt}]},
                "contents": [{"role": "user", "parts": [{"text": user_prompt}]}],
                "generationConfig": gen_cfg,
            }
            if use_google_search:
                body["tools"] = [{"google_search": {}}]

            url = self._endpoint_url(mdl, loc)
            t0 = time.perf_counter()
            try:
                resp = await self._get_http().post(
                    url,
                    json=body,
                    headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
                )
                latency_ms = int((time.perf_counter() - t0) * 1000)

                # If a model rejects responseSchema+google_search or thinkingConfig with HTTP 400, strip schema/thinking
                if resp.status_code == 400 and ("thinkingConfig" in gen_cfg or "responseSchema" in gen_cfg):
                    body["generationConfig"].pop("thinkingConfig", None)
                    if use_google_search:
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
                    logger.warning("Vertex non-200: %s", last_err)
                    continue

                data = resp.json()
                cands = data.get("candidates") or []
                cand0 = cands[0] if cands and isinstance(cands[0], Mapping) else {}
                parts = (cand0.get("content") or {}).get("parts") or []
                text = "".join(
                    str(p.get("text") or "")
                    for p in parts
                    if isinstance(p, Mapping) and not p.get("thought")
                ).strip()
                if not text:
                    last_err = f"{loc}/{mdl} empty_text"
                    continue

                parsed = _parse_json_object(text)
                if parsed is None:
                    last_err = f"{loc}/{mdl} malformed_llm_json"
                    logger.warning("Vertex returned malformed JSON from %s/%s; trying fallback", loc, mdl)
                    continue

                g_urls = extract_grounding_urls(cand0.get("groundingMetadata"))
                usage = data.get("usageMetadata") or {}
                t_in = int(usage.get("promptTokenCount") or 0)
                t_out = int(usage.get("candidatesTokenCount") or 0)
                return parsed, g_urls, mdl, t_in, t_out, latency_ms
            except VertexBondError:
                raise
            except Exception as exc:
                last_err = f"{loc}/{mdl} {type(exc).__name__}"
                logger.warning("Vertex verifier exception: %s", last_err)
                continue

        raise VertexBondError(last_err or "Vertex AI unavailable")

    async def verify_candidate(
        self,
        cand: BondCandidate,
        *,
        now_utc: datetime | None = None,
    ) -> BondVerificationResult:
        """Run 2-stage verification:
        Stage 1: Fact check with Google Search Grounding.
        Stage 2: Fine-Print Lawyer & UMA dispute risk audit (strict responseSchema).
        """
        now = now_utc or datetime.now(timezone.utc)
        if self._transport_override is not None:
            return enforce_unfinished_reason_guard(await self._transport_override(cand, now))

        # Stage 1: Grounded Fact Check
        s1_obj, s1_urls, s1_model, s1_in, s1_out, s1_ms = await self._call_vertex_json(
            system_prompt=STAGE1_SYSTEM_PROMPT,
            user_prompt=build_stage1_prompt(cand, now),
            response_schema=STAGE1_SCHEMA,
            use_google_search=True,
        )
        s1_confirmed = bool(s1_obj.get("fact_confirmed") is True)
        s1_outcome = str(s1_obj.get("confirmed_outcome") or "NONE").strip().upper()
        if s1_outcome not in VALID_OUTCOMES:
            s1_outcome = "NONE"
        s1_summary = str(s1_obj.get("evidence_summary") or "").strip()
        s1_model_url = str(s1_obj.get("source_url") or "").strip()
        merged_urls = list(s1_urls)
        if s1_model_url.startswith(("http://", "https://")) and s1_model_url not in merged_urls:
            merged_urls.append(s1_model_url)

        # Short-circuit if Stage 1 says event has NOT definitively happened yet (saves Stage 2 credits!)
        s1_unfinished = find_unfinished_reason_marker(s1_summary)
        if not s1_confirmed or s1_outcome == "NONE" or s1_unfinished is not None:
            is_contradiction = bool(s1_unfinished is not None and (s1_confirmed or s1_outcome != "NONE"))
            reason_txt = s1_summary or "Event has not definitively occurred / been officially finalized yet."
            if is_contradiction:
                reason_txt = f"[unfinished_guard:{s1_unfinished}] {reason_txt}"
            return BondVerificationResult(
                fact_confirmed=False,
                confirmed_outcome="NONE",
                dispute_risk="HIGH" if is_contradiction else "MEDIUM",
                confidence=0.0,
                source_url=_pick_best_url(s1_model_url, merged_urls),
                expected_settlement_hours=None,
                reason=reason_txt[:350],
                model_name=s1_model,
                tokens_in=s1_in,
                tokens_out=s1_out,
                used_grounding=True,
                grounding_urls=merged_urls,
                latency_ms=s1_ms,
            )

        # Stage 2: Fine-Print Lawyer & UMA Dispute Audit (strict JSON schema)
        s2_obj, _, s2_model, s2_in, s2_out, s2_ms = await self._call_vertex_json(
            system_prompt=STAGE2_LAWYER_SYSTEM_PROMPT,
            user_prompt=build_stage2_lawyer_prompt(
                cand,
                now,
                stage1_evidence=s1_summary,
                stage1_outcome=s1_outcome,
                stage1_urls=merged_urls,
            ),
            response_schema=STAGE2_SCHEMA,
            use_google_search=False,
        )

        res = parse_bond_verdict_json(
            json.dumps(s2_obj),
            model_name=s2_model,
            grounding_urls=merged_urls,
            tokens_in=s1_in + s2_in,
            tokens_out=s1_out + s2_out,
            used_grounding=True,
            latency_ms=s1_ms + s2_ms,
        )
        # Never cache or accept malformed JSON
        if res.reason == "malformed_llm_json":
            raise VertexBondError("Stage 2 returned malformed_llm_json")
        # Both stages must agree on outcome for strict confirmation
        if res.fact_confirmed and res.confirmed_outcome != s1_outcome:
            res.fact_confirmed = False
            res.confirmed_outcome = "NONE"
            res.dispute_risk = "HIGH"
            res.confidence = min(res.confidence, 0.5)
            res.reason = f"Stage1/Stage2 outcome mismatch ({s1_outcome} vs {res.confirmed_outcome}): {res.reason}"[:350]
        return res
