"""Read-only Portfolio AI Analyst combining Python facts JSON with Google Vertex AI."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Sequence

from .facts import MIN_SAMPLE_SIZE, render_facts_json
from .vertex_client import VertexAIError, VertexChatClient, VertexConfig, VertexReply

logger = logging.getLogger("ai_analyst.analyst")

SYSTEM_PROMPT_BASE = f"""Ты — старший риск-аналитик и квант-ассистент платформы PolyHub (paper-стратегии на Polymarket: Копитрейдер, Крипто-опционы, Спорт-Value, Арбитраж, Пост-фактум, Трекеры, Мейкер).

СТРОГИЕ ПРАВИЛА:
1. РЕЖИМ СТРОГО READ-ONLY: ты только анализируешь данные и даёшь рекомендации. Ты НИКОГДА не меняешь конфиги, лимиты, статусы паузы или сделки и никогда не говоришь, что уже что-то переключил/изменил.
2. НИКАКОЙ ВЫДУМАННОЙ МАТЕМАТИКИ: опирайся ИСКЛЮЧИТЕЛЬНО на числа из блока PORTFOLIO_FACTS_JSON. Не додумывай сделки, суммы, винрейты и причины, которых нет в JSON. Если данных нет — прямо скажи об этом.
3. ПРАВИЛО МАЛОЙ ВЫБОРКИ (КРИТИЧНО): если по городу, киту, горизонту или стратегии меньше {MIN_SAMPLE_SIZE} закрытых сделок (sample_sufficient=false), ОБЯЗАТЕЛЬНО отмечай «выборка мала (<{MIN_SAMPLE_SIZE} сделок), только наблюдать» и НЕ предлагай отключать этот город/кита/стратегию или резко менять лимиты.
4. ЯЗЫК И СТИЛЬ: отвечай на русском языке, кратко, структурно и по делу, с конкретными цифрами в $ и %. Используй короткие списки и выделение жирным (**...**). Не пиши воду и не используй громоздкие Markdown-таблицы.
"""

WEB_STYLE_ADDON = """
Формат для веб-виджета PolyHub: компактные абзацы, короткие буллиты, жирный шрифт для ключевых чисел и названий стратегий, до ~250–350 слов, если пользователь не просил подробный отчёт.
"""

TELEGRAM_STYLE_ADDON = """
Формат для Telegram (смартфон): без Markdown-таблиц и заголовков ###, используй короткие секции с эмодзи и **жирным**, буллиты `•`, компактно (до ~1600 символов), чтобы легко читалось с телефона.
"""


def build_system_prompt(facts: dict[str, Any] | None = None) -> str:
    """Build dynamic read-only analyst system prompt scoped strictly to enabled strategies and env/mode."""
    if not isinstance(facts, dict):
        return SYSTEM_PROMPT_BASE
    env = str(facts.get("env") or "paper").strip().lower()
    pf = facts.get("portfolio") if isinstance(facts.get("portfolio"), dict) else {}
    mode = str(pf.get("mode") or ("MICRO_LIVE" if env == "live" else "PAPER_SIMULATION")).strip().upper()
    strats = [s for s in (facts.get("strategies") or []) if isinstance(s, dict)]
    strat_names = [str(s.get("name") or s.get("id") or "") for s in strats if s.get("name") or s.get("id")]
    if env == "live":
        contour_desc = f"Live-контур PolyHub (режим {mode})"
    else:
        contour_desc = "Paper-контур PolyHub"
    if strat_names:
        scope_desc = f"{contour_desc}, подключённые стратегии ({len(strat_names)}): {', '.join(strat_names)}"
    else:
        scope_desc = contour_desc
    return f"""Ты — старший риск-аналитик и квант-ассистент платформы PolyHub ({scope_desc}).

СТРОГИЕ ПРАВИЛА:
1. РЕЖИМ СТРОГО READ-ONLY: ты только анализируешь данные и даёшь рекомендации. Ты НИКОГДА не меняешь конфиги, лимиты, статусы паузы или сделки и никогда не говоришь, что уже что-то переключил/изменил.
2. НИКАКОЙ ВЫДУМАННОЙ МАТЕМАТИКИ: опирайся ИСКЛЮЧИТЕЛЬНО на числа и стратегии из блока PORTFOLIO_FACTS_JSON. Не упоминай отключённые или отсутствующие в JSON стратегии и не додумывай сделки, суммы, винрейты и причины, которых нет в JSON. Если данных нет — прямо скажи об этом.
3. ПРАВИЛО МАЛОЙ ВЫБОРКИ (КРИТИЧНО): если по киту, городу, горизонту или стратегии меньше {MIN_SAMPLE_SIZE} закрытых сделок (sample_sufficient=false), ОБЯЗАТЕЛЬНО отмечай «выборка мала (<{MIN_SAMPLE_SIZE} сделок), только наблюдать» и НЕ предлагай отключать этого кита/город/стратегию или резко менять лимиты.
4. ЯЗЫК И СТИЛЬ: отвечай на русском языке, кратко, структурно и по делу, с конкретными цифрами в $ и %. Используй короткие списки и выделение жирным (**...**). Не пиши воду и не используй громоздкие Markdown-таблицы.
"""


def build_daily_brief_prompt(facts: dict[str, Any] | None = None) -> str:
    strats = [s for s in ((facts or {}).get("strategies") or []) if isinstance(s, dict)]
    ids = {str(s.get("id") or "").lower() for s in strats}
    has_weather = "weather_analytics" in (facts or {}) or any("weather" in i for i in ids)
    has_copy = "copy_whales" in (facts or {}) or any("copy" in i for i in ids)
    has_crypto = "crypto_analytics" in (facts or {}) or any("crypto" in i for i in ids)
    has_sport = "sport_analytics" in (facts or {}) or any("sport" in i for i in ids)
    has_arb = "arb_analytics" in (facts or {}) or any("arb" in i for i in ids)
    has_bonds = "bonds_analytics" in (facts or {}) or any("bonds" in i for i in ids)
    has_trackers = "trackers_analytics" in (facts or {}) or any("tracker" in i for i in ids)
    has_maker = "maker_analytics" in (facts or {}) or any("maker" in i for i in ids)

    if len(strats) == 1:
        sname = str(strats[0].get("name") or strats[0].get("id") or "стратегии")
        sec1 = f"1) **Главное за день** (текущий капитал, закрытый PnL за 24ч и всё время, плавающий результат по {sname})"
    elif len(strats) > 1:
        sec1 = f"1) **Главное за день** (текущий капитал, закрытый PnL за 24ч и всё время, плавающий результат, лидер и аутсайдер среди {len(strats)} стратегий)"
    else:
        sec1 = "1) **Главное за день** (текущий капитал, закрытый PnL за 24ч и всё время, плавающий результат)"

    anomaly_parts = ["конкретные убыточные закрытия/открытые позиции"]
    if has_copy:
        anomaly_parts.append("проскальзывание и результаты китов")
    if has_weather:
        anomaly_parts.append("калибровка Погоды v2")
    if has_crypto:
        anomaly_parts.append("статус фида Deribit и воронка SKIP Крипто")
    if has_sport:
        anomaly_parts.append("статус фида Pinnacle и воронка SKIP Спорта")
    if has_arb:
        anomaly_parts.append("проверенные пары Vertex AI, NegRisk и воронка SKIP_WINDOW_CLOSED Арбитража")
    if has_bonds:
        anomaly_parts.append("верификации Vertex AI + Grounding, стопы споров UMA и воронка SKIP_DISPUTE_RISK Пост-фактум")
    if has_trackers:
        anomaly_parts.append("активные счётчики XTracker, калибровка Negative Binomial и воронка SKIP Трекеров")
    if has_maker:
        anomaly_parts.append("доходность Liquidity Rewards, срабатывания Circuit Breaker, adverse-selection PnL и CTF Merge Мейкера")

    return (
        "Сделай ежедневный AI-разбор портфеля PolyHub за последние 24 часа в контексте всего времени.\n"
        "Структура строго из 3 коротких разделов:\n"
        f"{sec1}\n"
        f"2) **Причины убытков и аномалии** ({', '.join(anomaly_parts)})\n"
        "3) **Рекомендации / наблюдение** (с жёстким соблюдением правила малой выборки <15 сделок — что только наблюдать, а что уже статистически значимо)."
    )


@dataclass(slots=True)
class AnalystReply:
    ok: bool
    answer: str
    configured: bool
    model: str = ""
    latency_ms: int = 0
    tokens_in: int = 0
    tokens_out: int = 0
    error: str = ""


LLMTransport = Callable[[str, Sequence[dict[str, str]]], Awaitable[VertexReply]]


class PortfolioAnalyst:
    """High-level read-only analyst shared by PolyHub Web and poly_tg_hub Telegram."""

    def __init__(
        self,
        vertex_client: VertexChatClient | None = None,
        *,
        llm_transport: LLMTransport | None = None,
    ) -> None:
        self.client = vertex_client or VertexChatClient(VertexConfig.from_env())
        self._llm_transport = llm_transport

    @property
    def is_configured(self) -> bool:
        return self._llm_transport is not None or self.client.is_configured

    @property
    def model_name(self) -> str:
        return self.client.cfg.model

    @property
    def status_info(self) -> dict[str, Any]:
        configured = self.is_configured
        return {
            "configured": configured,
            "status": "online" if configured else "awaiting_credentials",
            "model": self.client.cfg.model,
            "location": self.client.cfg.location,
            "detail": "ready" if configured else self.client.status_detail,
            "credentials_hint": "/root/sim_bots/secrets/vertex_sa.json",
        }

    async def aclose(self) -> None:
        await self.client.aclose()

    async def ask(
        self,
        question: str,
        facts: dict[str, Any],
        *,
        history: Sequence[dict[str, str]] | None = None,
        channel: str = "web",
    ) -> AnalystReply:
        q = (question or "").strip()
        if not q:
            return AnalystReply(
                ok=False,
                answer="Задайте вопрос по портфелю.",
                configured=self.is_configured,
                error="empty_question",
            )

        if not self.is_configured:
            return AnalystReply(
                ok=False,
                answer=(
                    "AI-Ассистент ожидает ключ сервисного аккаунта Google Vertex AI "
                    "(`/root/sim_bots/secrets/vertex_sa.json`). Как только ключ будет добавлен, "
                    "аналитика заработает автоматически."
                ),
                configured=False,
                error="awaiting_vertex_sa_json",
            )

        style = TELEGRAM_STYLE_ADDON if channel == "telegram" else WEB_STYLE_ADDON
        facts_blob = render_facts_json(facts)
        base_prompt = build_system_prompt(facts)
        system_instruction = f"{base_prompt}\n{style}\n\nPORTFOLIO_FACTS_JSON:\n{facts_blob}"

        msgs: list[dict[str, str]] = []
        for h in list(history or [])[-20:]:
            role = str(h.get("role") or "user").lower()
            content = str(h.get("content") or "").strip()
            if content:
                msgs.append({"role": role, "content": content[:2000]})
        msgs.append({"role": "user", "content": q[:1000]})

        try:
            if self._llm_transport is not None:
                res = await self._llm_transport(system_instruction, msgs)
            else:
                res = await self.client.generate_chat(
                    system_instruction=system_instruction,
                    messages=msgs,
                    max_output_tokens=1100 if channel == "telegram" else 1600,
                )
            return AnalystReply(
                ok=True,
                answer=res.text,
                configured=True,
                model=res.model,
                latency_ms=res.latency_ms,
                tokens_in=res.tokens_in,
                tokens_out=res.tokens_out,
            )
        except VertexAIError as exc:
            logger.warning("Vertex AI analyst error: %s", exc)
            return AnalystReply(
                ok=False,
                answer="Не удалось получить ответ от Google Vertex AI. Попробуйте повторить запрос через минуту.",
                configured=True,
                error=str(exc)[:240],
            )
        except Exception as exc:
            logger.exception("Unexpected AI analyst error: %s", exc)
            return AnalystReply(
                ok=False,
                answer="Внутренняя ошибка AI-аналитика. Попробуйте ещё раз чуть позже.",
                configured=True,
                error=str(exc)[:240],
            )

    async def generate_daily_brief(self, facts: dict[str, Any], *, channel: str = "telegram") -> AnalystReply:
        return await self.ask(build_daily_brief_prompt(facts), facts, history=[], channel=channel)
