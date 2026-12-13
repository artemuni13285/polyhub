"""Read-only Portfolio AI Analyst combining Python facts JSON with Google Vertex AI."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Sequence

from .facts import MIN_SAMPLE_SIZE, render_facts_json
from .vertex_client import VertexAIError, VertexChatClient, VertexConfig, VertexReply

logger = logging.getLogger("ai_analyst.analyst")

SYSTEM_PROMPT_BASE = f"""Ты — старший риск-аналитик и квант-ассистент платформы PolyHub (4 paper-стратегии на Polymarket: Копитрейдер, Погода v2, Крипто-опционы, Спорт-Value).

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


def build_daily_brief_prompt() -> str:
    return (
        "Сделай ежедневный AI-разбор портфеля PolyHub за последние 24 часа в контексте всего времени.\n"
        "Структура строго из 3 коротких разделов:\n"
        "1) **Главное за день** (текущий капитал, закрытый PnL за 24ч и всё время, плавающий результат, лидер и аутсайдер среди 4 стратегий)\n"
        "2) **Причины убытков и аномалии** (конкретные убыточные закрытия/открытые позиции, калибровка Погоды v2, проскальзывание китов, статусы фидов Deribit/Pinnacle и воронка SKIP)\n"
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
        system_instruction = f"{SYSTEM_PROMPT_BASE}\n{style}\n\nPORTFOLIO_FACTS_JSON:\n{facts_blob}"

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
        return await self.ask(build_daily_brief_prompt(), facts, history=[], channel=channel)
