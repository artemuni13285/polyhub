"""Strict sports match parser and entity matcher between Polymarket and sharp bookmakers.

Design principle: NEVER guess. Any ambiguity (handicaps/spreads, totals, map-specific markets,
halftime/props, futures, youth/women's mismatch, single-opponent match, >6h time drift, or
multiple candidate sharp events) is rejected strictly with SKIP_MATCH_AMBIGUOUS.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Sequence


@dataclass(frozen=True, slots=True)
class SharpEvent:
    event_id: str
    sport: str  # "nba" | "nhl" | "soccer" | "tennis" | "ufc" | "cs2"
    league: str
    home_team: str
    away_team: str
    start_time_utc: datetime
    bookmaker: str
    odds_home: float
    odds_away: float
    odds_draw: float | None = None  # present for 3-way soccer lines
    is_three_way: bool = False
    lay_odds_home: float | None = None  # Matchbook exchange lay odds for mid(back, lay) devig
    lay_odds_away: float | None = None
    lay_odds_draw: float | None = None


@dataclass(frozen=True, slots=True)
class PolyMarketLeg:
    condition_id: str
    question: str
    event_slug: str
    outcome_label: str  # e.g. "Celtics", "Draw", "Arsenal (No)"
    token_id: str
    role: str  # "home" | "away" | "draw"
    target_team: str  # raw team name for this leg (or "DRAW")
    end_date_utc: datetime | None = None
    is_complement: bool = False  # True for NO-legs on 3-way binary soccer markets (fair = 1 - p_yes)
    fee_schedule_rate: float | None = None  # Gamma feeSchedule.rate (None -> use bot config V3 default 0.05)
    fee_schedule_exponent: float | None = None


@dataclass(frozen=True, slots=True)
class ParsedPolyMatch:
    ok: bool
    reason: str = ""
    event_id: str = ""
    event_slug: str = ""
    title: str = ""
    sport: str = ""
    team_a: str = ""
    team_b: str = ""
    start_time_utc: datetime | None = None
    is_three_way: bool = False
    legs: tuple[PolyMarketLeg, ...] = field(default_factory=tuple)


@dataclass(frozen=True, slots=True)
class MatchOutcomeMapping:
    ok: bool
    reason: str = ""
    sharp_event: SharpEvent | None = None
    # Each leg paired with its sharp decimal odd & index inside devig_power input
    # order: (home, away) for 2-way or (home, draw, away) for 3-way
    leg_to_sharp_index: dict[str, int] = field(default_factory=dict)  # token_id -> 0/1/(2)
    time_diff_hours: float = 0.0


# Hard disqualifiers: spreads, totals, halves, periods, maps, sets, props, futures
DISQUALIFIER_RE = re.compile(
    r"\b("
    r"spread|handicap|over/?under|o/u|total\s+points|total\s+goals|total\s+runs|"
    r"exact\s+score|correct\s+score|both\s+teams\s+to\s+score|btts|"
    r"halftime|half\s*time|first\s+half|1st\s+half|second\s+half|2nd\s+half|"
    r"1st\s+quarter|2nd\s+quarter|3rd\s+quarter|4th\s+quarter|1q|2q|3q|4q|"
    r"1st\s+period|2nd\s+period|3rd\s+period|"
    r"map\s*[1-5]|game\s*[1-5]\s+winner|set\s*[1-5]\s+winner|round\s*[1-5]|"
    r"points|rebounds|assists|touchdowns|home\s+runs|strikeouts|aces|corners|cards|"
    r"method\s+of\s+victory|by\s+ko|by\s+submission|go\s+the\s+distance|"
    r"champion|championship|finals|stanley\s+cup|super\s+bowl|world\s+cup\s+winner|"
    r"mvp|rookie\s+of\s+the\s+year|calder|cy\s+young|ballon|ranking|retire|retirement|"
    r"qualify|relegated|top\s+\d+|make\s+the\s+playoffs|win\s+the\s+series|"
    r"moneyline\s+alt|alternate|combo|parlay|double\s+chance|draw\s+no\s+bet|dnb"
    r")\b",
    re.IGNORECASE,
)

# Explicit handicap / O-U numeric line patterns like "(-4.5)", "+1.5", "O/U 220.5" (excluding ISO dates like 2026-12-15)
LINE_NUMBER_RE = re.compile(r"(?:(?<![\d-])[+-]\d+(?:\.\d+)?|\bo/u\s*\d+(?:\.\d+)?)", re.IGNORECASE)

# Gender / age / reserve qualifiers — must match symmetrically on both sides
CATEGORY_MARKER_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("women", re.compile(r"\b(women|womens|woman|wnba|wta|ladies|feminin|femenino|frauen|\(w\))\b", re.IGNORECASE)),
    ("u23", re.compile(r"\b(u-?23|under\s*23)\b", re.IGNORECASE)),
    ("u21", re.compile(r"\b(u-?21|under\s*21)\b", re.IGNORECASE)),
    ("u20", re.compile(r"\b(u-?20|under\s*20)\b", re.IGNORECASE)),
    ("u19", re.compile(r"\b(u-?19|under\s*19)\b", re.IGNORECASE)),
    ("u18", re.compile(r"\b(u-?18|under\s*18)\b", re.IGNORECASE)),
    ("youth", re.compile(r"\b(youth|academy|junior|juniors|reserves|reserve|\bii\b|\bb\s+team\b)\b", re.IGNORECASE)),
)

# Canonical entity synonym dictionary across NBA, NHL, Soccer, CS2/Esports
CANONICAL_ALIASES: dict[str, str] = {
    # --- NBA (all 30 teams) ---
    "hawks": "atlanta hawks",
    "atlanta hawks": "atlanta hawks",
    "atlanta": "atlanta hawks",
    "celtics": "boston celtics",
    "boston celtics": "boston celtics",
    "nets": "brooklyn nets",
    "brooklyn nets": "brooklyn nets",
    "hornets": "charlotte hornets",
    "charlotte hornets": "charlotte hornets",
    "bulls": "chicago bulls",
    "chicago bulls": "chicago bulls",
    "cavaliers": "cleveland cavaliers",
    "cavs": "cleveland cavaliers",
    "cleveland cavaliers": "cleveland cavaliers",
    "mavericks": "dallas mavericks",
    "mavs": "dallas mavericks",
    "dallas mavericks": "dallas mavericks",
    "nuggets": "denver nuggets",
    "denver nuggets": "denver nuggets",
    "pistons": "detroit pistons",
    "detroit pistons": "detroit pistons",
    "warriors": "golden state warriors",
    "gsw": "golden state warriors",
    "golden state warriors": "golden state warriors",
    "rockets": "houston rockets",
    "houston rockets": "houston rockets",
    "pacers": "indiana pacers",
    "indiana pacers": "indiana pacers",
    "clippers": "los angeles clippers",
    "la clippers": "los angeles clippers",
    "los angeles clippers": "los angeles clippers",
    "lakers": "los angeles lakers",
    "la lakers": "los angeles lakers",
    "los angeles lakers": "los angeles lakers",
    "grizzlies": "memphis grizzlies",
    "memphis grizzlies": "memphis grizzlies",
    "heat": "miami heat",
    "miami heat": "miami heat",
    "bucks": "milwaukee bucks",
    "milwaukee bucks": "milwaukee bucks",
    "timberwolves": "minnesota timberwolves",
    "wolves nba": "minnesota timberwolves",
    "minnesota timberwolves": "minnesota timberwolves",
    "pelicans": "new orleans pelicans",
    "new orleans pelicans": "new orleans pelicans",
    "knicks": "new york knicks",
    "ny knicks": "new york knicks",
    "new york knicks": "new york knicks",
    "thunder": "oklahoma city thunder",
    "okc": "oklahoma city thunder",
    "okc thunder": "oklahoma city thunder",
    "oklahoma city thunder": "oklahoma city thunder",
    "magic": "orlando magic",
    "orlando magic": "orlando magic",
    "76ers": "philadelphia 76ers",
    "sixers": "philadelphia 76ers",
    "philly 76ers": "philadelphia 76ers",
    "philadelphia 76ers": "philadelphia 76ers",
    "suns": "phoenix suns",
    "phoenix suns": "phoenix suns",
    "trail blazers": "portland trail blazers",
    "blazers": "portland trail blazers",
    "portland trail blazers": "portland trail blazers",
    "kings": "sacramento kings",
    "sacramento kings": "sacramento kings",
    "spurs": "san antonio spurs",
    "san antonio spurs": "san antonio spurs",
    "raptors": "toronto raptors",
    "toronto raptors": "toronto raptors",
    "jazz": "utah jazz",
    "utah jazz": "utah jazz",
    "wizards": "washington wizards",
    "washington wizards": "washington wizards",
    # --- NHL (all 32 teams) ---
    "ducks": "anaheim ducks",
    "anaheim ducks": "anaheim ducks",
    "bruins": "boston bruins",
    "boston bruins": "boston bruins",
    "sabres": "buffalo sabres",
    "buffalo sabres": "buffalo sabres",
    "flames": "calgary flames",
    "calgary flames": "calgary flames",
    "hurricanes": "carolina hurricanes",
    "canes": "carolina hurricanes",
    "carolina hurricanes": "carolina hurricanes",
    "blackhawks": "chicago blackhawks",
    "chicago blackhawks": "chicago blackhawks",
    "avalanche": "colorado avalanche",
    "avs": "colorado avalanche",
    "colorado avalanche": "colorado avalanche",
    "blue jackets": "columbus blue jackets",
    "columbus blue jackets": "columbus blue jackets",
    "stars": "dallas stars",
    "dallas stars": "dallas stars",
    "red wings": "detroit red wings",
    "detroit red wings": "detroit red wings",
    "oilers": "edmonton oilers",
    "edmonton oilers": "edmonton oilers",
    "panthers": "florida panthers",
    "florida panthers": "florida panthers",
    "la kings": "los angeles kings",
    "los angeles kings": "los angeles kings",
    "wild": "minnesota wild",
    "minnesota wild": "minnesota wild",
    "canadiens": "montreal canadiens",
    "habs": "montreal canadiens",
    "montreal canadiens": "montreal canadiens",
    "predators": "nashville predators",
    "preds": "nashville predators",
    "nashville predators": "nashville predators",
    "devils": "new jersey devils",
    "nj devils": "new jersey devils",
    "new jersey devils": "new jersey devils",
    "islanders": "new york islanders",
    "ny islanders": "new york islanders",
    "new york islanders": "new york islanders",
    "rangers": "new york rangers",
    "ny rangers": "new york rangers",
    "new york rangers": "new york rangers",
    "senators": "ottawa senators",
    "sens": "ottawa senators",
    "ottawa senators": "ottawa senators",
    "flyers": "philadelphia flyers",
    "philadelphia flyers": "philadelphia flyers",
    "penguins": "pittsburgh penguins",
    "pens": "pittsburgh penguins",
    "pittsburgh penguins": "pittsburgh penguins",
    "sharks": "san jose sharks",
    "san jose sharks": "san jose sharks",
    "kraken": "seattle kraken",
    "seattle kraken": "seattle kraken",
    "blues": "st louis blues",
    "st louis blues": "st louis blues",
    "saint louis blues": "st louis blues",
    "lightning": "tampa bay lightning",
    "bolts": "tampa bay lightning",
    "tampa bay lightning": "tampa bay lightning",
    "maple leafs": "toronto maple leafs",
    "leafs": "toronto maple leafs",
    "toronto maple leafs": "toronto maple leafs",
    "utah hockey club": "utah hockey club",
    "utah hc": "utah hockey club",
    "utah mammoth": "utah hockey club",
    "mammoth": "utah hockey club",
    "canucks": "vancouver canucks",
    "vancouver canucks": "vancouver canucks",
    "golden knights": "vegas golden knights",
    "vgk": "vegas golden knights",
    "vegas golden knights": "vegas golden knights",
    "capitals": "washington capitals",
    "caps": "washington capitals",
    "washington capitals": "washington capitals",
    "jets": "winnipeg jets",
    "winnipeg jets": "winnipeg jets",
    # --- Top Soccer (EPL, La Liga, UCL, Bundesliga, Serie A, Ligue 1) ---
    "man city": "manchester city",
    "manchester city": "manchester city",
    "manchester city fc": "manchester city",
    "man utd": "manchester united",
    "man united": "manchester united",
    "manchester utd": "manchester united",
    "manchester united": "manchester united",
    "manchester united fc": "manchester united",
    "tottenham": "tottenham hotspur",
    "tottenham hotspur": "tottenham hotspur",
    "tottenham hotspur fc": "tottenham hotspur",
    "wolves": "wolverhampton wanderers",
    "wolverhampton": "wolverhampton wanderers",
    "wolverhampton wanderers": "wolverhampton wanderers",
    "nottm forest": "nottingham forest",
    "nottingham forest": "nottingham forest",
    "newcastle": "newcastle united",
    "newcastle utd": "newcastle united",
    "newcastle united": "newcastle united",
    "west ham": "west ham united",
    "west ham united": "west ham united",
    "brighton": "brighton and hove albion",
    "brighton hove albion": "brighton and hove albion",
    "brighton and hove albion": "brighton and hove albion",
    "arsenal": "arsenal",
    "arsenal fc": "arsenal",
    "chelsea": "chelsea",
    "chelsea fc": "chelsea",
    "liverpool": "liverpool",
    "liverpool fc": "liverpool",
    "aston villa": "aston villa",
    "crystal palace": "crystal palace",
    "everton": "everton",
    "fulham": "fulham",
    "brentford": "brentford",
    "bournemouth": "afc bournemouth",
    "afc bournemouth": "afc bournemouth",
    "leicester": "leicester city",
    "leicester city": "leicester city",
    "ipswich": "ipswich town",
    "ipswich town": "ipswich town",
    "southampton": "southampton",
    "psg": "paris saint germain",
    "paris sg": "paris saint germain",
    "paris saint germain": "paris saint germain",
    "real madrid": "real madrid",
    "real madrid cf": "real madrid",
    "barca": "fc barcelona",
    "barcelona": "fc barcelona",
    "fc barcelona": "fc barcelona",
    "atletico": "atletico madrid",
    "atletico madrid": "atletico madrid",
    "atletico de madrid": "atletico madrid",
    "athletic bilbao": "athletic club",
    "athletic club": "athletic club",
    "athletic club bilbao": "athletic club",
    "betis": "real betis",
    "real betis": "real betis",
    "real sociedad": "real sociedad",
    "sevilla": "sevilla",
    "villarreal": "villarreal",
    "bayern": "bayern munich",
    "bayern munich": "bayern munich",
    "fc bayern munich": "bayern munich",
    "fc bayern munchen": "bayern munich",
    "bayern munchen": "bayern munich",
    "dortmund": "borussia dortmund",
    "bvb": "borussia dortmund",
    "borussia dortmund": "borussia dortmund",
    "leverkusen": "bayer leverkusen",
    "bayer leverkusen": "bayer leverkusen",
    "bayer 04 leverkusen": "bayer leverkusen",
    "rb leipzig": "rb leipzig",
    "leipzig": "rb leipzig",
    "inter": "inter milan",
    "inter milan": "inter milan",
    "fc internazionale": "inter milan",
    "internazionale": "inter milan",
    "ac milan": "ac milan",
    "milan": "ac milan",
    "juve": "juventus",
    "juventus": "juventus",
    "napoli": "napoli",
    "ssc napoli": "napoli",
    "as roma": "as roma",
    "roma": "as roma",
    "lazio": "lazio",
    "atalanta": "atalanta",
    "fiorentina": "fiorentina",
    # --- CS2 / Esports ---
    "navi": "natus vincere",
    "na vi": "natus vincere",
    "natus vincere": "natus vincere",
    "g2": "g2 esports",
    "g2 esports": "g2 esports",
    "faze": "faze clan",
    "faze clan": "faze clan",
    "vitality": "team vitality",
    "team vitality": "team vitality",
    "spirit": "team spirit",
    "team spirit": "team spirit",
    "mouz": "mousesports",
    "mousesports": "mousesports",
    "liquid": "team liquid",
    "team liquid": "team liquid",
    "nip": "ninjas in pyjamas",
    "ninjas in pyjamas": "ninjas in pyjamas",
    "vp": "virtus pro",
    "virtus pro": "virtus pro",
    "furia": "furia esports",
    "furia esports": "furia esports",
    "heroic": "heroic",
    "astralis": "astralis",
    "eternal fire": "eternal fire",
    "mongolz": "the mongolz",
    "the mongolz": "the mongolz",
    "falcons": "team falcons",
    "team falcons": "team falcons",
    "complexity": "complexity gaming",
    "complexity gaming": "complexity gaming",
    "3dmax": "3dmax",
    "pain": "pain gaming",
    "pain gaming": "pain gaming",
    "mibr": "mibr",
    "imperial": "imperial esports",
    "imperial esports": "imperial esports",
    "fnatic": "fnatic",
    "big": "big clan",
    "big clan": "big clan",
    "cloud9": "cloud9",
    "c9": "cloud9",
    "og": "og esports",
    "ence": "ence",
    "aurora": "aurora gaming",
    "aurora gaming": "aurora gaming",
    "gamerlegion": "gamerlegion",
    "betboom": "betboom team",
    "betboom team": "betboom team",
}

# Sport-specific overrides where a nickname is shared across sports (e.g. Spurs, Kings, Panthers, Rangers)
SPORT_ALIAS_OVERRIDES: dict[tuple[str, str], str] = {
    ("soccer", "spurs"): "tottenham hotspur",
    ("nba", "spurs"): "san antonio spurs",
    ("nba", "kings"): "sacramento kings",
    ("nhl", "kings"): "los angeles kings",
    ("nhl", "rangers"): "new york rangers",
    ("soccer", "rangers"): "rangers fc",
    ("nba", "wolves"): "minnesota timberwolves",
    ("soccer", "wolves"): "wolverhampton wanderers",
    ("nhl", "jets"): "winnipeg jets",
    ("nhl", "panthers"): "florida panthers",
    ("nhl", "giants"): "giants",
}

STRIP_CLUB_TOKENS = {"fc", "cf", "sc", "afc", "cfc", "ssc", "sv", "fk", "sk", "bc", "hc", "club"}


def extract_category_markers(text: str) -> frozenset[str]:
    markers: set[str] = set()
    for tag, pattern in CATEGORY_MARKER_PATTERNS:
        if pattern.search(text or ""):
            markers.add(tag)
    return frozenset(markers)


def _strip_accents(s: str) -> str:
    nfkd = unicodedata.normalize("NFKD", s)
    return "".join(ch for ch in nfkd if not unicodedata.combining(ch))


def normalize_entity_name(name: str, sport: str = "") -> str:
    """Normalize a team or player name into a canonical comparable string."""
    s = _strip_accents(str(name or "").strip().lower())
    # Remove parenthetical qualifiers like "(BO3)" or "(USA)"
    s = re.sub(r"\([^)]*\)", " ", s)
    s = s.replace("&", " and ")
    s = re.sub(r"['’`.\-/]", " ", s)
    s = re.sub(r"[^a-z0-9\s]", " ", s)
    s = re.sub(r"\s+", " ", s).strip()
    if not s:
        return ""

    sp = (sport or "").strip().lower()
    if sp and (sp, s) in SPORT_ALIAS_OVERRIDES:
        return SPORT_ALIAS_OVERRIDES[(sp, s)]
    if s in CANONICAL_ALIASES:
        return CANONICAL_ALIASES[s]

    # Try stripping generic club suffixes (FC, CF, SC, etc.) for soccer/esports
    tokens = [tok for tok in s.split() if tok not in STRIP_CLUB_TOKENS]
    stripped = " ".join(tokens).strip()
    if sp and (sp, stripped) in SPORT_ALIAS_OVERRIDES:
        return SPORT_ALIAS_OVERRIDES[(sp, stripped)]
    if stripped in CANONICAL_ALIASES:
        return CANONICAL_ALIASES[stripped]
    return stripped or s


def entities_match(name_a: str, name_b: str, sport: str = "") -> bool:
    """Return True only when two entity names unambiguously refer to the same team or athlete."""
    # Guard gender/age/reserve category consistency first
    if extract_category_markers(name_a) != extract_category_markers(name_b):
        return False

    na = normalize_entity_name(name_a, sport=sport)
    nb = normalize_entity_name(name_b, sport=sport)
    if not na or not nb:
        return False
    if na == nb:
        return True

    sp = (sport or "").strip().lower()

    # Individual sports (Tennis / UFC): support "C. Alcaraz" <-> "Carlos Alcaraz" and reversed "Alcaraz, Carlos"
    if sp in ("tennis", "ufc", "mma"):
        ta = na.split()
        tb = nb.split()
        if len(ta) >= 2 and len(tb) >= 2:
            # Reversed order ("alcaraz carlos" vs "carlos alcaraz")
            if set(ta) == set(tb):
                return True
            # Same surname + matching first initial ("c alcaraz" vs "carlos alcaraz")
            if ta[-1] == tb[-1] and len(ta[-1]) >= 3 and ta[0][0] == tb[0][0]:
                # Reject if both have full distinct first names (e.g., "venus williams" vs "victoria williams")
                if len(ta[0]) == 1 or len(tb[0]) == 1 or ta[0] == tb[0]:
                    return True
        return False

    # Team sports: allow exact canonical match only (never fuzzy substring matching!)
    return False


def has_disqualifier(text: str) -> bool:
    if not text:
        return True
    if DISQUALIFIER_RE.search(text):
        return True
    if LINE_NUMBER_RE.search(text):
        return True
    return False


def _parse_iso_utc(raw: str | None) -> datetime | None:
    if not raw or not isinstance(raw, str):
        return None
    s = raw.strip()
    if not s:
        return None
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    # Handle space separator like "2026-12-13 20:00:00+00"
    if " " in s and "T" not in s:
        s = s.replace(" ", "T", 1)
    if re.search(r"[+-]\d{2}$", s):
        s = s + ":00"
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _extract_teams_from_title(title: str) -> tuple[str, str] | None:
    """Extract (team_a, team_b) from 'Team A vs. Team B' / 'Prefix: Team A vs Team B (BO3)'."""
    clean = str(title or "").strip()
    if not clean:
        return None
    # Strip leading tournament prefix before ':' (e.g. "Counter-Strike: G2 vs NAVI", "UTR: A vs B")
    if ":" in clean:
        prefix, rest = clean.split(":", 1)
        if re.search(r"\bvs\.?\b|\bv\.\b", rest, re.IGNORECASE):
            clean = rest.strip()
    # Strip trailing dash descriptors like "- PGL Major Playoffs" if it doesn't contain disqualifiers
    clean = re.sub(r"\s*\((?:bo[35]|best\s+of\s+[35])\)\s*", " ", clean, flags=re.IGNORECASE)
    m = re.match(r"^(?P<a>.+?)\s+(?:vs\.?|v\.)\s+(?P<b>.+?)(?:\s+-\s+.+)?$", clean, re.IGNORECASE)
    if not m:
        return None
    a = m.group("a").strip(" -–—:?!")
    b = m.group("b").strip(" -–—:?!")
    if not a or not b or normalize_entity_name(a) == normalize_entity_name(b):
        return None
    return a, b


def _parse_json_list_str(raw: Any) -> list[str]:
    if isinstance(raw, list):
        return [str(x) for x in raw]
    if isinstance(raw, str) and raw.strip():
        import json

        try:
            parsed = json.loads(raw)
            if isinstance(parsed, list):
                return [str(x) for x in parsed]
        except Exception:
            pass
    return []


def _extract_fee_schedule(market: dict[str, Any]) -> tuple[float | None, float | None]:
    """Extract Gamma `feeSchedule` (rate, exponent) when explicitly provided on a market."""
    if market.get("feesEnabled") is False:
        return 0.0, 1.0
    fs = market.get("feeSchedule")
    if isinstance(fs, str) and fs.strip():
        import json

        try:
            fs = json.loads(fs)
        except Exception:
            fs = None
    if isinstance(fs, dict) and fs.get("rate") is not None:
        try:
            rate = float(fs["rate"])
            exp = float(fs.get("exponent", 1.0))
            if rate >= 0.0 and exp >= 0.0:
                return rate, exp
        except (TypeError, ValueError):
            pass
    return None, None


def parse_polymarket_sports_event(
    event: dict[str, Any],
    sport_hint: str = "",
) -> ParsedPolyMatch:
    """Strictly parse a Polymarket Gamma sports event into a clean 2-way or 3-way moneyline match.

    Handles both:
    - 2-way direct moneyline market (NBA, NHL, Tennis, UFC, CS2):
      single market whose question matches the event title with outcomes=[Team A, Team B].
    - 3-way soccer event (EPL, La Liga, UCL, etc.):
      event with exactly 3 binary Yes/No markets: Win Team A, Draw/Tie, Win Team B.
    Everything else (spreads, O/U, props, maps, futures, ambiguous) -> ok=False, SKIP_MATCH_AMBIGUOUS.
    """
    ev_id = str(event.get("id") or "")
    ev_slug = str(event.get("slug") or "")
    title = str(event.get("title") or "").strip()
    markets = event.get("markets") or []

    if not title or not isinstance(markets, list) or not markets:
        return ParsedPolyMatch(ok=False, reason="SKIP_MATCH_AMBIGUOUS", event_id=ev_id, event_slug=ev_slug, title=title)

    if has_disqualifier(title):
        return ParsedPolyMatch(ok=False, reason="SKIP_MATCH_AMBIGUOUS", event_id=ev_id, event_slug=ev_slug, title=title)

    teams = _extract_teams_from_title(title)
    if teams is None:
        return ParsedPolyMatch(ok=False, reason="SKIP_MATCH_AMBIGUOUS", event_id=ev_id, event_slug=ev_slug, title=title)
    team_a, team_b = teams

    # Infer sport if not provided
    sport = sport_hint.strip().lower()
    if not sport:
        tl = f"{title} {ev_slug}".lower()
        if any(k in tl for k in ("nba",)):
            sport = "nba"
        elif any(k in tl for k in ("nhl",)):
            sport = "nhl"
        elif any(k in tl for k in ("ufc", "mma")):
            sport = "ufc"
        elif any(k in tl for k in ("counter-strike", "cs2", "csgo", "esports")):
            sport = "cs2"
        elif any(k in tl for k in ("atp", "wta", "tennis", "utr")):
            sport = "tennis"
        else:
            sport = "soccer"

    # Case 1: Look for exact 2-way moneyline market whose outcomes match (team_a, team_b)
    norm_a = normalize_entity_name(team_a, sport=sport)
    norm_b = normalize_entity_name(team_b, sport=sport)
    for m in markets:
        if not isinstance(m, dict):
            continue
        if m.get("closed") is True or m.get("active") is False:
            continue
        q = str(m.get("question") or "").strip()
        if has_disqualifier(q):
            continue
        outcomes = _parse_json_list_str(m.get("outcomes"))
        token_ids = _parse_json_list_str(m.get("clobTokenIds"))
        cid = str(m.get("conditionId") or m.get("condition_id") or "").strip()
        if len(outcomes) != 2 or len(token_ids) != 2 or not cid:
            continue
        # Skip Yes/No markets in 2-way check (handled in Case 2 for 3-way soccer)
        if {o.strip().lower() for o in outcomes} == {"yes", "no"}:
            continue

        o0_matches_a = entities_match(outcomes[0], team_a, sport=sport) or normalize_entity_name(outcomes[0], sport) == norm_a
        o1_matches_b = entities_match(outcomes[1], team_b, sport=sport) or normalize_entity_name(outcomes[1], sport) == norm_b
        o0_matches_b = entities_match(outcomes[0], team_b, sport=sport) or normalize_entity_name(outcomes[0], sport) == norm_b
        o1_matches_a = entities_match(outcomes[1], team_a, sport=sport) or normalize_entity_name(outcomes[1], sport) == norm_a

        if (o0_matches_a and o1_matches_b) or (o0_matches_b and o1_matches_a):
            start_dt = (
                _parse_iso_utc(m.get("gameStartTime"))
                or _parse_iso_utc(event.get("gameStartTime"))
                or _parse_iso_utc(m.get("endDate"))
                or _parse_iso_utc(event.get("endDate"))
            )
            end_dt = _parse_iso_utc(m.get("endDate")) or start_dt
            fee_rate, fee_exp = _extract_fee_schedule(m)
            if o0_matches_a and o1_matches_b:
                leg_a = PolyMarketLeg(
                    cid, q, ev_slug, outcomes[0], token_ids[0], "home", team_a, end_dt,
                    is_complement=False, fee_schedule_rate=fee_rate, fee_schedule_exponent=fee_exp,
                )
                leg_b = PolyMarketLeg(
                    cid, q, ev_slug, outcomes[1], token_ids[1], "away", team_b, end_dt,
                    is_complement=False, fee_schedule_rate=fee_rate, fee_schedule_exponent=fee_exp,
                )
            else:
                leg_a = PolyMarketLeg(
                    cid, q, ev_slug, outcomes[1], token_ids[1], "home", team_a, end_dt,
                    is_complement=False, fee_schedule_rate=fee_rate, fee_schedule_exponent=fee_exp,
                )
                leg_b = PolyMarketLeg(
                    cid, q, ev_slug, outcomes[0], token_ids[0], "away", team_b, end_dt,
                    is_complement=False, fee_schedule_rate=fee_rate, fee_schedule_exponent=fee_exp,
                )
            return ParsedPolyMatch(
                ok=True,
                reason="ok",
                event_id=ev_id,
                event_slug=ev_slug,
                title=title,
                sport=sport,
                team_a=team_a,
                team_b=team_b,
                start_time_utc=start_dt,
                is_three_way=False,
                legs=(leg_a, leg_b),
            )

    # Case 2: 3-way soccer event (Win A / Draw / Win B binary markets — evaluate BOTH YES and NO legs)
    leg_win_a: PolyMarketLeg | None = None
    leg_win_a_no: PolyMarketLeg | None = None
    leg_win_b: PolyMarketLeg | None = None
    leg_win_b_no: PolyMarketLeg | None = None
    leg_draw: PolyMarketLeg | None = None
    leg_draw_no: PolyMarketLeg | None = None
    start_dt: datetime | None = _parse_iso_utc(event.get("gameStartTime"))

    for m in markets:
        if not isinstance(m, dict) or m.get("closed") is True or m.get("active") is False:
            continue
        q = str(m.get("question") or "").strip()
        if has_disqualifier(q):
            continue
        outcomes = _parse_json_list_str(m.get("outcomes"))
        token_ids = _parse_json_list_str(m.get("clobTokenIds"))
        cid = str(m.get("conditionId") or m.get("condition_id") or "").strip()
        if len(outcomes) != 2 or len(token_ids) != 2 or not cid:
            continue
        outs_lower = [o.strip().lower() for o in outcomes]
        if set(outs_lower) != {"yes", "no"}:
            continue
        yes_idx = outs_lower.index("yes")
        no_idx = outs_lower.index("no")
        yes_tok = token_ids[yes_idx]
        no_tok = token_ids[no_idx]
        if not yes_tok or not no_tok or yes_tok == no_tok:
            continue
        m_start = _parse_iso_utc(m.get("gameStartTime")) or _parse_iso_utc(m.get("endDate"))
        if start_dt is None and m_start is not None:
            start_dt = m_start
        end_dt = _parse_iso_utc(m.get("endDate")) or start_dt
        fee_rate, fee_exp = _extract_fee_schedule(m)

        ql = q.lower()
        if re.search(r"\b(end in a draw|draw|tie)\b", ql):
            if leg_draw is None:
                leg_draw = PolyMarketLeg(
                    cid, q, ev_slug, "Draw", yes_tok, "draw", "DRAW", end_dt,
                    is_complement=False, fee_schedule_rate=fee_rate, fee_schedule_exponent=fee_exp,
                )
                leg_draw_no = PolyMarketLeg(
                    cid, q, ev_slug, "Draw (No)", no_tok, "draw", "DRAW", end_dt,
                    is_complement=True, fee_schedule_rate=fee_rate, fee_schedule_exponent=fee_exp,
                )
            continue

        m_win = re.search(r"will\s+(.+?)\s+win\b", q, re.IGNORECASE)
        if m_win:
            cand = m_win.group(1).strip()
            if entities_match(cand, team_a, sport=sport) and leg_win_a is None:
                leg_win_a = PolyMarketLeg(
                    cid, q, ev_slug, team_a, yes_tok, "home", team_a, end_dt,
                    is_complement=False, fee_schedule_rate=fee_rate, fee_schedule_exponent=fee_exp,
                )
                leg_win_a_no = PolyMarketLeg(
                    cid, q, ev_slug, f"{team_a} (No)", no_tok, "home", team_a, end_dt,
                    is_complement=True, fee_schedule_rate=fee_rate, fee_schedule_exponent=fee_exp,
                )
            elif entities_match(cand, team_b, sport=sport) and leg_win_b is None:
                leg_win_b = PolyMarketLeg(
                    cid, q, ev_slug, team_b, yes_tok, "away", team_b, end_dt,
                    is_complement=False, fee_schedule_rate=fee_rate, fee_schedule_exponent=fee_exp,
                )
                leg_win_b_no = PolyMarketLeg(
                    cid, q, ev_slug, f"{team_b} (No)", no_tok, "away", team_b, end_dt,
                    is_complement=True, fee_schedule_rate=fee_rate, fee_schedule_exponent=fee_exp,
                )

    if (
        leg_win_a is not None
        and leg_win_b is not None
        and leg_draw is not None
        and leg_win_a_no is not None
        and leg_win_b_no is not None
        and leg_draw_no is not None
    ):
        return ParsedPolyMatch(
            ok=True,
            reason="ok",
            event_id=ev_id,
            event_slug=ev_slug,
            title=title,
            sport="soccer",
            team_a=team_a,
            team_b=team_b,
            start_time_utc=start_dt,
            is_three_way=True,
            legs=(leg_win_a, leg_draw, leg_win_b, leg_win_a_no, leg_draw_no, leg_win_b_no),
        )

    return ParsedPolyMatch(
        ok=False,
        reason="SKIP_MATCH_AMBIGUOUS",
        event_id=ev_id,
        event_slug=ev_slug,
        title=title,
        sport=sport,
    )


def check_match_timing(
    start_time_utc: datetime | None,
    now_utc: datetime,
    min_minutes_to_start: int = 15,
    max_hours_to_start: float = 72.0,
) -> tuple[bool, str]:
    """Enforce strictly pre-match window: [min_minutes_to_start, max_hours_to_start]."""
    if start_time_utc is None:
        return False, "SKIP_MATCH_AMBIGUOUS"
    delta_sec = (start_time_utc - now_utc).total_seconds()
    if delta_sec < min_minutes_to_start * 60.0:
        return False, "SKIP_LIVE_MATCH"
    if delta_sec > max_hours_to_start * 3600.0:
        return False, "SKIP_HORIZON"
    return True, "ok"


def match_poly_event_to_sharp(
    poly_match: ParsedPolyMatch,
    sharp_events: Sequence[SharpEvent],
    time_tolerance_hours: float = 6.0,
) -> MatchOutcomeMapping:
    """Strictly match a parsed Polymarket event against sharp bookmaker events.

    Requirements:
    1. BOTH opponents must match unambiguously (in either Home/Away order).
    2. Gender/age/reserve category markers must match identically.
    3. 2-way vs 3-way structure must match identically.
    4. |start_time_sharp - start_time_poly| <= time_tolerance_hours (6h).
    5. Exactly ONE sharp event must match (multiple matches -> SKIP_MATCH_AMBIGUOUS).
    """
    if not poly_match.ok or poly_match.start_time_utc is None:
        return MatchOutcomeMapping(ok=False, reason=poly_match.reason or "SKIP_MATCH_AMBIGUOUS")

    candidates: list[tuple[SharpEvent, bool, float]] = []  # (event, swapped_ab, diff_hours)

    for se in sharp_events:
        if se.is_three_way != poly_match.is_three_way:
            continue
        if poly_match.sport and se.sport and poly_match.sport != se.sport:
            # Allow soccer vs soccer, nba vs nba, etc.; never cross-sport match (e.g. NBA Spurs vs EPL Spurs)
            continue

        diff_hours = abs((se.start_time_utc - poly_match.start_time_utc).total_seconds()) / 3600.0
        if diff_hours > time_tolerance_hours + 1e-9:
            continue

        direct = (
            entities_match(poly_match.team_a, se.home_team, sport=se.sport)
            and entities_match(poly_match.team_b, se.away_team, sport=se.sport)
        )
        swapped = (
            entities_match(poly_match.team_a, se.away_team, sport=se.sport)
            and entities_match(poly_match.team_b, se.home_team, sport=se.sport)
        )
        if direct and swapped:
            return MatchOutcomeMapping(ok=False, reason="SKIP_MATCH_AMBIGUOUS")
        if direct:
            candidates.append((se, False, diff_hours))
        elif swapped:
            candidates.append((se, True, diff_hours))

    if len(candidates) == 0:
        return MatchOutcomeMapping(ok=False, reason="SKIP_NO_SHARP_LINE")
    if len(candidates) > 1:
        return MatchOutcomeMapping(ok=False, reason="SKIP_MATCH_AMBIGUOUS")

    se, swapped, diff_hours = candidates[0]
    leg_map: dict[str, int] = {}

    if not se.is_three_way:
        # devig order: (home=0, away=1)
        for leg in poly_match.legs:
            if leg.role == "home":
                leg_map[leg.token_id] = 1 if swapped else 0
            elif leg.role == "away":
                leg_map[leg.token_id] = 0 if swapped else 1
    else:
        # devig order: (home=0, draw=1, away=2)
        for leg in poly_match.legs:
            if leg.role == "home":
                leg_map[leg.token_id] = 2 if swapped else 0
            elif leg.role == "draw":
                leg_map[leg.token_id] = 1
            elif leg.role == "away":
                leg_map[leg.token_id] = 0 if swapped else 2

    if len(leg_map) != len(poly_match.legs):
        return MatchOutcomeMapping(ok=False, reason="SKIP_MATCH_AMBIGUOUS")

    return MatchOutcomeMapping(
        ok=True,
        reason="ok",
        sharp_event=se,
        leg_to_sharp_index=leg_map,
        time_diff_hours=round(diff_hours, 2),
    )
