from __future__ import annotations

import asyncio
import base64
import json
import logging
import math
import re
import sqlite3
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from .auth import DEFAULT_USERS_DB_PATH
from .control_bridge_client import DashboardControlBridgeClient
from .registry import BotRegistry, normalize_env
from .ssh_client import _run_local_sync, _run_ssh_sync

logger = logging.getLogger("poly_dashboard.bot_settings")

SAFE_CONTAINER_RE = re.compile(r"^(sim|live)_poly_[a-z0-9_]{2,32}$")
SAFE_CONFIG_PATH_RE = re.compile(r"^/root/(sim|live)_bots/[a-z0-9_]+/config\.json$")
SAFE_DB_PATH_RE = re.compile(r"^/root/(sim|live)_bots/(?:[a-z0-9_]+/)?data/[a-z0-9_]+\.db$")
SAFE_WHALE_ADDR_RE = re.compile(r"^0x[a-f0-9]{40}$")
SETTINGS_CACHE_TTL_SEC = 45.0


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


@dataclass(frozen=True, slots=True)
class SettingFieldSpec:
    key: str
    config_path: tuple[str, ...]
    value_type: str  # "float" | "int"
    min_val: float
    max_val: float
    step: float
    unit: str  # "USD" | "%" | "days" | "count"
    scale: float = 1.0  # multiply JSON value by `scale` for UI (e.g. 100.0 for 0.08 -> 8.0%)
    risk_direction: str = "neutral"  # "higher_is_riskier" | "lower_is_riskier" | "neutral"

    def to_meta(self, current_value: float | int | None) -> dict[str, Any]:
        return {
            "key": self.key,
            "value_type": self.value_type,
            "min": self.min_val,
            "max": self.max_val,
            "step": self.step,
            "unit": self.unit,
            "risk_direction": self.risk_direction,
            "value": current_value,
        }


BOT_SETTINGS_SPECS: dict[str, tuple[SettingFieldSpec, ...]] = {
    "poly_weather": (
        SettingFieldSpec(
            key="max_position_usd",
            config_path=("max_position_usd",),
            value_type="float",
            min_val=5.0,
            max_val=250.0,
            step=5.0,
            unit="USD",
            risk_direction="higher_is_riskier",
        ),
        SettingFieldSpec(
            key="max_total_exposure_usd",
            config_path=("max_total_exposure_usd",),
            value_type="float",
            min_val=20.0,
            max_val=5000.0,
            step=20.0,
            unit="USD",
            risk_direction="higher_is_riskier",
        ),
        SettingFieldSpec(
            key="max_city_total_exposure_usd",
            config_path=("max_city_total_exposure_usd",),
            value_type="float",
            min_val=0.0,
            max_val=500.0,
            step=5.0,
            unit="USD",
            risk_direction="higher_is_riskier",
        ),
        SettingFieldSpec(
            key="min_cash_reserve_usd",
            config_path=("min_cash_reserve_usd",),
            value_type="float",
            min_val=0.0,
            max_val=5000.0,
            step=50.0,
            unit="USD",
            risk_direction="lower_is_riskier",
        ),
        SettingFieldSpec(
            key="max_new_trades_per_cycle",
            config_path=("max_new_trades_per_cycle",),
            value_type="int",
            min_val=1,
            max_val=20,
            step=1,
            unit="count",
            risk_direction="higher_is_riskier",
        ),
        SettingFieldSpec(
            key="min_net_edge_pct",
            config_path=("min_net_edge",),
            value_type="float",
            min_val=2.0,
            max_val=30.0,
            step=0.5,
            unit="%",
            scale=100.0,
            risk_direction="lower_is_riskier",
        ),
        SettingFieldSpec(
            key="max_spread_pct",
            config_path=("max_spread",),
            value_type="float",
            min_val=1.0,
            max_val=15.0,
            step=0.5,
            unit="%",
            scale=100.0,
            risk_direction="higher_is_riskier",
        ),
        SettingFieldSpec(
            key="kill_switch_daily_loss_pct",
            config_path=("kill_switch", "max_daily_loss_pct"),
            value_type="float",
            min_val=5.0,
            max_val=35.0,
            step=1.0,
            unit="%",
            scale=100.0,
            risk_direction="higher_is_riskier",
        ),
        SettingFieldSpec(
            key="kill_switch_max_drawdown_pct",
            config_path=("kill_switch", "max_drawdown_pct"),
            value_type="float",
            min_val=10.0,
            max_val=40.0,
            step=1.0,
            unit="%",
            scale=100.0,
            risk_direction="higher_is_riskier",
        ),
    ),
    "poly_copy": (
        SettingFieldSpec(
            key="max_position_usd",
            config_path=("trade_size_usd",),
            value_type="float",
            min_val=5.0,
            max_val=250.0,
            step=5.0,
            unit="USD",
            risk_direction="higher_is_riskier",
        ),
        SettingFieldSpec(
            key="max_total_exposure_usd",
            config_path=("max_total_open_usd",),
            value_type="float",
            min_val=20.0,
            max_val=5000.0,
            step=20.0,
            unit="USD",
            risk_direction="higher_is_riskier",
        ),
        SettingFieldSpec(
            key="min_cash_reserve_usd",
            config_path=("min_cash_reserve_usd",),
            value_type="float",
            min_val=0.0,
            max_val=5000.0,
            step=20.0,
            unit="USD",
            risk_direction="lower_is_riskier",
        ),
        SettingFieldSpec(
            key="max_market_exposure_usd",
            config_path=("max_market_exposure_usd",),
            value_type="float",
            min_val=5.0,
            max_val=1000.0,
            step=5.0,
            unit="USD",
            risk_direction="higher_is_riskier",
        ),
        SettingFieldSpec(
            key="max_buys_per_market",
            config_path=("max_buys_per_market",),
            value_type="int",
            min_val=1,
            max_val=10,
            step=1,
            unit="count",
            risk_direction="higher_is_riskier",
        ),
        SettingFieldSpec(
            key="max_usd_per_market",
            config_path=("max_usd_per_market",),
            value_type="float",
            min_val=5.0,
            max_val=1000.0,
            step=5.0,
            unit="USD",
            risk_direction="higher_is_riskier",
        ),
        SettingFieldSpec(
            key="market_dedup_cooldown_sec",
            config_path=("market_dedup_cooldown_sec",),
            value_type="int",
            min_val=0,
            max_val=600,
            step=15,
            unit="sec",
            risk_direction="lower_is_riskier",
        ),
        SettingFieldSpec(
            key="max_days_to_resolution",
            config_path=("max_days_to_resolution",),
            value_type="int",
            min_val=1,
            max_val=60,
            step=1,
            unit="days",
            risk_direction="higher_is_riskier",
        ),
        SettingFieldSpec(
            key="max_slippage_pct",
            config_path=("max_slippage_pct",),
            value_type="float",
            min_val=0.5,
            max_val=15.0,
            step=0.5,
            unit="%",
            risk_direction="higher_is_riskier",
        ),
        SettingFieldSpec(
            key="min_whale_trade_usd",
            config_path=("min_whale_trade_usd",),
            value_type="float",
            min_val=25.0,
            max_val=5000.0,
            step=25.0,
            unit="USD",
            risk_direction="lower_is_riskier",
        ),
        SettingFieldSpec(
            key="max_open_positions_per_whale",
            config_path=("max_open_positions_per_whale",),
            value_type="int",
            min_val=1,
            max_val=20,
            step=1,
            unit="count",
            risk_direction="higher_is_riskier",
        ),
        SettingFieldSpec(
            key="kill_switch_daily_loss_pct",
            config_path=("daily_loss_limit_pct",),
            value_type="float",
            min_val=5.0,
            max_val=35.0,
            step=1.0,
            unit="%",
            scale=1.0,
            risk_direction="higher_is_riskier",
        ),
        SettingFieldSpec(
            key="kill_switch_max_drawdown_pct",
            config_path=("max_drawdown_pct",),
            value_type="float",
            min_val=10.0,
            max_val=40.0,
            step=1.0,
            unit="%",
            scale=1.0,
            risk_direction="higher_is_riskier",
        ),
    ),
    "poly_crypto": (
        SettingFieldSpec(
            key="max_trade_usd",
            config_path=("max_trade_usd",),
            value_type="float",
            min_val=10.0,
            max_val=200.0,
            step=5.0,
            unit="USD",
            risk_direction="higher_is_riskier",
        ),
        SettingFieldSpec(
            key="min_edge_pct",
            config_path=("min_edge",),
            value_type="float",
            min_val=3.0,
            max_val=25.0,
            step=0.5,
            unit="%",
            scale=100.0,
            risk_direction="lower_is_riskier",
        ),
        SettingFieldSpec(
            key="max_days_to_expiry",
            config_path=("max_days_to_expiry",),
            value_type="int",
            min_val=1,
            max_val=30,
            step=1,
            unit="days",
            risk_direction="higher_is_riskier",
        ),
        SettingFieldSpec(
            key="max_total_exposure_pct",
            config_path=("max_total_exposure_pct",),
            value_type="float",
            min_val=10.0,
            max_val=85.0,
            step=5.0,
            unit="%",
            scale=100.0,
            risk_direction="higher_is_riskier",
        ),
        SettingFieldSpec(
            key="max_exposure_btc_usd",
            config_path=("max_exposure_per_asset_usd", "BTC"),
            value_type="float",
            min_val=50.0,
            max_val=1000.0,
            step=20.0,
            unit="USD",
            risk_direction="higher_is_riskier",
        ),
        SettingFieldSpec(
            key="max_exposure_eth_usd",
            config_path=("max_exposure_per_asset_usd", "ETH"),
            value_type="float",
            min_val=50.0,
            max_val=1000.0,
            step=20.0,
            unit="USD",
            risk_direction="higher_is_riskier",
        ),
        SettingFieldSpec(
            key="max_exposure_sol_usd",
            config_path=("max_exposure_per_asset_usd", "SOL"),
            value_type="float",
            min_val=50.0,
            max_val=800.0,
            step=20.0,
            unit="USD",
            risk_direction="higher_is_riskier",
        ),
        SettingFieldSpec(
            key="kill_switch_daily_loss_pct",
            config_path=("kill_switch", "max_daily_loss_pct"),
            value_type="float",
            min_val=5.0,
            max_val=35.0,
            step=1.0,
            unit="%",
            scale=100.0,
            risk_direction="higher_is_riskier",
        ),
        SettingFieldSpec(
            key="kill_switch_max_drawdown_pct",
            config_path=("kill_switch", "max_drawdown_pct"),
            value_type="float",
            min_val=10.0,
            max_val=40.0,
            step=1.0,
            unit="%",
            scale=100.0,
            risk_direction="higher_is_riskier",
        ),
    ),
    "poly_sport": (
        SettingFieldSpec(
            key="max_trade_usd",
            config_path=("max_trade_usd",),
            value_type="float",
            min_val=10.0,
            max_val=200.0,
            step=5.0,
            unit="USD",
            risk_direction="higher_is_riskier",
        ),
        SettingFieldSpec(
            key="min_edge_pct",
            config_path=("min_edge",),
            value_type="float",
            min_val=2.0,
            max_val=20.0,
            step=0.5,
            unit="%",
            scale=100.0,
            risk_direction="lower_is_riskier",
        ),
        SettingFieldSpec(
            key="max_spread_pct",
            config_path=("max_spread",),
            value_type="float",
            min_val=1.0,
            max_val=10.0,
            step=0.5,
            unit="%",
            scale=100.0,
            risk_direction="higher_is_riskier",
        ),
        SettingFieldSpec(
            key="max_hours_to_start",
            config_path=("max_hours_to_start",),
            value_type="int",
            min_val=6,
            max_val=168,
            step=6,
            unit="hours",
            risk_direction="higher_is_riskier",
        ),
        SettingFieldSpec(
            key="max_total_exposure_pct",
            config_path=("max_total_exposure_pct",),
            value_type="float",
            min_val=10.0,
            max_val=85.0,
            step=5.0,
            unit="%",
            scale=100.0,
            risk_direction="higher_is_riskier",
        ),
        SettingFieldSpec(
            key="kill_switch_daily_loss_pct",
            config_path=("kill_switch", "max_daily_loss_pct"),
            value_type="float",
            min_val=5.0,
            max_val=35.0,
            step=1.0,
            unit="%",
            scale=100.0,
            risk_direction="higher_is_riskier",
        ),
        SettingFieldSpec(
            key="kill_switch_max_drawdown_pct",
            config_path=("kill_switch", "max_drawdown_pct"),
            value_type="float",
            min_val=10.0,
            max_val=40.0,
            step=1.0,
            unit="%",
            scale=100.0,
            risk_direction="higher_is_riskier",
        ),
    ),
    "poly_news": (
        SettingFieldSpec(
            key="max_position_usd",
            config_path=("execution", "max_position_usd"),
            value_type="float",
            min_val=5.0,
            max_val=250.0,
            step=5.0,
            unit="USD",
            risk_direction="higher_is_riskier",
        ),
        SettingFieldSpec(
            key="max_total_exposure_usd",
            config_path=("execution", "max_total_exposure_usd"),
            value_type="float",
            min_val=100.0,
            max_val=5000.0,
            step=50.0,
            unit="USD",
            risk_direction="higher_is_riskier",
        ),
        SettingFieldSpec(
            key="min_cash_reserve_usd",
            config_path=("execution", "min_cash_reserve_usd"),
            value_type="float",
            min_val=0.0,
            max_val=5000.0,
            step=50.0,
            unit="USD",
            risk_direction="lower_is_riskier",
        ),
        SettingFieldSpec(
            key="max_days_to_resolution",
            config_path=("max_days_to_resolution",),
            value_type="int",
            min_val=1,
            max_val=60,
            step=1,
            unit="days",
            risk_direction="higher_is_riskier",
        ),
        SettingFieldSpec(
            key="catalyst_min_net_edge_pct",
            config_path=("execution", "catalyst_min_net_edge"),
            value_type="float",
            min_val=3.0,
            max_val=35.0,
            step=0.5,
            unit="%",
            scale=100.0,
            risk_direction="lower_is_riskier",
        ),
        SettingFieldSpec(
            key="confirmed_min_net_edge_pct",
            config_path=("execution", "confirmed_min_net_edge"),
            value_type="float",
            min_val=1.0,
            max_val=25.0,
            step=0.5,
            unit="%",
            scale=100.0,
            risk_direction="lower_is_riskier",
        ),
        SettingFieldSpec(
            key="max_llm_calls_per_day",
            config_path=("vertex", "max_llm_calls_per_day"),
            value_type="int",
            min_val=20,
            max_val=1000,
            step=10,
            unit="count",
            risk_direction="higher_is_riskier",
        ),
    ),
    "poly_maker": (
        SettingFieldSpec(
            key="spread_offset_pct",
            config_path=("quoting", "spread_offset_ratio"),
            value_type="float",
            min_val=20.0,
            max_val=80.0,
            step=5.0,
            unit="%",
            scale=100.0,
            risk_direction="lower_is_riskier",
        ),
        SettingFieldSpec(
            key="slot_capital_usd",
            config_path=("slot_capital_usd",),
            value_type="float",
            min_val=200.0,
            max_val=5000.0,
            step=100.0,
            unit="USD",
            risk_direction="higher_is_riskier",
        ),
        SettingFieldSpec(
            key="circuit_breaker_jump_cents",
            config_path=("risk", "circuit_breaker_jump_usd"),
            value_type="float",
            min_val=1.0,
            max_val=5.0,
            step=0.5,
            unit="c",
            scale=100.0,
            risk_direction="higher_is_riskier",
        ),
        SettingFieldSpec(
            key="circuit_breaker_cooldown_minutes",
            config_path=("risk", "circuit_breaker_cooldown_minutes"),
            value_type="int",
            min_val=5,
            max_val=120,
            step=5,
            unit="min",
            risk_direction="lower_is_riskier",
        ),
        SettingFieldSpec(
            key="inventory_skew_cap_pct",
            config_path=("risk", "inventory_skew_cap_pct"),
            value_type="float",
            min_val=20.0,
            max_val=80.0,
            step=5.0,
            unit="%",
            scale=100.0,
            risk_direction="higher_is_riskier",
        ),
    ),
}


def _get_nested(cfg: dict[str, Any], path: tuple[str, ...]) -> Any:
    cur: Any = cfg
    for part in path:
        if not isinstance(cur, dict) or part not in cur:
            return None
        cur = cur[part]
    return cur


def _set_nested(cfg: dict[str, Any], path: tuple[str, ...], value: Any) -> None:
    cur: dict[str, Any] = cfg
    for part in path[:-1]:
        nxt = cur.get(part)
        if not isinstance(nxt, dict):
            nxt = {}
            cur[part] = nxt
        cur = nxt
    cur[path[-1]] = value


def extract_ui_settings(module_type: str, raw_cfg: dict[str, Any]) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    specs = BOT_SETTINGS_SPECS.get(module_type, ())
    fields: list[dict[str, Any]] = []
    values: dict[str, Any] = {}

    for spec in specs:
        raw_val = _get_nested(raw_cfg, spec.config_path)
        if raw_val is None and module_type == "poly_copy":
            if spec.key == "max_buys_per_market":
                raw_val = 2
            elif spec.key == "max_usd_per_market":
                base_stake = raw_cfg.get("trade_size_usd")
                raw_val = round(2.0 * float(base_stake), 2) if base_stake is not None else 80.0
            elif spec.key == "market_dedup_cooldown_sec":
                raw_val = 90
        ui_val: float | int | None = None
        if raw_val is not None:
            try:
                num = float(raw_val) * spec.scale
                if spec.value_type == "int":
                    ui_val = int(round(num))
                else:
                    ui_val = round(num, 2)
            except (TypeError, ValueError):
                ui_val = None
        values[spec.key] = ui_val
        fields.append(spec.to_meta(ui_val))

    return fields, values


def validate_settings_patch(
    module_type: str,
    incoming: dict[str, Any],
    current_values: dict[str, Any],
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    """Validate incoming UI settings against strict field specs and cross-field safety rules.

    Returns (validated_ui_values, json_patch_by_path_str, diff_changed_ui_values).
    """
    specs = BOT_SETTINGS_SPECS.get(module_type)
    if not specs:
        raise ValueError(f"unsupported_bot_module:{module_type}")
    if not isinstance(incoming, dict) or not incoming:
        raise ValueError("empty_settings_payload")

    spec_by_key = {s.key: s for s in specs}
    validated_ui: dict[str, Any] = dict(current_values)
    json_updates: list[tuple[tuple[str, ...], Any]] = []
    changed: dict[str, dict[str, Any]] = {}

    for key, raw in incoming.items():
        if key not in spec_by_key:
            raise ValueError(f"unknown_setting:{key}")
        spec = spec_by_key[key]
        if isinstance(raw, bool) or raw is None:
            raise ValueError(f"invalid_number:{key}")
        try:
            num = float(raw)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"invalid_number:{key}") from exc
        if not math.isfinite(num):
            raise ValueError(f"invalid_number:{key}")

        if spec.value_type == "int":
            if abs(num - round(num)) > 1e-6:
                raise ValueError(f"integer_required:{key}")
            clean_ui: int | float = int(round(num))
        else:
            clean_ui = round(num, 2)

        if clean_ui < spec.min_val - 1e-9 or clean_ui > spec.max_val + 1e-9:
            raise ValueError(f"out_of_range:{key} ({spec.min_val}..{spec.max_val})")

        validated_ui[key] = clean_ui

        prev = current_values.get(key)
        if prev is None or abs(float(prev) - float(clean_ui)) > 1e-6:
            changed[key] = {"old": prev, "new": clean_ui}

        stored_val: int | float
        if spec.value_type == "int" and spec.scale == 1.0:
            stored_val = int(clean_ui)
        else:
            stored_val = round(float(clean_ui) / spec.scale, 6)
        json_updates.append((spec.config_path, stored_val))

    # Cross-field guardrails
    max_pos = validated_ui.get("max_position_usd")
    max_exp = validated_ui.get("max_total_exposure_usd")
    if max_pos is not None and max_exp is not None and float(max_pos) > float(max_exp):
        raise ValueError("max_position_exceeds_total_exposure")

    max_mkt = validated_ui.get("max_market_exposure_usd")
    if max_pos is not None and max_mkt is not None and float(max_pos) > float(max_mkt):
        raise ValueError("max_position_exceeds_market_exposure")
    if max_mkt is not None and max_exp is not None and float(max_mkt) > float(max_exp):
        raise ValueError("max_market_exceeds_total_exposure")

    max_usd_mkt = validated_ui.get("max_usd_per_market")
    if max_pos is not None and max_usd_mkt is not None and float(max_pos) > float(max_usd_mkt):
        raise ValueError("max_position_exceeds_max_usd_per_market")
    if max_usd_mkt is not None and max_exp is not None and float(max_usd_mkt) > float(max_exp):
        raise ValueError("max_usd_per_market_exceeds_total_exposure")

    conf_edge = validated_ui.get("confirmed_min_net_edge_pct")
    cat_edge = validated_ui.get("catalyst_min_net_edge_pct")
    if conf_edge is not None and cat_edge is not None and float(conf_edge) > float(cat_edge):
        raise ValueError("confirmed_edge_exceeds_catalyst_edge")

    max_trade = validated_ui.get("max_trade_usd")
    if max_trade is not None:
        for asset_key in ("max_exposure_btc_usd", "max_exposure_eth_usd", "max_exposure_sol_usd"):
            cap_val = validated_ui.get(asset_key)
            if cap_val is not None and float(max_trade) > float(cap_val):
                raise ValueError(f"max_trade_exceeds_{asset_key}")

    ks_daily = validated_ui.get("kill_switch_daily_loss_pct")
    ks_dd = validated_ui.get("kill_switch_max_drawdown_pct")
    if ks_daily is not None and ks_dd is not None and float(ks_daily) > float(ks_dd):
        raise ValueError("daily_loss_exceeds_max_drawdown")

    patch_map = {".".join(path): val for path, val in json_updates}
    return validated_ui, patch_map, changed


_REMOTE_READ_SCRIPT = r"""
import json, sys
from pathlib import Path
req = json.loads(sys.stdin.read())
p = Path(req["config_path"])
if not p.exists():
    print(json.dumps({"ok": False, "error": f"config_not_found:{p}"}))
    sys.exit(0)
data = json.loads(p.read_text(encoding="utf-8"))
print(json.dumps({"ok": True, "config": data}, ensure_ascii=False))
"""

_REMOTE_WRITE_SCRIPT = r"""
import json, shutil, subprocess, sys
from datetime import datetime, timezone
from pathlib import Path

req = json.loads(sys.stdin.read())
cfg_path = Path(req["config_path"])
updates = req["updates"]  # dict of dotted_path -> value
restart_container = bool(req.get("restart_container", False))
container_name = str(req.get("container_name") or "").strip()

if not cfg_path.exists():
    print(json.dumps({"ok": False, "error": f"config_not_found:{cfg_path}"}))
    sys.exit(0)

raw_text = cfg_path.read_text(encoding="utf-8")
data = json.loads(raw_text)

# 1. Create timestamped backup alongside config.json
ts = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
bak_path = cfg_path.with_name(f"{cfg_path.name}.bak.{ts}")
shutil.copy2(cfg_path, bak_path)

# 2. Apply validated dotted-path updates while preserving all other fields
for dotted, val in updates.items():
    parts = dotted.split(".")
    cur = data
    for part in parts[:-1]:
        if not isinstance(cur.get(part), dict):
            cur[part] = {}
        cur = cur[part]
    cur[parts[-1]] = val

# 3. Validate JSON round-trip via temp file, then write in-place to preserve Docker bind-mount inode
serialized = json.dumps(data, indent=2, ensure_ascii=False) + "\n"
tmp_path = cfg_path.with_name(f"{cfg_path.name}.tmp.{ts}")
tmp_path.write_text(serialized, encoding="utf-8")
json.loads(tmp_path.read_text(encoding="utf-8"))
with cfg_path.open("w", encoding="utf-8") as fh:
    fh.write(serialized)
    fh.flush()
tmp_path.unlink(missing_ok=True)

restarted = False
restart_msg = ""
if restart_container and container_name:
    proc = subprocess.run(
        ["docker", "restart", container_name],
        capture_output=True,
        text=True,
        timeout=30,
    )
    if proc.returncode == 0:
        restarted = True
        restart_msg = f"Container {container_name} restarted"
    else:
        restart_msg = f"Restart failed: {(proc.stderr or proc.stdout).strip()[:180]}"

print(
    json.dumps(
        {
            "ok": True,
            "config": data,
            "backup_path": str(bak_path),
            "restarted": restarted,
            "restart_message": restart_msg,
        },
        ensure_ascii=False,
    )
)
"""


_REMOTE_READ_CMD = (
    "python3 -c 'import base64; exec(base64.b64decode(\""
    + base64.b64encode(_REMOTE_READ_SCRIPT.encode("utf-8")).decode("ascii")
    + "\"))'"
)

_REMOTE_WRITE_CMD = (
    "python3 -c 'import base64; exec(base64.b64decode(\""
    + base64.b64encode(_REMOTE_WRITE_SCRIPT.encode("utf-8")).decode("ascii")
    + "\"))'"
)

_REMOTE_TOGGLE_WHALE_SCRIPT = r"""
import json, shutil, sqlite3, sys, time
from datetime import datetime, timezone
from pathlib import Path

req = json.loads(sys.stdin.read())
cfg_path = Path(req["config_path"])
db_path = Path(req["db_path"])
addr = str(req["address"]).strip().lower()
new_active = bool(req["is_active"])

if not cfg_path.exists():
    print(json.dumps({"ok": False, "error": f"config_not_found:{cfg_path}"}))
    sys.exit(0)

data = json.loads(cfg_path.read_text(encoding="utf-8"))
wallets = data.get("tracked_wallets")
if not isinstance(wallets, list):
    print(json.dumps({"ok": False, "error": "tracked_wallets_missing"}))
    sys.exit(0)

target_entry = None
prev_active = None
label = addr[:10]
for item in wallets:
    if isinstance(item, dict) and str(item.get("address") or "").strip().lower() == addr:
        target_entry = item
        prev_active = bool(item.get("is_active", True))
        label = str(item.get("label") or label)
        item["is_active"] = new_active
        break

if target_entry is None:
    print(json.dumps({"ok": False, "error": f"whale_not_found:{addr}"}))
    sys.exit(0)

ts = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
bak_path = cfg_path.with_name(f"{cfg_path.name}.bak.{ts}")
shutil.copy2(cfg_path, bak_path)

serialized = json.dumps(data, indent=2, ensure_ascii=False) + "\n"
tmp_path = cfg_path.with_name(f"{cfg_path.name}.tmp.{ts}")
tmp_path.write_text(serialized, encoding="utf-8")
json.loads(tmp_path.read_text(encoding="utf-8"))
with cfg_path.open("w", encoding="utf-8") as fh:
    fh.write(serialized)
    fh.flush()
tmp_path.unlink(missing_ok=True)

# Immediately apply to live sim_bots.db tracked_wallets without restarting or touching open positions
db_updated = False
if db_path.exists():
    now_ts = int(time.time())
    conn = sqlite3.connect(str(db_path), timeout=10.0)
    try:
        conn.execute("PRAGMA busy_timeout = 10000;")
        conn.execute("BEGIN IMMEDIATE;")
        if new_active:
            cur = conn.execute(
                "UPDATE tracked_wallets SET is_active = 1, last_processed_ts = MAX(last_processed_ts, ?) WHERE LOWER(address) = ?",
                (now_ts, addr),
            )
            if cur.rowcount == 0:
                conn.execute(
                    "INSERT INTO tracked_wallets (address, label, is_active, last_processed_ts) VALUES (?, ?, 1, ?)",
                    (addr, label, now_ts),
                )
        else:
            conn.execute(
                "UPDATE tracked_wallets SET is_active = 0 WHERE LOWER(address) = ?",
                (addr,),
            )
        conn.commit()
        db_updated = True
    finally:
        conn.close()

print(
    json.dumps(
        {
            "ok": True,
            "address": addr,
            "label": label,
            "prev_is_active": prev_active,
            "is_active": new_active,
            "db_updated": db_updated,
            "backup_path": str(bak_path),
        },
        ensure_ascii=False,
    )
)
"""

_REMOTE_TOGGLE_WHALE_CMD = (
    "python3 -c 'import base64; exec(base64.b64decode(\""
    + base64.b64encode(_REMOTE_TOGGLE_WHALE_SCRIPT.encode("utf-8")).decode("ascii")
    + "\"))'"
)


class BotSettingsManager:
    """Safely reads & updates remote bot config.json over SSH with strict validation, backups, and SQLite audit log."""

    def __init__(
        self,
        registry: BotRegistry,
        db_path: Path | str = DEFAULT_USERS_DB_PATH,
        ssh_runner: Callable[..., tuple[int, str, str, int]] = _run_ssh_sync,
        cache_ttl_sec: float = SETTINGS_CACHE_TTL_SEC,
        control_bridge: DashboardControlBridgeClient | None = None,
    ) -> None:
        self.registry = registry
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._ssh_runner = ssh_runner
        self._exec_mode = "local" if self._ssh_runner is _run_local_sync else "ssh"
        self._control_bridge = (
            control_bridge
            if control_bridge is not None
            else (DashboardControlBridgeClient.from_env() if self._exec_mode == "local" else None)
        )
        self._cache_ttl = cache_ttl_sec
        self._cache: dict[str, tuple[float, dict[str, Any]]] = {}
        self._lock = asyncio.Lock()
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=5.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout = 5000;")
        return conn

    def _init_db(self) -> None:
        conn = self._connect()
        try:
            conn.executescript(
                """
                PRAGMA journal_mode = WAL;
                CREATE TABLE IF NOT EXISTS bot_settings_audit (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER,
                    user_label TEXT NOT NULL DEFAULT '',
                    bot_id TEXT NOT NULL,
                    changed_fields_json TEXT NOT NULL,
                    backup_path TEXT NOT NULL DEFAULT '',
                    restarted INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_bot_settings_audit_bot
                    ON bot_settings_audit (bot_id, id DESC);
                """
            )
            conn.commit()
        finally:
            conn.close()

    def _resolve_bot_meta(self, bot_id: str) -> dict[str, Any]:
        bot = self.registry.get_bot(bot_id)
        if bot is None:
            raise LookupError(f"bot_not_found:{bot_id}")
        module_type = str(bot.get("module_type") or bot_id)
        if module_type not in BOT_SETTINGS_SPECS:
            raise ValueError(f"settings_not_supported:{bot_id}")
        config_path = str((bot.get("extra_files") or {}).get("config_path") or "").strip()
        if not SAFE_CONFIG_PATH_RE.match(config_path):
            raise ValueError(f"unsafe_config_path:{config_path}")
        container_name = str(bot.get("container_name") or "").strip()
        if container_name and not SAFE_CONTAINER_RE.match(container_name):
            raise ValueError(f"unsafe_container_name:{container_name}")
        bot_env = normalize_env(bot.get("env"))
        return {
            "bot_id": bot_id,
            "env": bot_env,
            "module_type": module_type,
            "config_path": config_path,
            "container_name": container_name,
        }

    def get_recent_audit(self, bot_id: str, limit: int = 5) -> list[dict[str, Any]]:
        conn = self._connect()
        try:
            rows = conn.execute(
                """
                SELECT id, user_label, bot_id, changed_fields_json, backup_path, restarted, created_at
                  FROM bot_settings_audit
                 WHERE bot_id = ?
                 ORDER BY id DESC
                 LIMIT ?
                """,
                (bot_id, int(limit)),
            ).fetchall()
        finally:
            conn.close()

        out: list[dict[str, Any]] = []
        for r in rows:
            try:
                changes = json.loads(r["changed_fields_json"] or "{}")
            except Exception:
                changes = {}
            out.append(
                {
                    "id": int(r["id"]),
                    "user_label": str(r["user_label"] or ""),
                    "bot_id": str(r["bot_id"]),
                    "changes": changes,
                    "backup_path": str(r["backup_path"] or ""),
                    "restarted": bool(r["restarted"]),
                    "created_at": str(r["created_at"]),
                }
            )
        return out

    def _record_audit(
        self,
        *,
        user_id: int | None,
        user_label: str,
        bot_id: str,
        changes: dict[str, Any],
        backup_path: str,
        restarted: bool,
    ) -> None:
        conn = self._connect()
        try:
            conn.execute(
                """
                INSERT INTO bot_settings_audit (
                    user_id, user_label, bot_id, changed_fields_json, backup_path, restarted, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    user_id,
                    user_label,
                    bot_id,
                    json.dumps(changes, ensure_ascii=False),
                    backup_path,
                    1 if restarted else 0,
                    utc_now_iso(),
                ),
            )
            conn.commit()
        finally:
            conn.close()

    async def _fetch_remote_config(self, config_path: str) -> dict[str, Any]:
        ssh_host = self.registry.get_ssh_host()
        payload = json.dumps({"config_path": config_path})
        rc, stdout, stderr, _ = await asyncio.to_thread(
            self._ssh_runner,
            ssh_host,
            _REMOTE_READ_CMD,
            payload,
            20.0,
        )
        if rc != 0:
            raise RuntimeError(f"ssh_read_failed (rc={rc}): {(stderr or stdout).strip()[:220]}")
        try:
            parsed = json.loads(stdout)
        except json.JSONDecodeError as exc:
            raise RuntimeError(f"invalid_remote_json: {stdout[:180]}") from exc
        if not parsed.get("ok") or not isinstance(parsed.get("config"), dict):
            raise RuntimeError(str(parsed.get("error") or "remote_read_error"))
        return parsed["config"]

    async def get_settings(self, bot_id: str, force_refresh: bool = False) -> dict[str, Any]:
        meta = self._resolve_bot_meta(bot_id)
        now = time.time()
        cached = self._cache.get(bot_id)
        if not force_refresh and cached is not None and (now - cached[0]) < self._cache_ttl:
            raw_cfg = cached[1]
            from_cache = True
        else:
            raw_cfg = await self._fetch_remote_config(meta["config_path"])
            self._cache[bot_id] = (now, raw_cfg)
            from_cache = False

        fields, values = extract_ui_settings(meta["module_type"], raw_cfg)
        initial_balance = float(raw_cfg.get("initial_balance_usd") or 2000.0)
        return {
            "ok": True,
            "bot_id": bot_id,
            "module_type": meta["module_type"],
            "container_name": meta["container_name"],
            "config_path": meta["config_path"],
            "initial_balance_usd": initial_balance,
            "cached": from_cache,
            "fields": fields,
            "values": values,
            "audit_log": self.get_recent_audit(bot_id, limit=5),
            "fetched_at": utc_now_iso(),
        }

    async def update_settings(
        self,
        bot_id: str,
        *,
        values: dict[str, Any],
        restart_container: bool = False,
        user_id: int | None = None,
        user_label: str = "",
    ) -> dict[str, Any]:
        meta = self._resolve_bot_meta(bot_id)
        if meta["env"] == "live":
            if restart_container:
                raise PermissionError("live_restart_disabled_in_dashboard")
            if self._exec_mode == "local":
                raise PermissionError("live_config_readonly")

        effective_restart = bool(restart_container)
        restart_note_override = ""
        if effective_restart and self._exec_mode == "local" and not Path("/var/run/docker.sock").exists():
            effective_restart = False
            restart_note_override = "Container restart disabled (docker.sock removed from hardened dashboard)"

        async with self._lock:
            # Always read live remote config before applying patch so we never overwrite stale data
            raw_cfg = await self._fetch_remote_config(meta["config_path"])
            _, current_ui = extract_ui_settings(meta["module_type"], raw_cfg)
            _, patch_map, changed = validate_settings_patch(meta["module_type"], values, current_ui)

            if not changed and not effective_restart:
                fields, cur_vals = extract_ui_settings(meta["module_type"], raw_cfg)
                return {
                    "ok": True,
                    "bot_id": bot_id,
                    "module_type": meta["module_type"],
                    "container_name": meta["container_name"],
                    "config_path": meta["config_path"],
                    "initial_balance_usd": float(raw_cfg.get("initial_balance_usd") or 2000.0),
                    "fields": fields,
                    "values": cur_vals,
                    "changed": {},
                    "backup_path": "",
                    "restarted": False,
                    "restart_message": restart_note_override or "no_changes",
                    "audit_log": self.get_recent_audit(bot_id, limit=5),
                    "updated_at": utc_now_iso(),
                }

            ssh_host = self.registry.get_ssh_host()
            write_req = json.dumps(
                {
                    "config_path": meta["config_path"],
                    "updates": patch_map,
                    "restart_container": effective_restart,
                    "container_name": meta["container_name"],
                }
            )
            rc, stdout, stderr, _ = await asyncio.to_thread(
                self._ssh_runner,
                ssh_host,
                _REMOTE_WRITE_CMD,
                write_req,
                40.0,
            )
            if rc != 0:
                raise RuntimeError(f"ssh_write_failed (rc={rc}): {(stderr or stdout).strip()[:220]}")
            try:
                res = json.loads(stdout)
            except json.JSONDecodeError as exc:
                raise RuntimeError(f"invalid_remote_write_json: {stdout[:180]}") from exc
            if not res.get("ok"):
                raise RuntimeError(str(res.get("error") or "remote_write_error"))

            new_cfg = res.get("config") or raw_cfg
            self._cache[bot_id] = (time.time(), new_cfg)
            backup_path = str(res.get("backup_path") or "")
            restarted = bool(res.get("restarted", False))
            restart_msg = restart_note_override or str(res.get("restart_message") or "")

            self._record_audit(
                user_id=user_id,
                user_label=user_label,
                bot_id=bot_id,
                changes=changed,
                backup_path=backup_path,
                restarted=restarted,
            )

            fields, new_vals = extract_ui_settings(meta["module_type"], new_cfg)
            return {
                "ok": True,
                "bot_id": bot_id,
                "module_type": meta["module_type"],
                "container_name": meta["container_name"],
                "config_path": meta["config_path"],
                "initial_balance_usd": float(new_cfg.get("initial_balance_usd") or 2000.0),
                "fields": fields,
                "values": new_vals,
                "changed": changed,
                "backup_path": backup_path,
                "restarted": restarted,
                "restart_message": restart_msg,
                "audit_log": self.get_recent_audit(bot_id, limit=5),
                "updated_at": utc_now_iso(),
            }

    async def toggle_copy_whale(
        self,
        bot_id: str,
        *,
        address: str,
        is_active: bool,
        user_id: int | None = None,
        user_label: str = "",
    ) -> dict[str, Any]:
        """Toggle a tracked whale's is_active flag in poly_copy config.json + SQLite immediately (no restart)."""
        meta = self._resolve_bot_meta(bot_id)
        if meta["module_type"] != "poly_copy":
            raise ValueError(f"whales_not_supported:{bot_id}")

        addr = str(address or "").strip().lower()
        if not SAFE_WHALE_ADDR_RE.match(addr):
            raise ValueError(f"invalid_whale_address:{address}")

        bot_cfg = self.registry.get_bot(bot_id) or {}
        db_path = str(bot_cfg.get("db_path") or "/root/sim_bots/poly_copy/data/sim_bots.db").strip()
        if not SAFE_DB_PATH_RE.match(db_path):
            raise ValueError(f"unsafe_db_path:{db_path}")

        async with self._lock:
            if self._control_bridge is not None and self._control_bridge.is_configured():
                res = await self._control_bridge.toggle_whale(bot_id, addr, bool(is_active))
            elif self._exec_mode == "local" and meta["env"] == "live":
                raise RuntimeError("control_bridge_unavailable_for_live_whale_toggle")
            else:
                ssh_host = self.registry.get_ssh_host()
                req_payload = json.dumps(
                    {
                        "config_path": meta["config_path"],
                        "db_path": db_path,
                        "address": addr,
                        "is_active": bool(is_active),
                    }
                )
                rc, stdout, stderr, _ = await asyncio.to_thread(
                    self._ssh_runner,
                    ssh_host,
                    _REMOTE_TOGGLE_WHALE_CMD,
                    req_payload,
                    25.0,
                )
                if rc != 0:
                    raise RuntimeError(f"ssh_whale_toggle_failed (rc={rc}): {(stderr or stdout).strip()[:220]}")
                try:
                    res = json.loads(stdout)
                except json.JSONDecodeError as exc:
                    raise RuntimeError(f"invalid_remote_whale_json: {stdout[:180]}") from exc
                if not res.get("ok"):
                    err_code = str(res.get("error") or "whale_toggle_error")
                    if err_code.startswith("whale_not_found:"):
                        raise LookupError(err_code)
                    raise RuntimeError(err_code)

            self._cache.pop(bot_id, None)
            self._record_audit(
                user_id=user_id,
                user_label=user_label,
                bot_id=bot_id,
                changes={
                    f"whale:{res.get('label') or addr[:10]}": {
                        "old": bool(res.get("prev_is_active")),
                        "new": bool(res.get("is_active")),
                    }
                },
                backup_path=str(res.get("backup_path") or ""),
                restarted=False,
            )
            return {
                "ok": True,
                "bot_id": bot_id,
                "address": addr,
                "label": str(res.get("label") or addr[:10]),
                "prev_is_active": bool(res.get("prev_is_active")),
                "is_active": bool(res.get("is_active")),
                "db_updated": bool(res.get("db_updated")),
                "backup_path": str(res.get("backup_path") or ""),
                "updated_at": utc_now_iso(),
            }
