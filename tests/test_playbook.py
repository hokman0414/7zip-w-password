from datetime import datetime, timezone

from zoneinfo import ZoneInfo

from silent_stocks.playbook import DEFAULT_RULES, learn_from_fills, parse_request, review_recorded_fills, size_request

ET = ZoneInfo("America/New_York")

FRIDAY = """
WDC, SNDK, DRAM Review / trim Heavy exposure to memory and storage cycles
NBIS, WULF, CIFR, IREN Trim first High-risk AI infrastructure and crypto-related exposure
BITU Exit candidate Daily 2x Bitcoin leverage
"""


def test_friday_request_parses_exit_trim_and_review():
    verbs = {(i["symbol"], i["verb"]) for i in parse_request(FRIDAY)}
    assert ("BITU", "exit") in verbs
    assert ("NBIS", "trim") in verbs and ("WULF", "trim") in verbs
    assert ("DRAM", "trim") in verbs
    assert ("WDC", "trim") in verbs
    assert ("AI", "trim") not in verbs


def test_exit_sells_the_position_and_a_failed_thesis_trims_half():
    holdings = [
        {"symbol": "BITU", "available": 17.950369, "price": 7.285, "asset_type": "leveraged_etf"},
        {"symbol": "NBIS", "available": 0.794992, "price": 84.2158},
        {"symbol": "NFLX", "available": 2.0, "price": 60.0},
        {"symbol": "DRAM", "available": 2.392945, "price": 34.365},
    ]
    sat = {
        "BITU": {"leading": "H4", "red_team_survives": False, "leveraged": True},
        "NBIS": {"leading": "H4", "red_team_survives": False},
        "NFLX": {"leading": "H1", "red_team_survives": True},
    }
    intents = [
        {"symbol": "BITU", "verb": "exit", "theme": "2x bitcoin"},
        {"symbol": "NBIS", "verb": "trim", "theme": "ai infra"},
        {"symbol": "NFLX", "verb": "trim", "theme": "thesis holds"},
        {"symbol": "WULF", "verb": "trim", "theme": "not held"},
        {"symbol": "DRAM", "verb": "review", "theme": "review only"},
    ]
    result = size_request(intents, holdings, sat, DEFAULT_RULES)
    by = {o["symbol"]: o for o in result["orders"]}
    assert by["BITU"]["quantity"] == "17.950369" and by["BITU"]["rule"] == "exit"
    assert by["NBIS"]["fraction"] == 0.5
    assert by["NFLX"]["fraction"] == 0.25
    assert "WULF trim: not held" in result["notes"]
    assert "DRAM review: review only, no order" in result["notes"]


def test_a_trim_with_no_report_is_unconfirmed_and_uses_half():
    holdings = [{"symbol": "DRAM", "available": 2.392945, "price": 34.365}]
    result = size_request([{"symbol": "DRAM", "verb": "trim", "theme": "memory"}], holdings, {}, DEFAULT_RULES)
    order = result["orders"][0]
    assert order["fraction"] == 0.5
    assert order["rule"] == "trim_thesis_fails"
    assert "unconfirmed" in order["rationale"]


def test_one_name_does_not_move_the_shared_fraction():
    rules = json_copy(DEFAULT_RULES)
    fills = [
        {"symbol": "CIFR", "side": "sell", "verb": "trim", "rule": "trim_thesis_fails", "fill_price": 5.505},
        {"symbol": "NBIS", "side": "sell", "verb": "trim", "rule": "trim_thesis_fails", "fill_price": 84.2158},
        {"symbol": "IREN", "side": "sell", "verb": "trim", "rule": "trim_thesis_fails", "fill_price": 12.405},
        {"symbol": "DRAM", "side": "sell", "verb": "trim", "rule": "trim_thesis_fails", "fill_price": 34.3618},
    ]
    prices = {"CIFR": 5.84, "NBIS": 87.11, "IREN": 12.55, "DRAM": 35.36}
    updated = learn_from_fills(rules, fills, prices, datetime(2026, 11, 22, tzinfo=timezone.utc))
    assert updated["fractions"]["trim_thesis_fails"] == 0.5
    assert "stays 0.50" in updated["gaps"][-1]["gap"]


def test_a_drop_after_the_trim_raises_the_next_fraction():
    rules = json_copy(DEFAULT_RULES)
    updated = learn_from_fills(rules, [{
        "symbol": "NBIS", "side": "sell", "verb": "trim", "rule": "trim_thesis_fails", "fill_price": 84.2158,
    }], {"NBIS": 70.0}, datetime(2026, 11, 23, tzinfo=timezone.utc))
    assert updated["fractions"]["trim_thesis_fails"] == 0.75
    assert "NBIS" in updated["gaps"][-1]["gap"]
    assert rules["fractions"]["trim_thesis_fails"] == 0.5


def json_copy(value):
    import json
    return json.loads(json.dumps(value))


def _fill(ref, **kw):
    base = {
        "ref_id": ref, "symbol": "NBIS", "side": "sell", "verb": "trim", "rule": "trim_thesis_fails",
        "status": "placed", "fill_price": 80.0, "filled_at": "2026-11-20T15:00:00Z",
    }
    return base | kw


def test_an_overnight_print_waits_and_a_later_regular_price_scores_once():
    rules = json_copy(DEFAULT_RULES)
    fill = _fill("ref-1")
    overnight = datetime(2026, 11, 23, 23, 0, tzinfo=ET)
    waiting = review_recorded_fills(rules, [fill], {"NBIS": 64.0}, {"NBIS": overnight}, overnight)
    assert waiting["fractions"]["trim_thesis_fails"] == 0.5
    assert "ref-1" not in waiting.get("scored_ref_ids", [])
    assert "outside the regular session" in waiting["gaps"][-1]["gap"]

    regular = datetime(2026, 11, 24, 10, 0, tzinfo=ET)
    scored = review_recorded_fills(waiting, [fill], {"NBIS": 64.0}, {"NBIS": regular}, regular)
    assert scored["fractions"]["trim_thesis_fails"] == 0.75
    assert scored["scored_ref_ids"] == ["ref-1"]

    again = review_recorded_fills(scored, [fill], {"NBIS": 40.0}, {"NBIS": regular}, regular)
    assert again["fractions"]["trim_thesis_fails"] == 0.75
    assert again["scored_ref_ids"] == ["ref-1"]


def test_a_fill_without_a_playbook_rule_is_a_lesson_and_does_not_move_a_fraction():
    rules = json_copy(DEFAULT_RULES)
    regular = datetime(2026, 12, 3, 10, 0, tzinfo=ET)
    buy = _fill("spy", symbol="SPY", side="buy", rule=None, fill_price=730.8, filled_at="2026-11-30T15:12:41Z")
    updated = review_recorded_fills(rules, [buy], {"SPY": 736.0}, {"SPY": regular}, regular)
    assert updated["fractions"] == rules["fractions"]
    assert updated["scored_ref_ids"] == ["spy"]
    assert "No shared trim fraction moves" in updated["gaps"][-1]["gap"]


def test_a_price_from_before_the_fill_does_not_count():
    rules = json_copy(DEFAULT_RULES)
    earlier = datetime(2026, 11, 20, 10, 0, tzinfo=ET)
    fill = _fill("ref-2", filled_at="2026-11-20T17:29:35Z")
    updated = review_recorded_fills(rules, [fill], {"NBIS": 70.0}, {"NBIS": earlier}, earlier)
    assert updated["fractions"]["trim_thesis_fails"] == 0.5
    assert updated.get("scored_ref_ids", []) == []
