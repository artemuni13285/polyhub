from __future__ import annotations

import asyncio
import calendar
import hashlib
import html
import logging
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from typing import Any, Mapping, Sequence

import feedparser
import httpx

from .config import FeedSource

logger = logging.getLogger(__name__)

_HTML_TAG_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"\s+")
_NON_ALNUM_RE = re.compile(r"[^a-z0-9]+")


@dataclass(slots=True)
class NewsArticle:
    article_hash: str
    title_hash: str
    url: str
    guid: str
    source_id: str
    source_name: str
    category: str
    tier: int
    title: str
    summary: str
    published_at: datetime | None


@dataclass(slots=True)
class FeedHealth:
    feed_id: str
    name: str
    category: str
    url: str
    etag: str | None = None
    last_modified: str | None = None
    last_status: int | None = None
    last_ok_at: datetime | None = None
    last_error: str | None = None
    consecutive_errors: int = 0
    total_ok: int = 0
    total_errors: int = 0
    last_items_count: int = 0


def clean_html_text(raw: str | None, max_len: int = 1200) -> str:
    if not raw:
        return ""
    unescaped = html.unescape(raw)
    no_tags = _HTML_TAG_RE.sub(" ", unescaped)
    normalized = _WS_RE.sub(" ", no_tags).strip()
    return normalized[:max_len]


def compute_title_hash(title: str) -> str:
    norm = _NON_ALNUM_RE.sub(" ", (title or "").lower()).strip()
    return hashlib.sha256(norm.encode("utf-8")).hexdigest()[:32]


def compute_article_hash(url: str, guid: str, title: str) -> str:
    canonical = (url or "").strip().split("#", 1)[0]
    # Strip common tracking query params if present
    if "?" in canonical:
        base, qs = canonical.split("?", 1)
        clean_params = [
            p for p in qs.split("&")
            if p and not p.lower().startswith(("utm_", "ref=", "fbclid=", "gclid=", "rss=", "mod="))
        ]
        canonical = f"{base}?{'&'.join(clean_params)}" if clean_params else base
    key = canonical or (guid or "").strip() or compute_title_hash(title)
    return hashlib.sha256(key.encode("utf-8")).hexdigest()[:32]


def _parse_raw_dt_str(raw: Any) -> datetime | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    s = raw.strip()
    try:
        dt = parsedate_to_datetime(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except Exception:
        pass
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except Exception:
        pass
    return None


def parse_entry_datetime(entry: Mapping[str, Any]) -> datetime | None:
    # Strictly prefer original publication/creation timestamps over `updated`
    # so old articles edited/republished later do not bypass freshness checks.
    for parsed_key, raw_key in (
        ("published_parsed", "published"),
        ("created_parsed", "created"),
        ("updated_parsed", "updated"),
    ):
        st = entry.get(parsed_key)
        if st is not None:
            try:
                ts = calendar.timegm(st)
                return datetime.fromtimestamp(ts, tz=timezone.utc)
            except Exception:
                pass
        dt = _parse_raw_dt_str(entry.get(raw_key))
        if dt is not None:
            return dt
    return None


def parse_feed_bytes(
    raw_bytes: bytes,
    source: FeedSource,
    max_entries: int = 40,
) -> list[NewsArticle]:
    parsed = feedparser.parse(raw_bytes)
    entries = parsed.get("entries") or []
    articles: list[NewsArticle] = []

    for entry in entries[:max_entries]:
        title = clean_html_text(str(entry.get("title") or ""), max_len=320)
        if not title:
            continue
        url = str(entry.get("link") or "").strip()
        guid = str(entry.get("id") or entry.get("guid") or url).strip()

        raw_summary = entry.get("summary") or entry.get("description") or ""
        if not raw_summary and isinstance(entry.get("content"), list) and entry["content"]:
            raw_summary = str(entry["content"][0].get("value") or "")
        summary = clean_html_text(str(raw_summary), max_len=1200)

        published_at = parse_entry_datetime(entry)
        articles.append(
            NewsArticle(
                article_hash=compute_article_hash(url, guid, title),
                title_hash=compute_title_hash(title),
                url=url,
                guid=guid,
                source_id=source.id,
                source_name=source.name,
                category=source.category,
                tier=source.tier,
                title=title,
                summary=summary,
                published_at=published_at,
            )
        )

    return articles


def is_article_fresh(
    article: NewsArticle,
    *,
    now_utc: datetime,
    max_age_minutes: int = 90,
) -> bool:
    # Reject undated items (often evergreen/podcast/archive pages with unknown age)
    if article.published_at is None:
        return False
    age = now_utc - article.published_at
    # Allow slight 15-min future clock skew; reject stale items (> max_age_minutes) or bogus far-future dates
    if age < timedelta(minutes=-15):
        return False
    return age <= timedelta(minutes=max_age_minutes)


class FeedMonitor:
    """Async RSS/Atom monitor with ETag/If-Modified-Since caching and per-feed health metrics."""

    def __init__(
        self,
        feeds: Sequence[FeedSource],
        *,
        timeout_seconds: float = 12.0,
        concurrency: int = 10,
        max_entries_per_feed: int = 40,
    ) -> None:
        self.feeds = list(feeds)
        self._timeout = timeout_seconds
        self._sem = asyncio.Semaphore(max(1, concurrency))
        self._max_entries = max_entries_per_feed
        self._client: httpx.AsyncClient | None = None
        self.health: dict[str, FeedHealth] = {
            f.id: FeedHealth(feed_id=f.id, name=f.name, category=f.category, url=f.url)
            for f in self.feeds
        }

    async def start(self) -> None:
        if self._client is None:
            self._client = httpx.AsyncClient(
                timeout=httpx.Timeout(self._timeout, connect=8.0),
                limits=httpx.Limits(max_connections=30, max_keepalive_connections=15),
                headers={
                    "User-Agent": "PolyNewsBot/1.0 (+https://polymarket.com; contact: admin@equicore.tech)",
                    "Accept": "application/rss+xml, application/atom+xml, application/xml, text/xml;q=0.9, */*;q=0.8",
                },
                follow_redirects=True,
            )

    async def close(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    @property
    def client(self) -> httpx.AsyncClient:
        if self._client is None:
            raise RuntimeError("FeedMonitor not started. Call start() first.")
        return self._client

    async def _fetch_one(self, feed: FeedSource, use_conditional: bool = True) -> list[NewsArticle]:
        h = self.health[feed.id]
        req_headers: dict[str, str] = {}
        if use_conditional:
            if h.etag:
                req_headers["If-None-Match"] = h.etag
            if h.last_modified:
                req_headers["If-Modified-Since"] = h.last_modified

        async with self._sem:
            try:
                resp = await self.client.get(feed.url, headers=req_headers)
                h.last_status = resp.status_code

                if resp.status_code == 304:
                    h.last_ok_at = datetime.now(timezone.utc)
                    h.last_error = None
                    h.consecutive_errors = 0
                    h.total_ok += 1
                    h.last_items_count = 0
                    return []

                if resp.status_code != 200:
                    h.consecutive_errors += 1
                    h.total_errors += 1
                    h.last_error = f"HTTP {resp.status_code}"
                    logger.debug("Feed %s HTTP %s", feed.name, resp.status_code)
                    return []

                if resp.headers.get("ETag"):
                    h.etag = resp.headers["ETag"]
                if resp.headers.get("Last-Modified"):
                    h.last_modified = resp.headers["Last-Modified"]

                articles = await asyncio.to_thread(
                    parse_feed_bytes, resp.content, feed, self._max_entries
                )
                h.last_ok_at = datetime.now(timezone.utc)
                h.last_error = None
                h.consecutive_errors = 0
                h.total_ok += 1
                h.last_items_count = len(articles)
                return articles

            except Exception as exc:
                h.last_status = 0
                h.consecutive_errors += 1
                h.total_errors += 1
                h.last_error = str(exc)[:140]
                logger.debug("Feed %s error: %s", feed.name, exc)
                return []

    async def poll_all(self, use_conditional: bool = True) -> list[NewsArticle]:
        results = await asyncio.gather(
            *(self._fetch_one(f, use_conditional=use_conditional) for f in self.feeds),
            return_exceptions=False,
        )
        all_articles: list[NewsArticle] = []
        for batch in results:
            all_articles.extend(batch)
        # Sort newest first so freshest breaking news is evaluated first
        epoch = datetime(1970, 1, 1, tzinfo=timezone.utc)
        all_articles.sort(key=lambda a: a.published_at or epoch, reverse=True)
        return all_articles

    def health_summary(self) -> dict[str, Any]:
        total = len(self.feeds)
        alive = sum(1 for h in self.health.values() if h.consecutive_errors == 0 and h.total_ok > 0)
        errored = [h for h in self.health.values() if h.consecutive_errors > 0]
        return {
            "total": total,
            "alive": alive,
            "errored_count": len(errored),
            "errored": errored,
        }
