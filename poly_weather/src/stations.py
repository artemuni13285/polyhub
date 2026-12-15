from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable
from zoneinfo import ZoneInfo

_METAR_URL_ICAO_RE = re.compile(r"aviationweather\.gov/api/data/metar\?[^#\s]*\bids=([A-Z0-9]{4})\b")
_WUNDERGROUND_ICAO_RE = re.compile(
    r"wunderground\.com/history/daily/[^/\s]+/[^/\s]+/([A-Z0-9]{4})\b", re.IGNORECASE
)
_DESC_PAREN_ICAO_RE = re.compile(r"\(([A-Z]{4})\)")

# Synoptic meteorological regions to prevent correlated same-day cluster bets
SYNOPTIC_REGION_BY_CITY: dict[str, str] = {
    # Texas
    "dallas": "Texas",
    "austin": "Texas",
    "houston": "Texas",
    # US-West
    "los angeles": "US-West",
    "seattle": "US-West",
    "san francisco": "US-West",
    # US-East/Midwest (incl. Great Lakes / Toronto)
    "nyc": "US-East/Midwest",
    "new york": "US-East/Midwest",
    "new york city": "US-East/Midwest",
    "chicago": "US-East/Midwest",
    "atlanta": "US-East/Midwest",
    "miami": "US-East/Midwest",
    "denver": "US-East/Midwest",
    "toronto": "US-East/Midwest",
    # EU-West
    "paris": "EU-West",
    "madrid": "EU-West",
    "london": "EU-West",
    "amsterdam": "EU-West",
    "milan": "EU-West",
    "munich": "EU-West",
    "warsaw": "EU-West",
    # EU-North
    "helsinki": "EU-North",
    "moscow": "EU-North",
    # China
    "beijing": "China",
    "wuhan": "China",
    "shanghai": "China",
    "chongqing": "China",
    "chengdu": "China",
    "qingdao": "China",
    "shenzhen": "China",
    "guangzhou": "China",
    "jinan": "China",
    "zhengzhou": "China",
    # East-Asia
    "tokyo": "East-Asia",
    "seoul": "East-Asia",
    "seoul (incheon)": "East-Asia",
    "busan": "East-Asia",
    "taipei": "East-Asia",
    # SE-Asia
    "singapore": "SE-Asia",
    "kuala lumpur": "SE-Asia",
    "manila": "SE-Asia",
    # South-Asia
    "lucknow": "South-Asia",
    "karachi": "South-Asia",
    # MENA
    "tel aviv": "MENA",
    "jeddah": "MENA",
    "istanbul": "MENA",
    "ankara": "MENA",
    # LatAm
    "mexico city": "LatAm",
    "panama city": "LatAm",
    "buenos aires": "LatAm",
    "sao paulo": "LatAm",
    "são paulo": "LatAm",
    # Oceania
    "wellington": "Oceania",
    # Africa
    "cape town": "Africa",
}

SYNOPTIC_REGION_BY_ICAO: dict[str, str] = {
    "KDAL": "Texas",
    "KAUS": "Texas",
    "KHOU": "Texas",
    "KLAX": "US-West",
    "KSEA": "US-West",
    "KSFO": "US-West",
    "KLGA": "US-East/Midwest",
    "KORD": "US-East/Midwest",
    "KATL": "US-East/Midwest",
    "KMIA": "US-East/Midwest",
    "KDEN": "US-East/Midwest",
    "CYYZ": "US-East/Midwest",
    "LFPB": "EU-West",
    "LEMD": "EU-West",
    "EGLC": "EU-West",
    "EGLL": "EU-West",
    "EHAM": "EU-West",
    "LIMC": "EU-West",
    "EDDM": "EU-West",
    "EPWA": "EU-West",
    "EFHK": "EU-North",
    "UUWW": "EU-North",
    "ZBAA": "China",
    "ZHHH": "China",
    "ZSPD": "China",
    "ZUCK": "China",
    "ZUUU": "China",
    "ZSQD": "China",
    "ZGSZ": "China",
    "ZGGG": "China",
    "ZSJN": "China",
    "ZHCC": "China",
    "RJTT": "East-Asia",
    "RKSI": "East-Asia",
    "RKPK": "East-Asia",
    "RCSS": "East-Asia",
    "WSSS": "SE-Asia",
    "WMKK": "SE-Asia",
    "RPLL": "SE-Asia",
    "VILK": "South-Asia",
    "OPKC": "South-Asia",
    "LLBG": "MENA",
    "OEJN": "MENA",
    "LTFM": "MENA",
    "LTAC": "MENA",
    "MMMX": "LatAm",
    "MPMG": "LatAm",
    "SAEZ": "LatAm",
    "SBGR": "LatAm",
    "NZWN": "Oceania",
    "FACT": "Africa",
}


def get_synoptic_region(city: str | None, icao: str | None = None) -> str:
    """Resolve synoptic meteorological cluster for a city/ICAO (fallback: normalized city name)."""
    if icao:
        reg = SYNOPTIC_REGION_BY_ICAO.get(icao.strip().upper())
        if reg:
            return reg
    if city:
        key = re.sub(r"\s+", " ", city.strip().lower())
        reg = SYNOPTIC_REGION_BY_CITY.get(key)
        if reg:
            return reg
        return city.strip()
    return "Other"


def extract_icao_from_metadata(resolution_source: str | None, description: str | None) -> str | None:
    """Extract the exact 4-char airport ICAO code from Polymarket resolution metadata."""
    res = (resolution_source or "").strip()
    desc = (description or "").strip()

    for text in (res, desc):
        if not text:
            continue
        m = _METAR_URL_ICAO_RE.search(text)
        if m:
            return m.group(1).upper()
        m = _WUNDERGROUND_ICAO_RE.search(text)
        if m:
            return m.group(1).upper()

    if desc:
        first_para = desc.split("\n", 1)[0]
        m = _DESC_PAREN_ICAO_RE.search(first_para)
        if m:
            return m.group(1).upper()

    return None


@dataclass(frozen=True, slots=True)
class Station:
    city: str
    aliases: tuple[str, ...]
    icao: str
    station_name: str
    lat: float
    lon: float
    timezone: str
    unit: str  # "F" or "C"
    iem_station: str | None = None
    iem_network: str | None = None
    highres_models: tuple[str, ...] = ()
    use_nws: bool = False

    @property
    def tz(self) -> ZoneInfo:
        return ZoneInfo(self.timezone)

    @property
    def synoptic_region(self) -> str:
        return get_synoptic_region(self.city, self.icao)


class StationRegistry:
    """Verified lookup table of airport weather stations mapped to Polymarket temperature markets."""

    def __init__(self, stations: Iterable[Station]) -> None:
        self._stations: list[Station] = list(stations)
        self._by_icao: dict[str, Station] = {}
        self._by_alias: dict[str, Station] = {}

        for st in self._stations:
            ZoneInfo(st.timezone)
            if st.unit not in ("F", "C"):
                raise ValueError(f"Invalid unit {st.unit!r} for station {st.icao}")
            icao_up = st.icao.strip().upper()
            self._by_icao[icao_up] = st
            for name in (st.city, *st.aliases):
                key = self._norm(name)
                if key:
                    self._by_alias[key] = st

    @staticmethod
    def _norm(name: str) -> str:
        return re.sub(r"\s+", " ", (name or "").strip().lower())

    @classmethod
    def from_file(cls, path: str | Path) -> StationRegistry:
        p = Path(path)
        with p.open("r", encoding="utf-8") as fh:
            payload = json.load(fh)
        raw_list = payload.get("stations", payload) if isinstance(payload, dict) else payload
        stations: list[Station] = []
        for item in raw_list:
            stations.append(
                Station(
                    city=str(item["city"]),
                    aliases=tuple(str(a) for a in item.get("aliases", [item["city"]])),
                    icao=str(item["icao"]).strip().upper(),
                    station_name=str(item.get("station_name", "")),
                    lat=float(item["lat"]),
                    lon=float(item["lon"]),
                    timezone=str(item["timezone"]),
                    unit=str(item["unit"]).strip().upper(),
                    iem_station=(str(item["iem_station"]).strip() if item.get("iem_station") else None),
                    iem_network=(str(item["iem_network"]).strip() if item.get("iem_network") else None),
                    highres_models=tuple(str(m) for m in (item.get("highres_models") or [])),
                    use_nws=bool(item.get("use_nws", False)),
                )
            )
        return cls(stations)

    def all_stations(self) -> list[Station]:
        return list(self._stations)

    def get_by_icao(self, icao: str | None) -> Station | None:
        if not icao:
            return None
        return self._by_icao.get(icao.strip().upper())

    def get_by_city(self, city: str | None) -> Station | None:
        if not city:
            return None
        return self._by_alias.get(self._norm(city))

    def match_event(
        self,
        city_name: str,
        resolution_source: str | None,
        description: str | None,
    ) -> tuple[Station | None, str]:
        """Strictly match a Polymarket temperature event to a verified airport station."""
        icao = extract_icao_from_metadata(resolution_source, description)
        if icao:
            station = self.get_by_icao(icao)
            if station is not None:
                return station, "matched_icao"
            return None, f"unknown_icao:{icao}"
        return None, f"no_airport_icao_for:{city_name}"
