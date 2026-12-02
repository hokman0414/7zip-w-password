"""Parse a trading request into sized orders.

The steps follow the day-trader skill (scanner, exit, budget, risk, broker) and
pstack potato mode: one playbook, copied as steps, then the next request reads
what the last fills did. This module never sends an order. A sell that only
reduces shares already held is an exit. An entry still has to pass the daily
plan.
"""
from __future__ import annotations

import json
import re
from datetime import datetime
from zoneinfo import ZoneInfo

from .config import Settings
from .execution import AutotradeConfig

ET = ZoneInfo("America/New_York")

STOPWORDS = {
    "AI", "ALL", "AN", "AND", "AS", "AT", "BE", "BY", "DO", "ET", "FOR", "FROM", "HEAVY",
    "HIGH", "I", "IF", "IN", "IS", "IT", "MY", "OF", "ON", "OR", "PM", "RISK", "THE",
    "TO", "US", "USE", "WE",
}
TICKER = re.compile(r"\b([A-Z]{1,5}(?:\.[A-Z])?)\b")
VERBS = ("exit", "trim", "review", "buy")

DEFAULT_RULES = {
    "fractions": {"exit": 1.0, "trim_thesis_fails": 0.5, "trim_thesis_holds": 0.25, "review": 0.0},
    "step": 0.25,
    "move_threshold": 0.05,
    "gaps": [{
        "as_of": "2026-11-21",
        "source": "2026-11-20 fills",
        "gap": (
            "The BITU exit sold the whole position, which matches fraction 1.0. "
            "NBIS, CIFR and IREN were red-team failures and were cut in half, so a failed thesis now trims 0.5. "
            "DRAM had no company report and was also cut in half, so a named trim with no ACH or red-team result is unconfirmed and uses 0.5. "
            "A thesis that still stands trims 0.25. WDC, SNDK and WULF were not held. "
            "A later price move of 5% raises or cuts the failed-thesis fraction by 0.25."
        ),
    }],
}


def sat_index(reports) -> dict[str, dict]:
    out = {}
    for report in reports:
        techniques = getattr(report, "techniques", []) or []
        ach = next((t for t in techniques if t.technique == "Analysis of Competing Hypotheses"), None)
        red = next((t for t in techniques if t.technique == "Red Team Analysis"), None)
        out[report.ticker] = {
            "leading": (ach.details.get("leading") if ach else None),
            "red_team_survives": (red.details.get("survives") if red else None),
        }
    return out


def load_rules(settings: Settings) -> dict:
    path = settings.data_dir / "state" / "playbook_rules.json"
    if not path.exists():
        return json.loads(json.dumps(DEFAULT_RULES))
    return json.loads(path.read_text())


def save_rules(settings: Settings, rules: dict) -> None:
    path = settings.data_dir / "state" / "playbook_rules.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(rules, indent=2))


def _verb(segment: str) -> str | None:
    low = segment.lower()
    for verb in VERBS:
        if re.search(rf"\b{verb}\b", low):
            return verb
    return None


def parse_request(text: str) -> list[dict]:
    """Symbols inherit the verb in their own line. Exit wins over trim, trim over review."""
    intents = []
    seen = set()
    for segment in re.split(r"[\n;]+", text):
        verb = _verb(segment)
        if not verb:
            continue
        theme = " ".join(segment.split())
        for symbol in TICKER.findall(segment):
            if symbol in STOPWORDS or (symbol, verb) in seen:
                continue
            seen.add((symbol, verb))
            intents.append({"symbol": symbol, "verb": verb, "theme": theme})
    return intents


def _fraction(verb: str, sat: dict, rules: dict) -> tuple[float, str]:
    fractions = rules["fractions"]
    if verb == "exit":
        return fractions["exit"], "exit"
    if verb == "review":
        return fractions["review"], "review"
    if verb != "trim":
        return 0.0, verb
    has_report = sat.get("leading") is not None or sat.get("red_team_survives") is not None
    fails = (
        not has_report
        or sat.get("red_team_survives") is False
        or sat.get("leading") in ("H3", "H4")
        or sat.get("leveraged")
    )
    key = "trim_thesis_fails" if fails else "trim_thesis_holds"
    return fractions[key], key


def _rationale(verb: str, rule: str, fraction: float, sat: dict, theme: str) -> str:
    note = ""
    if rule == "trim_thesis_fails" and sat.get("leading") is None and sat.get("red_team_survives") is None and not sat.get("leveraged"):
        note = " No structured report, so the thesis is unconfirmed."
    return f"{verb} via {rule} at fraction {fraction:.2f}.{note} {theme}".strip()


def _qty(available: float, fraction: float, price: float, max_usd: float) -> float:
    qty = min(available * fraction, max_usd / price if price else 0.0)
    return float(f"{max(qty, 0.0):.6f}")


def size_request(intents: list[dict], holdings: list[dict], sat: dict[str, dict], rules: dict,
                 limits: AutotradeConfig | None = None) -> dict:
    """Turn parsed intents into orders. Missing names and dust sizes are notes, not orders."""
    cfg = limits or AutotradeConfig(max_order_usd=400, min_order_usd=5, max_orders_per_day=6)
    held = {h["symbol"]: h for h in holdings}
    orders, notes = [], []
    for intent in intents:
        symbol, verb = intent["symbol"], intent["verb"]
        holding = held.get(symbol)
        if not holding or float(holding.get("available") or 0) <= 0:
            notes.append(f"{symbol} {verb}: not held")
            continue
        price = float(holding["price"])
        info = dict(sat.get(symbol) or {})
        if holding.get("asset_type") == "leveraged_etf":
            info["leveraged"] = True
        fraction, rule = _fraction(verb, info, rules)
        if fraction <= 0:
            notes.append(f"{symbol} {verb}: review only, no order")
            continue
        qty = _qty(float(holding["available"]), fraction, price, cfg.max_order_usd)
        usd = qty * price
        if usd < cfg.min_order_usd:
            notes.append(f"{symbol} {verb}: ${usd:.2f} is under the ${cfg.min_order_usd:.0f} minimum")
            continue
        if len(orders) >= cfg.max_orders_per_day:
            notes.append(f"{symbol} {verb}: daily order cap reached")
            continue
        orders.append({
            "symbol": symbol, "side": "sell" if verb in ("exit", "trim") else verb,
            "kind": "risk_trim", "verb": verb, "rule": rule, "fraction": fraction,
            "quantity": f"{qty:.6f}", "est_usd": round(usd, 2), "ref_price": price,
            "rationale": _rationale(verb, rule, fraction, info, intent.get("theme", "")),
        })
    return {"orders": orders, "notes": notes}


def _median(values: list[float]) -> float:
    ordered = sorted(values)
    mid = len(ordered) // 2
    if len(ordered) % 2:
        return ordered[mid]
    return (ordered[mid - 1] + ordered[mid]) / 2


def learn_from_fills(rules: dict, fills: list[dict], prices_now: dict[str, float], now: datetime) -> dict:
    """Move one trim fraction from the median move of that setup. One name cannot swing the shared rule. Exit stays 1."""
    updated = json.loads(json.dumps(rules))
    step = float(updated.get("step", 0.25))
    threshold = float(updated.get("move_threshold", 0.05))
    grouped: dict[str, list[tuple[str, float]]] = {}
    for fill in fills:
        if fill.get("side") != "sell" or fill.get("verb") == "exit":
            continue
        rule = fill.get("rule")
        if rule not in updated["fractions"] or rule == "exit":
            continue
        price = prices_now.get(fill["symbol"])
        entry = float(fill.get("fill_price") or 0)
        if not price or entry <= 0:
            continue
        grouped.setdefault(rule, []).append((fill["symbol"], (price - entry) / entry))
    for rule, rows in grouped.items():
        median = _median([move for _, move in rows])
        before = updated["fractions"][rule]
        detail = ", ".join(f"{symbol} {move:+.1%}" for symbol, move in rows)
        if median <= -threshold:
            updated["fractions"][rule] = min(1.0, round(before + step, 2))
            direction = "fell"
        elif median >= threshold:
            updated["fractions"][rule] = max(step, round(before - step, 2))
            direction = "rose"
        else:
            updated.setdefault("gaps", []).append({
                "as_of": now.date().isoformat(),
                "source": rule,
                "gap": (
                    f"{rule} median move {median:+.1%} ({detail}). "
                    f"That is inside 5%, so the fraction stays {before:.2f}."
                ),
            })
            continue
        after = updated["fractions"][rule]
        updated.setdefault("gaps", []).append({
            "as_of": now.date().isoformat(),
            "source": rule,
            "gap": (
                f"{rule} median {direction} {median:+.1%} ({detail}). "
                f"Fraction {before:.2f} -> {after:.2f}."
            ),
        })
    return updated


def regular_session(ts: datetime) -> bool:
    """A regular-session print is 09:30–16:00 America/New_York on a weekday."""
    et = ts.astimezone(ET)
    if et.weekday() >= 5:
        return False
    minute = et.hour * 60 + et.minute
    return 9 * 60 + 30 <= minute <= 16 * 60


def _stamp(raw) -> datetime | None:
    if not raw:
        return None
    return datetime.fromisoformat(str(raw).replace("Z", "+00:00"))


def review_recorded_fills(
    rules: dict,
    fills: list[dict],
    prices: dict[str, float],
    price_times: dict[str, datetime],
    now: datetime,
) -> dict:
    """Score each placed fill once, against a later regular-session price.

    A print outside 09:30–16:00 ET is a note and leaves the fill unscored, so
    the next regular snapshot can still teach. A sell that carries a playbook
    rule other than exit moves that shared fraction through learn_from_fills.
    A buy, an exit, and a fill with no rule are written as a lesson and do not
    move a fraction. The lesson does not create an order.
    """
    updated = json.loads(json.dumps(rules))
    scored = set(updated.get("scored_ref_ids") or [])
    already = " ".join(g.get("gap", "") for g in updated.get("gaps", []))
    ready: list[dict] = []
    notes: list[str] = []
    for fill in fills:
        ref = fill.get("ref_id")
        if not ref or ref in scored or fill.get("status") != "placed":
            continue
        symbol = fill.get("symbol")
        entry = float(fill.get("fill_price") or 0)
        price = prices.get(symbol) if symbol else None
        when = price_times.get(symbol) if symbol else None
        filled = _stamp(fill.get("filled_at") or fill.get("recorded_at"))
        if not price or entry <= 0 or when is None or filled is None or when <= filled:
            continue
        move = (float(price) - entry) / entry
        if not regular_session(when):
            if ref not in already:
                notes.append(
                    f"{symbol} {ref} {fill.get('side')} at {entry:.6g} vs later print {float(price):.6g} ({move:+.1%}). "
                    "That print is outside the regular session, so the lesson waits."
                )
            continue
        rule = fill.get("rule")
        if fill.get("side") == "sell" and rule in updated["fractions"] and rule != "exit":
            ready.append(fill)
        else:
            notes.append(
                f"{symbol} {fill.get('side')} at {entry:.6g} vs regular price {float(price):.6g} ({move:+.1%}). "
                "No shared trim fraction moves."
            )
        scored.add(ref)
    if ready:
        updated = learn_from_fills(updated, ready, prices, now)
    if notes:
        updated.setdefault("gaps", []).extend(
            {"as_of": now.date().isoformat(), "source": "historic fill", "gap": note} for note in notes
        )
    updated["scored_ref_ids"] = sorted(scored)
    return updated


def review_history(settings: Settings, now: datetime) -> dict:
    """Read recorded fills and the newest snapshot, then save the lesson."""
    from .refresh import latest_portfolio_doc

    rules = load_rules(settings)
    doc, path = latest_portfolio_doc(settings)
    if doc is None or path is None:
        return rules
    prices = {
        h["symbol"]: float(h["price"])
        for h in doc.get("positions", {}).get("holdings", [])
        if h.get("symbol") and h.get("price")
    }
    captured = _stamp(doc.get("captured_at"))
    price_times: dict[str, datetime] = {}
    market_path = path.parent / "market.json"
    if market_path.exists():
        market = json.loads(market_path.read_text())
        for symbol, sec in (market.get("securities") or {}).items():
            stamped = _stamp(sec.get("price_time"))
            if stamped:
                price_times[symbol] = stamped
    if captured:
        for symbol in prices:
            price_times.setdefault(symbol, captured)
    fills: list[dict] = []
    folder = settings.data_dir / "executions"
    if folder.exists():
        for file in sorted(folder.glob("*.json")):
            fills.extend(json.loads(file.read_text()))
    updated = review_recorded_fills(rules, fills, prices, price_times, now)
    save_rules(settings, updated)
    return updated
