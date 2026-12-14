"""Shared strictly Read-Only AI Portfolio Analyst (Google Vertex AI) for PolyHub Web & Telegram."""

from .analyst import AnalystReply, PortfolioAnalyst, SYSTEM_PROMPT_BASE, build_daily_brief_prompt
from .facts import (
    MIN_SAMPLE_SIZE,
    build_facts_from_snapshot,
    build_facts_from_sqlite,
    render_facts_json,
)
from .vertex_client import VertexAIError, VertexChatClient, VertexConfig
from .whale_rating import compute_whale_rating, enrich_and_rank_whales

__all__ = [
    "AnalystReply",
    "MIN_SAMPLE_SIZE",
    "PortfolioAnalyst",
    "SYSTEM_PROMPT_BASE",
    "VertexAIError",
    "VertexChatClient",
    "VertexConfig",
    "build_daily_brief_prompt",
    "build_facts_from_snapshot",
    "build_facts_from_sqlite",
    "compute_whale_rating",
    "enrich_and_rank_whales",
    "render_facts_json",
]
