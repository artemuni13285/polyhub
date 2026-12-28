"""Integration tests for poly_maker in poly_dashboard (4 Paper bots, Live 1/1 isolation, collector & ai_analyst)."""

from __future__ import annotations

import asyncio
import json
import sqlite3
import sys
from pathlib import Path

DASHBOARD_DIR = Path(__file__).resolve().parent.parent
REPO_ROOT = DASHBOARD_DIR.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
if str(DASHBOARD_DIR) not in sys.path:
    sys.path.insert(0, str(DASHBOARD_DIR))

from ai_analyst.facts import build_facts_from_snapshot
from backend.bot_settings import extract_ui_settings
from backend.registry import BotRegistry, is_bot_hidden, parse_hidden_bots
from collector import hub_collector


def _create_simple_bot_db(path: Path, *, bot_id: str, initial_balance: float, cash_usd: float) -> None:
    con = sqlite3.connect(str(path))
    con.executescript(
        """
        CREATE TABLE bots_state (
            bot_id TEXT PRIMARY KEY,
            initial_balance_usd REAL NOT NULL,
            cash_usd REAL NOT NULL,
            peak_equity_usd REAL NOT NULL,
            daily_start_equity_usd REAL NOT NULL,
            is_active INTEGER NOT NULL DEFAULT 1,
            pause_reason TEXT,
            updated_at TEXT NOT NULL
        );
        CREATE TABLE bot_meta (bot_id TEXT, meta_key TEXT, meta_value TEXT, updated_at TEXT);
        CREATE TABLE tracked_wallets (address TEXT PRIMARY KEY, label TEXT, is_active INTEGER, last_processed_ts INTEGER);
        CREATE TABLE arb_baskets (
            basket_id TEXT PRIMARY KEY,
            group_id TEXT,
            strategy_kind TEXT,
            event_slug TEXT,
            status TEXT,
            total_cost_usd REAL,
            expected_payout_usd REAL,
            realized_pnl_usd REAL,
            created_at TEXT,
            closed_at TEXT
        );
        CREATE TABLE positions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            bot_id TEXT NOT NULL,
            condition_id TEXT,
            event_slug TEXT,
            question TEXT,
            market_question TEXT,
            asset TEXT,
            market_type TEXT,
            strike_low REAL,
            strike_high REAL,
            strike_label TEXT,
            sport TEXT,
            league TEXT,
            match_title TEXT,
            home_team TEXT,
            away_team TEXT,
            start_time_utc TEXT,
            odds_provider TEXT,
            sharp_book TEXT,
            sharp_decimal_odds REAL,
            overround REAL,
            fair_prob REAL,
            spot_at_entry REAL,
            forward_at_entry REAL,
            iv_at_entry REAL,
            outcome TEXT,
            side TEXT,
            token_id TEXT,
            shares REAL,
            avg_entry_price REAL,
            entry_vwap REAL,
            effective_price REAL,
            model_prob REAL,
            edge_at_entry REAL,
            cost_usd REAL,
            fee_usd REAL,
            exit_price REAL,
            payout_usd REAL,
            pnl_usd REAL,
            source_wallet TEXT,
            status TEXT,
            end_date TEXT,
            opened_at TEXT,
            closed_at TEXT
        );
        CREATE TABLE trades_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            bot_id TEXT NOT NULL,
            timestamp TEXT,
            action TEXT,
            condition_id TEXT,
            token_id TEXT,
            question TEXT,
            market_question TEXT,
            asset TEXT,
            strike_label TEXT,
            sport TEXT,
            sharp_book TEXT,
            match_title TEXT,
            strategy_kind TEXT,
            outcome TEXT,
            side TEXT,
            source_wallet TEXT,
            market_vwap REAL,
            sim_price REAL,
            whale_price REAL,
            slippage_pct REAL,
            iv_used REAL,
            net_edge REAL,
            size_usd REAL,
            shares REAL,
            fee_usd REAL,
            pnl_usd REAL,
            cash_after REAL,
            note TEXT
        );
        CREATE TABLE skipped_signals (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            timestamp TEXT,
            bot_id TEXT,
            condition_id TEXT,
            reason TEXT,
            detail TEXT
        );
        """
    )
    con.execute(
        "INSERT INTO bots_state VALUES (?, ?, ?, ?, ?, 1, NULL, '2026-12-28T18:00:00Z')",
        (bot_id, initial_balance, cash_usd, max(initial_balance, cash_usd), cash_usd),
    )
    con.commit()
    con.close()


def _create_maker_db(path: Path) -> None:
    # Load poly_maker MakerDB schema directly from file to avoid src package name collisions
    maker_db_src = (REPO_ROOT / "poly_maker" / "src" / "db.py").read_text(encoding="utf-8")
    start = maker_db_src.index('SCHEMA_SQL = """') + len('SCHEMA_SQL = """')
    end = maker_db_src.index('"""', start)
    schema_sql = maker_db_src[start:end]

    con = sqlite3.connect(str(path))
    con.executescript(schema_sql)
    con.execute(
        "INSERT INTO bots_state VALUES ('poly_maker', 5000.0, 5012.50, 5012.50, 5000.0, 1, NULL, '2026-12-28T18:00:00Z', '2026-12-28')"
    )
    con.execute("INSERT INTO bot_meta VALUES ('poly_maker', 'accounting_ok', '1', '2026-12-28T18:00:00Z')")
    con.execute("INSERT INTO bot_meta VALUES ('poly_maker', 'ws_connected', '1', '2026-12-28T18:00:00Z')")
    con.execute("INSERT INTO bot_meta VALUES ('poly_maker', 'ws_messages_total', '142', '2026-12-28T18:00:00Z')")
    for idx in range(1, 6):
        tier = "TIER_A" if idx <= 3 else "TIER_B"
        con.execute(
            """
            INSERT INTO maker_markets (
                slot_index, condition_id, event_slug, event_title, question, tier,
                yes_token_id, no_token_id, end_date, neg_risk, tick_size,
                rewards_min_size, rewards_max_spread, daily_pool_usd, fee_type, fee_rate, fee_exponent,
                slot_capital_usd, midpoint, best_bid, best_ask, spread_usd,
                our_yes_bid, our_no_bid, our_yes_shares, our_no_shares,
                inv_yes_shares, inv_yes_avg_price, inv_yes_cost_usd,
                inv_no_shares, inv_no_avg_price, inv_no_cost_usd,
                comp_usd_in_zone, q_our, q_comp, est_daily_reward_usd,
                max_1h_jump_72h, jumps_ge_2c_72h, status, status_reason,
                cooldown_until, added_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, '2027-06-30T00:00:00Z', 0, 0.001,
                      100.0, 0.045, 200.0, 'zero_fees', 0.0, 1.0,
                      1000.0, 0.50, 0.495, 0.505, 0.01,
                      0.477, 0.477, 1048, 1048,
                      0.0, 0.0, 0.0, 0.0, 0.0, 0.0,
                      30000.0, 260.0, 8000.0, 4.50,
                      0.015, 0, 'QUOTING', '', NULL, '2026-12-28T18:00:00Z', '2026-12-28T18:00:00Z')
            """,
            (idx, f"0xmk{idx}", f"ev-slug-{idx}", f"Event {idx}", f"Calm Market #{idx}", tier, f"tok_y{idx}", f"tok_n{idx}"),
        )
    con.execute(
        """
        INSERT INTO maker_daily_rewards VALUES (
            '2026-12-27', 12.50, 12.50, 0.0, -1.20, 1.20, 1440, 1440, 0, 1, 'PAID', '2026-12-28T00:00:01Z', '2026-12-28T00:00:01Z'
        )
        """
    )
    con.execute(
        """
        INSERT INTO maker_daily_rewards VALUES (
            '2026-12-28', 0.42, 0.0, 0.0, 0.0, 0.0, 45, 45, 0, 0, 'ACCRUING', NULL, '2026-12-28T18:00:00Z'
        )
        """
    )
    con.execute(
        """
        INSERT INTO trades_log (bot_id, timestamp, action, condition_id, event_slug, question, tier, side, token_id, price, shares, size_usd, fee_usd, pnl_usd, note)
        VALUES ('poly_maker', '2026-12-28T00:00:01Z', 'REWARD_PAYOUT', '', 'rewards-2026-12-27', 'Rewards 2026-12-27', 'PORTFOLIO', 'USDC', '', 1.0, 12.50, 12.50, 0.0, 12.50, 'TRADE_TYPE=REWARD_PAYOUT')
        """
    )
    con.commit()
    con.close()


def test_poly_maker_dashboard_four_paper_bots_exact_summary_and_live_isolation(tmp_path: Path) -> None:
    """Verify 4 active Paper bots (Копитрейдер, Спорт-Value, Арбитраж, Мейкер) with exact $0.00 summary match,
    while Live keeps strictly 1/1 (live_poly_copy) and docker-compose preserves :ro & hidden bots."""
    hidden_csv = "poly_weather,poly_bonds,poly_trackers,poly_crypto"
    hidden = parse_hidden_bots(hidden_csv)

    # 1. Verify registry & docker-compose wiring
    reg = BotRegistry(DASHBOARD_DIR / "bots_registry.json", hidden_bots=hidden)
    paper_visible = reg.get_bots(env="paper", include_hidden=False)
    assert [b["id"] for b in paper_visible if not b.get("archived")] == [
        "poly_copy",
        "poly_sport",
        "poly_arb",
        "poly_maker",
    ]
    live_visible = reg.get_bots(env="live", include_hidden=False)
    assert [b["id"] for b in live_visible if not b.get("archived")] == ["live_poly_copy"]
    assert is_bot_hidden({"id": "poly_maker", "module_type": "poly_maker"}, hidden) is False

    compose_txt = (DASHBOARD_DIR / "docker-compose.yml").read_text(encoding="utf-8")
    assert "/root/sim_bots/poly_maker:/root/sim_bots/poly_maker:ro" in compose_txt
    assert f"DASHBOARD_HIDDEN_BOTS=${{DASHBOARD_HIDDEN_BOTS:-{hidden_csv}}}" in compose_txt
    assert "docker.sock" not in compose_txt or "NO docker.sock" in compose_txt

    # 2. Verify bot_settings extraction for poly_maker
    maker_cfg = json.loads((REPO_ROOT / "poly_maker" / "config.json").read_text(encoding="utf-8"))
    fields, vals = extract_ui_settings("poly_maker", maker_cfg)
    assert len(fields) == 5
    assert vals["spread_offset_pct"] == 50.0
    assert vals["slot_capital_usd"] == 1000.0
    assert vals["circuit_breaker_jump_cents"] == 2.0

    # 3. Run hub_collector across all 8 Paper DBs with hidden_bots -> strictly 4 visible Paper bots, $0.00 sum match!
    copy_db = tmp_path / "copy.db"
    sport_db = tmp_path / "sport.db"
    arb_db = tmp_path / "arb.db"
    maker_db = tmp_path / "maker.db"
    weather_db = tmp_path / "weather.db"
    crypto_db = tmp_path / "crypto.db"
    bonds_db = tmp_path / "bonds.db"
    trackers_db = tmp_path / "trackers.db"

    _create_simple_bot_db(copy_db, bot_id="poly_copy", initial_balance=2000.0, cash_usd=4500.00)
    _create_simple_bot_db(sport_db, bot_id="poly_sport", initial_balance=2000.0, cash_usd=2340.24)
    _create_simple_bot_db(arb_db, bot_id="poly_arb", initial_balance=2000.0, cash_usd=1993.10)
    _create_maker_db(maker_db)
    for p, bid in ((weather_db, "poly_weather"), (crypto_db, "poly_crypto"), (bonds_db, "poly_bonds"), (trackers_db, "poly_trackers")):
        _create_simple_bot_db(p, bot_id=bid, initial_balance=2000.0, cash_usd=1800.00)

    bots_cfg = [
        {"id": "poly_copy", "env": "paper", "name": "Копитрейдер", "module_type": "poly_copy", "accent_color": "#38bdf8", "db_path": str(copy_db), "container_name": "sim_poly_copy", "enabled": True},
        {"id": "poly_weather", "env": "paper", "name": "Погода v2", "module_type": "poly_weather", "accent_color": "#10b981", "db_path": str(weather_db), "container_name": "sim_poly_weather", "enabled": True},
        {"id": "poly_crypto", "env": "paper", "name": "Крипто-опционы", "module_type": "poly_crypto", "accent_color": "#8b5cf6", "db_path": str(crypto_db), "container_name": "sim_poly_crypto", "enabled": True},
        {"id": "poly_sport", "env": "paper", "name": "Спорт-Value", "module_type": "poly_sport", "accent_color": "#f59e0b", "db_path": str(sport_db), "container_name": "sim_poly_sport", "enabled": True},
        {"id": "poly_arb", "env": "paper", "name": "Арбитраж", "module_type": "poly_arb", "accent_color": "#14b8a6", "db_path": str(arb_db), "container_name": "sim_poly_arb", "enabled": True},
        {"id": "poly_bonds", "env": "paper", "name": "Пост-фактум", "module_type": "poly_bonds", "accent_color": "#84cc16", "db_path": str(bonds_db), "container_name": "sim_poly_bonds", "enabled": True},
        {"id": "poly_trackers", "env": "paper", "name": "Трекеры", "module_type": "poly_trackers", "accent_color": "#ec4899", "db_path": str(trackers_db), "container_name": "sim_poly_trackers", "enabled": True},
        {"id": "poly_maker", "env": "paper", "name": "Мейкер", "module_type": "poly_maker", "accent_color": "#06b6d4", "db_path": str(maker_db), "container_name": "sim_poly_maker", "enabled": True},
    ]

    snap = hub_collector.collect_snapshot(bots_cfg, no_network=True, hidden_bots=hidden_csv)
    assert [b["id"] for b in snap["bots"]] == ["poly_copy", "poly_sport", "poly_arb", "poly_maker"]
    assert snap["summary"]["total_bots"] == 4
    assert snap["summary"]["active_bots"] == 4
    assert snap["summary"]["initial_balance_usd"] == 11000.0  # 2k + 2k + 2k + 5k

    sum_fact = round(sum(b["metrics"]["realized_equity_usd"] for b in snap["bots"]), 2)
    sum_mtm = round(sum(b["metrics"]["mtm_equity_usd"] for b in snap["bots"]), 2)
    assert snap["summary"]["realized_equity_usd"] == sum_fact == round(4500.0 + 2340.24 + 1993.10 + 5012.50, 2)
    assert snap["summary"]["mtm_equity_usd"] == sum_mtm

    mk_bot = next(b for b in snap["bots"] if b["id"] == "poly_maker")
    assert mk_bot["metrics"]["realized_pnl_usd"] == 12.50
    assert mk_bot["details"]["accounting_ok"] is True
    assert len(mk_bot["details"]["maker_markets"]) == 5
    assert mk_bot["details"]["maker_summary"]["total_paid_rewards_usd"] == 12.50
    assert mk_bot["details"]["maker_summary"]["circuit_breaker_hits"] == 1
    assert mk_bot["details"]["maker_summary"]["est_daily_usd"] == 22.50
    assert mk_bot["details"]["maker_summary"]["ws_connected"] is True

    # 4. Verify ai_analyst facts builds maker_analytics cleanly
    facts = build_facts_from_snapshot(snap, db_paths={"poly_maker": str(maker_db)}, hidden_bots=hidden_csv)
    assert "maker_analytics" in facts
    assert len(facts["maker_analytics"]["active_markets"]) == 5
    assert facts["maker_analytics"]["summary"]["total_paid_rewards_usd"] == 12.50
