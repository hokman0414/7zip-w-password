from __future__ import annotations

import ast
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from silent_stocks.config import Settings
from silent_stocks.portfolio_risk import APPROVAL, assess, propose
from silent_stocks.scheduler import build_trigger

PKG = Path(__file__).resolve().parent.parent / "silent_stocks"


def snapshot():
    bench = [100 + i for i in range(12)]
    return {"positions": {"option_level": None, "portfolio": {"total_value": 1000.0, "cash": 0.0, "crypto_value": 0.0},
                          "benchmark": {"price": 112, "monthly_closes": bench},
                          "holdings": [
                              {"symbol": "BIG", "quantity": 50, "price": 10.0, "monthly_closes": [8 + 0.2 * i for i in range(12)]},
                              {"symbol": "LEV", "quantity": 10, "price": 10.0, "leverage": 2.0, "asset_type": "leveraged_etf",
                               "monthly_closes": [10, 14, 8, 15, 7, 13, 9, 16, 8, 12, 9, 11]},
                              {"symbol": "IDX", "quantity": 4, "price": 100.0, "asset_type": "index_etf", "monthly_closes": bench}]}}


def test_concentration_and_leverage_trims_are_proposals_only():
    risk = assess(snapshot())
    assert risk["correlation_pairs"] == sorted(risk["correlation_pairs"], key=lambda p: abs(p["corr"]), reverse=True)
    props = propose(risk)
    by = {p["symbol"]: p for p in props}
    assert by["BIG"]["side"] == "sell" and by["BIG"]["to_weight"] == 0.08
    assert by["LEV"]["to_weight"] == 0.03
    assert "IDX" in by and by["IDX"]["to_weight"] == 0.18
    for p in props:
        if p["side"] in ("buy", "sell"):
            assert p["status"] == APPROVAL
            assert p["review_equity_order"]["type"] == "market"


def test_no_buys_without_qualified_research():
    props = propose(assess(snapshot()), reports={})
    assert not [p for p in props if p["side"] == "buy" and p["kind"] == "research_buy"]
    assert any(p["kind"] == "no_buy" for p in props)


def test_idle_cash_buys_the_core_fund_up_to_35_percent():
    from silent_stocks.portfolio_risk import Holding

    spy = Holding("SPY", 3.28, 724.0, [], asset_type="index_etf", value=2373.0, weight=0.196)
    risk = {"total_value": 12120.0, "cash": 2473.0, "cash_spendable": 2473.0, "portfolio_beta": 1.0,
            "option_level": None, "holdings": [spy]}
    props = propose(risk, reinvest_symbol="SPY")
    buy = next(p for p in props if p["kind"] == "core_reinvest")
    assert buy["dollar_amount"] == 400.0
    assert buy["room_usd"] == 1867.0
    assert buy["review_equity_order"]["dollar_amount"] == "400.00"
    assert not any(p["side"] == "sell" and p["symbol"] == "SPY" for p in props)


def test_wider_cap_applies_only_to_the_core_fund():
    bench = [100 + i for i in range(12)]
    snap = {"positions": {"option_level": None, "portfolio": {"total_value": 1000.0, "cash": 0.0, "crypto_value": 0.0},
                          "benchmark": {"price": 112, "monthly_closes": bench},
                          "holdings": [
                              {"symbol": "SPY", "quantity": 2.5, "price": 100.0, "asset_type": "index_etf", "monthly_closes": bench},
                              {"symbol": "GLD", "quantity": 2.5, "price": 100.0, "asset_type": "commodity_etf", "monthly_closes": bench}]}}
    risk = assess(snap, core_symbol="SPY")
    flagged = {f["symbol"] for f in risk["flags"] if f["flag"] == "concentration"}
    assert flagged == {"GLD"}
    sells = {p["symbol"]: p for p in propose(risk, reinvest_symbol="SPY") if p["side"] == "sell"}
    assert sells["GLD"]["to_weight"] == 0.18
    assert "SPY" not in sells


def test_core_fund_inside_the_buffer_is_not_traded():
    from silent_stocks.portfolio_risk import Holding

    spy = Holding("SPY", 6.0, 724.0, [], asset_type="index_etf", value=4344.0, weight=0.36)
    risk = {"total_value": 12120.0, "cash": 2473.0, "cash_spendable": 2473.0, "portfolio_beta": 1.0,
            "option_level": None, "holdings": [spy]}
    props = propose(risk, reinvest_symbol="SPY")
    assert not any(p["symbol"] == "SPY" and p["side"] in ("buy", "sell") for p in props)


def test_research_buy_budget_ignores_names_already_held():
    from types import SimpleNamespace
    from silent_stocks.models import Status
    from silent_stocks.portfolio_risk import Holding

    def name(ticker, score, price):
        return SimpleNamespace(ticker=ticker, status=Status.QUALIFIED, price=price,
                               tally=SimpleNamespace(independent_yes=score, threshold=80),
                               stemple=[SimpleNamespace(dimension="military", assessment="supportive")],
                               techniques=[
                                   SimpleNamespace(technique="Analysis of Competing Hypotheses", details={"leading": "H1"}, applied=True),
                                   SimpleNamespace(technique="Red Team Analysis", details={"survives": True}, applied=True),
                                   SimpleNamespace(technique="Cross-Impact Analysis", applied=True, details={"driver_states": {
                                       "policy_tailwind": "favorable", "demand_growth": "favorable", "financing_risk": "unknown"}}),
                                   SimpleNamespace(technique="Bayesian Update", details={"posterior": 0.8}, applied=True),
                               ])

    held = Holding("HELD", 1, 100.0, [], value=100.0, weight=0.01)
    risk = {"total_value": 10000.0, "cash": 700.0, "cash_spendable": 700.0, "portfolio_beta": 1.0,
            "option_level": None, "holdings": [held]}
    props = propose(risk, {"HELD": name("HELD", 90, 100.0), "NEW": name("NEW", 85, 10.0)})
    buys = [p for p in props if p["kind"] == "research_buy"]
    assert [p["symbol"] for p in buys] == ["NEW"]
    assert buys[0]["dollar_amount"] == 200.0
    assert buys[0]["ref_price"] == 10.0


def test_stemple_and_policy_pick_stocks_not_funds():
    from types import SimpleNamespace
    from silent_stocks.models import Status
    from silent_stocks.portfolio_risk import Holding

    def val(growth, margin=0.2, fcf=1e6, ret=0.1, revenue=1e6):
        return SimpleNamespace(revenue_ttm=revenue, operating_margin=margin, fcf_ttm=fcf,
                               revenue_growth_yoy=growth, return_12m=ret)

    def dim(name, label):
        return SimpleNamespace(dimension=name, assessment=label)

    def chain():
        return SimpleNamespace(country="United States", stage="implementation", evidence_of_company_revenue=True)

    def sure(posterior):
        return [
            SimpleNamespace(technique="Analysis of Competing Hypotheses", details={"leading": "H1"}, applied=True),
            SimpleNamespace(technique="Red Team Analysis", details={"survives": True}, applied=True),
            SimpleNamespace(technique="Cross-Impact Analysis", applied=True, details={"driver_states": {
                "policy_tailwind": "favorable", "demand_growth": "favorable", "financing_risk": "unknown"}}),
            SimpleNamespace(technique="Bayesian Update", details={"posterior": posterior}, applied=True),
        ]

    def name(ticker, growth, stemple, chains, posterior=None, **kw):
        return SimpleNamespace(ticker=ticker, status=Status.DISQUALIFIED, price=20.0, vetoes=[],
                               valuation=val(growth, **kw), stemple=stemple, policy_chains=chains,
                               techniques=sure(posterior) if posterior is not None else [],
                               tally=SimpleNamespace(independent_yes=30, threshold=80))

    spy = Holding("SPY", 3, 700.0, [], asset_type="index_etf", value=2100.0, weight=0.20)
    risk = {"total_value": 10000.0, "cash": 2500.0, "cash_spendable": 2500.0, "portfolio_beta": 1.0,
            "option_level": None, "holdings": [spy]}
    mil = [dim("military", "supportive")]
    reports = {
        "SPY": name("SPY", 0.5, mil, [chain(), chain()]),
        "ADVERSE": name("ADVERSE", 0.4, mil + [dim("political", "adverse")], [chain()]),
        "THIN": name("THIN", 0.9, [dim("economic", "mixed")], []),
        "MID": name("MID", 0.2, mil, []),
        "LOW": name("LOW", 0.5, mil, [chain()], posterior=0.60),
        "HIGH": name("HIGH", 0.4, mil + [dim("technological", "supportive")], [chain(), chain()], posterior=0.80),
    }
    props = propose(risk, reports)
    buys = [p for p in props if p["side"] == "buy"]
    assert [p["symbol"] for p in buys] == ["HIGH"]
    assert "80%" in buys[0]["rationale"]
    assert buys[0]["kind"] == "stock_buy" and buys[0]["dollar_amount"] == 400.0


def test_no_buy_names_the_best_score():
    from types import SimpleNamespace
    from silent_stocks.models import Status

    report = SimpleNamespace(ticker="TWIN", status=Status.DISQUALIFIED, price=23.0,
                             tally=SimpleNamespace(independent_yes=39, threshold=80), vetoes=[])
    held = snapshot()
    props = propose(assess(held), reports={"TWIN": report})
    line = next(p["rationale"] for p in props if p["kind"] == "no_buy")
    assert "TWIN 39/100" in line and "The gate is 80" in line


def _report(vetoes: list[str]):
    from types import SimpleNamespace
    return SimpleNamespace(status=SimpleNamespace(value="DISQUALIFIED"),
                           vetoes=[SimpleNamespace(code=c, severity="critical") for c in vetoes])


def test_veto_trims_need_complete_fundamentals():
    snap = snapshot()
    snap["positions"]["holdings"][0]["quantity"] = 5
    trimmed = {p["symbol"] for p in propose(assess(snap, reports={"BIG": _report(["SEVERE_DILUTION"])})) if p["side"] == "sell"}
    assert "BIG" in trimmed
    risk = assess(snap, reports={"BIG": _report(["MISSING_FUNDAMENTALS", "SEVERE_DILUTION"])})
    assert "BIG" not in {p["symbol"] for p in propose(risk) if p["side"] == "sell"}
    assert any(f["flag"] == "veto_needs_review" and f["symbol"] == "BIG" for f in risk["flags"])


def test_package_never_places_orders():
    for f in PKG.rglob("*.py"):
        tree = ast.parse(f.read_text())
        names = {n.attr if isinstance(n, ast.Attribute) else getattr(n, "id", None) for n in ast.walk(tree)}
        strings = {n.value for n in ast.walk(tree) if isinstance(n, ast.Constant) and isinstance(n.value, str)}
        assert "place_equity_order" not in names, f
        assert not any(s == "place_equity_order" for s in strings), f


def test_scheduler_fires_at_9am_new_york():
    trig = build_trigger(Settings())
    tz = ZoneInfo("America/New_York")
    nxt = trig.get_next_fire_time(None, datetime(2026, 11, 6, 10, 0, tzinfo=tz))
    assert (nxt.hour, nxt.minute, nxt.weekday()) == (9, 0, 0)
    assert nxt.utcoffset().total_seconds() == -5 * 3600
