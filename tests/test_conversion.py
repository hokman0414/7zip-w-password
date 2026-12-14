from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import json

import pytest

from silent_stocks.config import ROOT, Settings
from silent_stocks.conversion import active_proposals, conversion_proposals, load_conversion
from silent_stocks.execution import plan_orders
from silent_stocks.portfolio_risk import assess

ET = ZoneInfo("America/New_York")
MONDAY_10 = datetime(2026, 11, 9, 10, 0, tzinfo=ET).astimezone(timezone.utc)


@pytest.fixture
def settings(tmp_path):
    return replace(Settings(), data_dir=tmp_path, db_path=tmp_path / "t.db", reports_dir=tmp_path / "r")


@pytest.fixture
def armed_env(monkeypatch):
    monkeypatch.setenv("ROBINHOOD_AGENTIC_ACCOUNT", "999990643")
    monkeypatch.delenv("SILENT_STOP", raising=False)


def cfg(**kw):
    base = dict(enabled=True, account_last4="0643", allowed_kinds=["risk_trim", "hedge", "research_buy", "core_reinvest"],
                max_order_usd=400, max_daily_turnover_pct=0.2, max_orders_per_day=6, cash_reserve_pct=0.05)
    from silent_stocks.execution import AutotradeConfig
    return AutotradeConfig(**(base | kw))


def doc(cash=0.0, total=1000.0):
    return {"captured_at": MONDAY_10.isoformat(), "positions": {
        "portfolio": {"total_value": total, "equity_value": total - cash, "cash": cash, "buying_power": cash},
        "benchmark": {"price": 1, "monthly_closes": [1] * 12},
        "holdings": [{"symbol": "AAA", "quantity": 10, "available": 8, "price": 50.0, "monthly_closes": [50] * 12},
                     {"symbol": "BBB", "quantity": 10, "available": 10, "price": 50.0, "monthly_closes": [50] * 12}]}}


SELL = {"symbol": "AAA", "side": "sell", "quantity": 9.0, "kind": "risk_trim", "rationale": "r"}
BUY = {"symbol": "SPY", "side": "buy", "dollar_amount": 300.0, "kind": "core_reinvest", "rationale": "r"}

SLEEVE = {
    "enabled": True,
    "keep": ["LLY", "MU"],
    "targets": [
        {"symbol": "VTI", "weight": 0.35, "asset_type": "index_etf"},
        {"symbol": "BUG", "weight": 0.18, "asset_type": "index_etf"},
        {"symbol": "VXUS", "weight": 0.18, "asset_type": "index_etf"},
        {"symbol": "SGOV", "weight": 0.14, "asset_type": "treasury_etf"},
    ],
}


def book():
    bench = [100 + i for i in range(12)]
    rows = [
        ("SPY", 3.0, 800.0, "index_etf"),
        ("WDC", 4.0, 200.0, None),
        ("LLY", 1.0, 400.0, None),
        ("MU", 1.0, 130.0, None),
        ("SGOV", 0.5, 100.0, None),
        ("BITU", 0.02, 5.0, "leveraged_etf"),
    ]
    holdings = []
    for symbol, qty, price, asset in rows:
        item = {"symbol": symbol, "quantity": qty, "available": qty, "price": price, "monthly_closes": bench}
        if asset:
            item["asset_type"] = asset
        holdings.append(item)
    total = sum(q * p for _, q, p, _ in rows) + 300
    return {"positions": {"option_level": None,
                          "portfolio": {"total_value": total, "cash": 300.0, "buying_power": 300.0, "crypto_value": 0.0,
                                        "equity_value": total - 300},
                          "benchmark": {"price": 112, "monthly_closes": bench},
                          "holdings": holdings}}


def test_live_sleeve_is_paused_until_the_operator_approves():
    assert load_conversion() is None
    raw = json.loads((ROOT / "config" / "etf_conversion.json").read_text())
    assert raw["enabled"] is False
    assert raw["buys"] is False
    assert raw["sells"] is False
    assert raw["require_approval"] is True
    assert raw["do_not_buy"] == ["VOO", "SPY", "QQQ", "CIBR", "BUG"]
    assert sum(t["weight"] for t in raw["targets"]) == pytest.approx(1.0)
    assert [t["symbol"] for t in raw["targets"]] == ["VTI", "VXUS", "SCHD", "AVUV", "SGOV"]


def test_paused_sells_and_banned_buys_drop_out_of_the_plan():
    risk = assess(book(), core_symbol=None)
    props = conversion_proposals(risk, {**SLEEVE, "sells": False, "do_not_buy": ["BUG", "SPY"]}, max_order_usd=400)
    assert props and all(p["side"] == "buy" for p in props)
    assert "BUG" not in {p["symbol"] for p in props}
    assert "SPY" not in {p["symbol"] for p in props}


def test_buys_stay_off_when_the_operator_turns_them_off():
    risk = assess(book(), core_symbol=None)
    props = conversion_proposals(risk, {**SLEEVE, "buys": False}, max_order_usd=400)
    assert props and all(p["side"] == "sell" for p in props)
    assert not any(p["symbol"] in {"VTI", "BUG", "VXUS", "SGOV"} and p["side"] == "buy" for p in props)


def test_conversion_sells_the_stock_book_and_keeps_the_two_winners():
    risk = assess(book(), core_symbol="VTI")
    props = conversion_proposals(risk, SLEEVE, max_order_usd=400)
    sells = {p["symbol"] for p in props if p["side"] == "sell"}
    buys = [p["symbol"] for p in props if p["side"] == "buy"]
    assert "LLY" not in sells and "MU" not in sells and "BITU" not in sells
    assert "SPY" in sells and "WDC" in sells
    assert buys == ["VTI", "BUG", "VXUS", "SGOV"]
    assert props[0]["symbol"] == "SPY"


def test_active_proposals_drop_stock_buys_while_the_sleeve_is_on():
    risk = assess(book(), core_symbol="VTI")
    props = active_proposals(risk, {}, hedge_symbol="SH", reinvest_symbol="VTI", max_order_usd=400, conversion=SLEEVE)
    assert not any(p.get("kind") in {"stock_buy", "research_buy", "core_reinvest", "hedge"} and p.get("side") == "buy"
                   for p in props)
    assert any(p["kind"] == "etf_conversion" and p["symbol"] == "VTI" for p in props)


def test_conversion_buy_is_allowed_through_the_15_percent_halt(settings, armed_env):
    buy = {"symbol": "VTI", "side": "buy", "dollar_amount": 400.0, "kind": "etf_conversion", "rationale": "sleeve"}
    st = {"high_water_mark": 1250.0, "last_trades": {}}
    plan = plan_orders(cfg(allowed_kinds=["etf_conversion", "core_reinvest", "risk_trim"]), settings, [buy],
                       doc(cash=500), [], MONDAY_10, st)
    assert plan["buys_halted"] and plan["armed"]
    assert [(o["symbol"], o["side"]) for o in plan["orders"]] == [("VTI", "buy")]


def test_stock_buy_stays_halted_and_the_30_percent_line_blocks_the_plan(settings, armed_env):
    st = {"high_water_mark": 1250.0, "last_trades": {}}
    halted = plan_orders(cfg(), settings, [BUY], doc(cash=500), [], MONDAY_10, st)
    assert halted["orders"] == [] and "buys halted" in halted["rejected"][0]["reason"]
    buy = {"symbol": "VTI", "side": "buy", "dollar_amount": 400.0, "kind": "etf_conversion", "rationale": "sleeve"}
    stopped = plan_orders(cfg(allowed_kinds=["etf_conversion"]), settings, [buy], doc(cash=500), [], MONDAY_10,
                          {"high_water_mark": 2000.0, "last_trades": {}})
    assert not stopped["armed"] and stopped["orders"] == []


def test_funded_conversion_splits_the_day_between_sells_and_buys(settings, armed_env):
    sell = {"symbol": "AAA", "side": "sell", "quantity": 8.0, "kind": "etf_conversion", "rationale": "exit"}
    buy = {"symbol": "VTI", "side": "buy", "dollar_amount": 400.0, "kind": "etf_conversion", "rationale": "sleeve"}
    plan = plan_orders(cfg(allowed_kinds=["etf_conversion"], max_order_usd=400), settings, [sell, buy],
                       doc(cash=500, total=1000), [], MONDAY_10, {"high_water_mark": 1000.0, "last_trades": {}})
    by_side = {o["side"]: o["est_usd"] for o in plan["orders"]}
    assert by_side["sell"] == pytest.approx(100.0)
    assert by_side["buy"] == pytest.approx(100.0)


def test_conversion_buy_still_keeps_the_cash_reserve(settings, armed_env):
    buy = {"symbol": "VTI", "side": "buy", "dollar_amount": 400.0, "kind": "etf_conversion", "rationale": "sleeve"}
    plan = plan_orders(cfg(allowed_kinds=["etf_conversion"]), settings, [buy], doc(cash=40, total=1000), [],
                       MONDAY_10, {"high_water_mark": 1000.0, "last_trades": {}})
    assert plan["orders"] == [] and "insufficient spendable cash" in plan["rejected"][0]["reason"]
