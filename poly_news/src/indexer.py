from __future__ import annotations

import math
import re
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from typing import Iterable, Sequence

from .polymarket_api import ActiveMarket

_WORD_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9'.-]{1,}")
_PROPER_PHRASE_RE = re.compile(r"\b(?:[A-Z][a-z0-9'.-]+|[A-Z]{2,}[0-9]*)(?:\s+(?:[A-Z][a-z0-9'.-]+|[A-Z]{2,}[0-9]*)){0,3}\b")
_TICKER_OR_CODE_RE = re.compile(r"\b(?:[A-Z]{2,6}|[A-Z]+-\d+(?:\.\d+)?|GPT-\d+[a-z]?|\$\d[\d,.]*[KMBkmb]?)\b")

_STOPWORDS: frozenset[str] = frozenset(
    {
        # Common English stopwords
        "a", "an", "and", "are", "as", "at", "be", "been", "being", "but", "by", "can",
        "could", "did", "do", "does", "doing", "done", "for", "from", "had", "has", "have",
        "having", "he", "her", "here", "hers", "him", "his", "how", "if", "in", "into",
        "is", "it", "its", "just", "may", "might", "more", "most", "must", "no", "nor",
        "not", "now", "of", "off", "on", "once", "only", "or", "other", "our", "out",
        "over", "own", "same", "she", "should", "so", "some", "such", "than", "that",
        "the", "their", "theirs", "them", "then", "there", "these", "they", "this",
        "those", "through", "to", "too", "under", "until", "up", "very", "was", "we",
        "were", "what", "when", "where", "which", "while", "who", "whom", "why", "will",
        "with", "would", "yes", "yet", "you", "your", "about", "above", "after", "again",
        "against", "all", "also", "any", "back", "because", "before", "below", "between",
        "both", "during", "each", "even", "few", "first", "get", "gets", "got", "going",
        "last", "less", "like", "make", "makes", "made", "many", "much", "new", "next",
        "one", "two", "three", "four", "five", "six", "seven", "eight", "nine", "ten",
        "still", "take", "takes", "taken", "time", "times", "well", "way", "year", "years",
        "month", "months", "week", "weeks", "day", "days", "today", "yesterday", "tomorrow",
        "says", "said", "say", "saying", "told", "tell", "report", "reports", "reported",
        "reportedly", "according", "amid", "says", "ahead", "plan", "plans", "set", "sets",
        "see", "sees", "seen", "show", "shows", "keep", "keeps", "come", "comes", "around",
        "per", "via", "within", "without", "whether", "however", "another", "still",
        # Days / Months / Years (avoid matching solely on calendar dates)
        "monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday",
        "january", "february", "march", "april", "june", "july", "august", "september",
        "october", "november", "december", "jan", "feb", "mar", "apr", "jun", "jul", "aug",
        "sep", "sept", "oct", "nov", "dec", "2024", "2025", "2026", "2027", "2028", "2029", "2030",
        # Polymarket / News boilerplate
        "polymarket", "market", "markets", "resolve", "resolves", "resolved", "resolution",
        "criteria", "otherwise", "consensus", "credible", "reporting", "official", "officially",
        "source", "sources", "primary", "question", "outcome", "outcomes", "announce",
        "announced", "announcement", "confirm", "confirmed", "statement", "statements",
        "eastern", "utc", "est", "edt", "et", "pm", "am", "date", "end", "ends", "close",
        "closing", "price", "prices", "reach", "reaches", "hit", "hits", "dip", "dips",
        "high", "higher", "low", "lower", "win", "wins", "winning", "winner", "lose",
        "top", "best", "change", "changes", "continue", "continues", "happen", "happens",
        "occur", "occurs", "news", "breaking", "update", "updates", "live", "watch",
        "read", "story", "stories", "article", "percent", "million", "billion", "trillion",
        "usd", "dollar", "dollars", "us", "u.s", "u.s.", "usa", "united", "states",
        "american", "world", "global", "international", "national", "country", "company",
        "companies", "firm", "firms", "group", "ceo", "chief", "executive", "president",
        "leader", "leaders", "minister", "officials", "people", "public", "state",
        "deal", "deals", "talks", "move", "moves", "big", "major", "latest", "part",
    }
)

# Domain synonym/alias expansion so official terms & abbreviations match cleanly
_ALIAS_MAP: dict[str, tuple[str, ...]] = {
    "fed": ("fomc", "federal_reserve"),
    "fomc": ("fed", "federal_reserve"),
    "federal_reserve": ("fed", "fomc"),
    "sec": ("securities_exchange_commission",),
    "ecb": ("european_central_bank",),
    "btc": ("bitcoin",),
    "bitcoin": ("btc",),
    "eth": ("ethereum",),
    "ethereum": ("eth",),
    "sol": ("solana",),
    "solana": ("sol",),
    "xrp": ("ripple",),
    "ripple": ("xrp",),
    "openai": ("chatgpt",),
    "chatgpt": ("openai",),
    "scotus": ("supreme_court",),
    "supreme_court": ("scotus",),
    "potus": ("white_house",),
    "doj": ("justice_department",),
    "fda": ("food_drug_administration",),
    "ftc": ("federal_trade_commission",),
    "cftc": ("commodity_futures",),
    "boe": ("bank_of_england",),
    "boj": ("bank_of_japan",),
}

_MULTIWORD_ENTITIES: tuple[tuple[str, str], ...] = (
    ("federal reserve", "federal_reserve"),
    ("interest rate", "interest_rate"),
    ("interest rates", "interest_rate"),
    ("rate cut", "rate_cut"),
    ("rate hike", "rate_hike"),
    ("basis points", "bps"),
    ("government shutdown", "government_shutdown"),
    ("supreme court", "supreme_court"),
    ("white house", "white_house"),
    ("executive order", "executive_order"),
    ("spot etf", "spot_etf"),
    ("bitcoin etf", "bitcoin_etf"),
    ("ethereum etf", "ethereum_etf"),
    ("presidential election", "presidential_election"),
    ("box office", "box_office"),
    ("top grossing", "top_grossing"),
    ("european central bank", "european_central_bank"),
    ("bank of england", "bank_of_england"),
    ("bank of japan", "bank_of_japan"),
    ("justice department", "justice_department"),
    ("department of justice", "justice_department"),
    ("securities and exchange commission", "securities_exchange_commission"),
    ("marine le pen", "marine_le_pen"),
    ("elon musk", "elon_musk"),
    ("donald trump", "donald_trump"),
    ("jerome powell", "jerome_powell"),
    ("kevin warsh", "kevin_warsh"),
    ("sam altman", "sam_altman"),
    ("jensen huang", "jensen_huang"),
    ("satya nadella", "satya_nadella"),
    ("sundar pichai", "sundar_pichai"),
    ("tim cook", "tim_cook"),
    ("mark zuckerberg", "mark_zuckerberg"),
    ("volodymyr zelensky", "zelensky"),
    ("vladimir putin", "vladimir_putin"),
    ("benjamin netanyahu", "netanyahu"),
    ("xi jinping", "xi_jinping"),
    ("goldman sachs", "goldman_sachs"),
    ("jp morgan", "jpmorgan"),
    ("jpmorgan chase", "jpmorgan"),
    ("bank of america", "bank_of_america"),
    ("morgan stanley", "morgan_stanley"),
)

_BOILERPLATE_SENTENCE_RE = re.compile(
    r"(?:This market will resolve|The resolution source|Primary resolution source|"
    r"consensus of credible reporting|Associated Press|Fox News|NBC News|CNN|Reuters|"
    r"If no consensus|Note that this market).*?(?:\.|$)",
    re.IGNORECASE,
)


def _normalize_token(raw: str) -> str:
    tok = raw.strip("'.-").lower()
    if tok.endswith("'s") and len(tok) > 3:
        tok = tok[:-2]
    if tok.endswith("s") and len(tok) > 4 and not tok.endswith(("ss", "us", "is", "bps")):
        # Light plural normalization for common nouns (tariffs->tariff, rates->rate, sanctions->sanction)
        base = tok[:-1]
        if base not in _STOPWORDS:
            tok = base
    return tok


def extract_terms_and_entities(text: str) -> tuple[list[str], set[str]]:
    """Extract normalized search tokens and proper/named entities from text.

    Returns:
      - tokens: list of normalized tokens (preserving multiplicity for BM25 TF)
      - named_entities: set of proper nouns, tickers, acronyms, and canonical multi-word entities
    """
    if not text:
        return [], set()

    lower_text = text.lower()
    tokens: list[str] = []
    named: set[str] = set()

    # 1. Canonical multi-word domain phrases
    for phrase, canon in _MULTIWORD_ENTITIES:
        if phrase in lower_text:
            named.add(canon)
            tokens.append(canon)
            for alias in _ALIAS_MAP.get(canon, ()):
                named.add(alias)
                tokens.append(alias)

    # 2. Tickers / codes / model names (SEC, FOMC, BTC, GPT-6, $35,000)
    for m in _TICKER_OR_CODE_RE.finditer(text):
        raw = m.group(0)
        norm = _normalize_token(raw)
        if len(norm) >= 2 and norm not in _STOPWORDS:
            named.add(norm)
            for alias in _ALIAS_MAP.get(norm, ()):
                named.add(alias)

    # 3. Capitalized proper nouns & multi-word capitalized phrases
    for m in _PROPER_PHRASE_RE.finditer(text):
        phrase = m.group(0).strip()
        parts = [_normalize_token(p) for p in phrase.split()]
        clean_parts = [p for p in parts if len(p) >= 2 and p not in _STOPWORDS]
        if len(clean_parts) >= 2:
            joined = "_".join(clean_parts[:3])
            named.add(joined)
            tokens.append(joined)
        for p in clean_parts:
            if len(p) >= 3 or p in _ALIAS_MAP:
                named.add(p)

    # 4. All normalized unigrams
    for m in _WORD_RE.finditer(text):
        norm = _normalize_token(m.group(0))
        if len(norm) < 2 or norm in _STOPWORDS:
            continue
        if norm.isdigit() and len(norm) < 4:
            continue
        tokens.append(norm)
        for alias in _ALIAS_MAP.get(norm, ()):
            tokens.append(alias)

    return tokens, named


def _clean_description_snippet(description: str, max_chars: int = 420) -> str:
    if not description:
        return ""
    cleaned = _BOILERPLATE_SENTENCE_RE.sub(" ", description[:900])
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned[:max_chars]


@dataclass(slots=True)
class IndexedMarketDoc:
    market: ActiveMarket
    tf: Counter[str]
    doc_len: int
    anchor_tokens: frozenset[str]  # tokens from question + event_title
    named_entities: frozenset[str]  # proper/named entities from question + event_title


@dataclass(slots=True)
class MarketMatch:
    market: ActiveMarket
    bm25_score: float
    rare_entity_hits: list[str]
    title_entity_hits: list[str]
    matched_tokens: list[str]


class MarketIndex:
    """Fast in-memory BM25 + rare/named entity index over active Polymarket markets (NO LLM)."""

    def __init__(self, k1: float = 1.5, b: float = 0.75) -> None:
        self.k1 = k1
        self.b = b
        self._docs: list[IndexedMarketDoc] = []
        self._postings: dict[str, list[int]] = defaultdict(list)
        self._df: dict[str, int] = {}
        self._idf: dict[str, float] = {}
        self._avg_doc_len: float = 1.0
        self._by_condition_id: dict[str, ActiveMarket] = {}

    @property
    def size(self) -> int:
        return len(self._docs)

    def get_market(self, condition_id: str) -> ActiveMarket | None:
        return self._by_condition_id.get(condition_id)

    def all_markets(self) -> list[ActiveMarket]:
        return [d.market for d in self._docs]

    def rebuild(self, markets: Sequence[ActiveMarket]) -> int:
        self._docs = []
        self._postings = defaultdict(list)
        self._df = {}
        self._idf = {}
        self._by_condition_id = {}

        total_len = 0
        for mkt in markets:
            q_tokens, q_named = extract_terms_and_entities(mkt.question)
            ev_tokens, ev_named = extract_terms_and_entities(mkt.event_title)
            desc_snippet = _clean_description_snippet(mkt.description)
            d_tokens, _ = extract_terms_and_entities(desc_snippet)

            # Weight question 3x, event title 2x, cleaned description snippet 1x
            tf: Counter[str] = Counter()
            for t in q_tokens:
                tf[t] += 3
            for t in ev_tokens:
                tf[t] += 2
            for t in d_tokens:
                tf[t] += 1

            if not tf:
                continue

            anchor = frozenset(q_tokens) | frozenset(ev_tokens)
            named = frozenset(q_named) | frozenset(ev_named)
            doc_len = sum(tf.values())
            doc_idx = len(self._docs)
            self._docs.append(
                IndexedMarketDoc(
                    market=mkt,
                    tf=tf,
                    doc_len=doc_len,
                    anchor_tokens=anchor,
                    named_entities=named,
                )
            )
            self._by_condition_id[mkt.condition_id] = mkt
            total_len += doc_len

            for term in tf:
                self._postings[term].append(doc_idx)

        n_docs = len(self._docs)
        self._avg_doc_len = (total_len / n_docs) if n_docs > 0 else 1.0
        # Use minimum corpus floor N_eff=100 so IDF and BM25 stay scale-consistent in small test corpora
        n_eff = max(n_docs, 100)
        for term, doc_ids in self._postings.items():
            df = len(doc_ids)
            self._df[term] = df
            self._idf[term] = math.log((n_eff - df + 0.5) / (df + 0.5) + 1.0)

        return n_docs

    def _is_rare_or_named(self, term: str, doc: IndexedMarketDoc) -> bool:
        """Check whether a matched anchor term qualifies as a rare/named entity match."""
        if term not in doc.anchor_tokens and term not in doc.named_entities:
            return False
        n_docs = max(len(self._docs), 1)
        df = self._df.get(term, 1)
        # Filter out terms that appear in too many markets (ubiquitous noise in large index)
        max_allowed_df = max(25, int(n_docs * 0.12))
        if n_docs >= 30 and df > max_allowed_df:
            return False
        # Multi-word phrase, named entity, ticker/alias, or genuinely rare anchor token
        if term in doc.named_entities or "_" in term:
            return True
        return self._idf.get(term, 0.0) >= 2.2

    def match_article(
        self,
        *,
        title: str,
        summary: str = "",
        min_rare_entity_matches: int = 2,
        min_bm25_score: float = 4.5,
        top_k: int = 2,
    ) -> list[MarketMatch]:
        """Match a fresh news article against indexed markets using BM25 + rare/named entity overlap."""
        if not self._docs or not title:
            return []

        title_tokens, title_named = extract_terms_and_entities(title)
        sum_tokens, sum_named = extract_terms_and_entities(summary[:1200] if summary else "")

        title_set = set(title_tokens) | title_named
        query_terms = set(title_tokens) | set(sum_tokens) | title_named | sum_named
        if not query_terms:
            return []

        # Weight title terms 2x relative to summary-only terms
        query_weights: dict[str, float] = {}
        for t in query_terms:
            query_weights[t] = 2.0 if t in title_set else 1.0

        candidate_scores: dict[int, float] = defaultdict(float)
        candidate_hits: dict[int, list[str]] = defaultdict(list)

        for term, q_weight in query_weights.items():
            postings = self._postings.get(term)
            if not postings:
                continue
            idf = self._idf.get(term, 0.0)
            for doc_idx in postings:
                doc = self._docs[doc_idx]
                freq = doc.tf.get(term, 0)
                if freq <= 0:
                    continue
                denom = freq + self.k1 * (1.0 - self.b + self.b * (doc.doc_len / self._avg_doc_len))
                score = idf * ((freq * (self.k1 + 1.0)) / denom) * q_weight
                candidate_scores[doc_idx] += score
                candidate_hits[doc_idx].append(term)

        matches: list[MarketMatch] = []
        for doc_idx, score in candidate_scores.items():
            if score < min_bm25_score:
                continue
            doc = self._docs[doc_idx]
            hits = sorted(set(candidate_hits[doc_idx]))

            rare_hits = [t for t in hits if self._is_rare_or_named(t, doc)]
            # Avoid double-counting alias/sub-token redundancy (e.g., 'fed' and 'fomc' and 'federal_reserve' as 3 separate entities)
            distinct_rare = _dedup_alias_group(rare_hits)
            title_rare = [t for t in distinct_rare if t in title_set]

            if len(distinct_rare) < min_rare_entity_matches:
                continue
            # Require at least 1 strong entity match directly in the headline (prevents noisy body-only triggers)
            if not title_rare:
                continue

            matches.append(
                MarketMatch(
                    market=doc.market,
                    bm25_score=round(score, 3),
                    rare_entity_hits=distinct_rare,
                    title_entity_hits=title_rare,
                    matched_tokens=hits,
                )
            )

        matches.sort(
            key=lambda m: (len(m.rare_entity_hits), len(m.title_entity_hits), m.bm25_score),
            reverse=True,
        )
        return matches[: max(1, top_k)]


def _dedup_alias_group(terms: Iterable[str]) -> list[str]:
    """Collapse synonyms (e.g. btc/bitcoin, fed/fomc/federal_reserve) and compound overlaps into distinct concepts."""
    ordered = sorted(set(terms), key=lambda s: (-len(s), s))
    kept: list[str] = []
    seen_concepts: set[str] = set()

    for t in ordered:
        # Build canonical concept family for term
        family = {t} | set(_ALIAS_MAP.get(t, ()))
        if family & seen_concepts:
            continue
        # If this unigram is already contained inside a kept multi-word entity (e.g. 'powell' inside 'jerome_powell'), skip duplicate
        if "_" not in t and any("_" in k and t in k.split("_") for k in kept):
            continue
        kept.append(t)
        seen_concepts.update(family)

    return kept
