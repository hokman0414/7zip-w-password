"""Operator-directed ETF sleeve.

The live file can pause the sleeve. While it is paused, this module does not propose orders.
A paused policy is the five-fund mix: VTI 35%, VXUS 20%, SCHD 15%, AVUV 15%, and SGOV 15%.
Sells stay off unless the file sets ``sells`` true. Symbols in ``do_not_buy`` are never bought.
"""
from __future__ import annotations

import json
from pathlib import Path

from .config import ROOT

KIND = "etf_conversion"


def load_conversion(path: Path | None = None) -> dict | None:
    path = path or ROOT / "config" / "etf_conversion.json"
    if not path.exists():
        return None
    raw = json.loads(path.read_text())
    if not raw.get("enabled"):
        return None
    weights = [float(t["weight"]) for t in raw["targets"]]
    expected = 1.0 if raw.get("require_approval") else 0.85
    if abs(sum(weights) - expected) > 1e-9:
        raise ValueError(f"ETF conversion targets sum to {sum(weights):.2%}, not {expected:.0%}")
    return raw


def target_symbols(path: Path | None = None) -> list[str]:
    conv = load_conversion(path)
    if not conv:
        return []
    return [t["symbol"] for t in conv["targets"]]


def annotate_holdings(snapshot: dict, conversion: dict) -> None:
    """Tag sleeve funds so the 20% fund cap applies the day after they are bought."""
    tags = {t["symbol"]: t.get("asset_type") for t in conversion["targets"]}
    for holding in snapshot["positions"]["holdings"]:
        tag = tags.get(holding["symbol"])
        if tag:
            holding["asset_type"] = tag


def conversion_proposals(risk: dict, conversion: dict, max_order_usd: float) -> list[dict]:
    total = float(risk["total_value"])
    targets = conversion["targets"]
    target_by_symbol = {t["symbol"]: t for t in targets}
    held = {h.symbol: h for h in risk["holdings"]}
    min_usd = 5.0
    sells: list[dict] = []
    if conversion.get("sells", True):
        sells.extend(_conversion_sells(risk, conversion, target_by_symbol, total, min_usd))

    buys: list[dict] = []
    if not conversion.get("buys", True):
        return sells
    banned = {str(s).upper() for s in conversion.get("do_not_buy", [])}
    for target in targets:
        if str(target["symbol"]).upper() in banned:
            continue
        holding = held.get(target["symbol"])
        value = holding.value if holding else 0.0
        room = float(target["weight"]) * total - value
        amt = min(room, max_order_usd)
        if amt < min_usd:
            continue
        proposal = {"symbol": target["symbol"], "side": "buy", "dollar_amount": round(amt, 2),
                    "room_usd": round(room, 2), "order_type": "market", "kind": KIND,
                    "rationale": (f"ETF sleeve: buy {target['symbol']} toward {float(target['weight']):.0%} "
                                  f"(${room:,.0f} of room; this order is capped at ${max_order_usd:,.0f})")}
        if holding is not None:
            proposal["ref_price"] = holding.price
        buys.append(proposal)
    return sells + buys


def _conversion_sells(risk: dict, conversion: dict, target_by_symbol: dict, total: float, min_usd: float) -> list[dict]:
    keep = set(conversion["keep"])
    sells: list[dict] = []
    for holding in risk["holdings"]:
        if holding.symbol in keep or holding.value < min_usd:
            continue
        if holding.symbol in target_by_symbol:
            target_usd = float(target_by_symbol[holding.symbol]["weight"]) * total
            excess = holding.value - target_usd
            if excess < min_usd:
                continue
            qty = min(excess / holding.price, holding.available if holding.available is not None else holding.quantity)
            if qty * holding.price < min_usd:
                continue
            rationale = (f"ETF sleeve {holding.symbol} is above its {float(target_by_symbol[holding.symbol]['weight']):.0%} target; "
                         f"sell the excess")
        else:
            qty = holding.available if holding.available is not None else holding.quantity
            if qty * holding.price < min_usd:
                continue
            rationale = "85% ETF conversion: sell this holding"
        sells.append({"symbol": holding.symbol, "side": "sell", "quantity": qty, "est_value": round(qty * holding.price, 2),
                      "order_type": "market", "kind": KIND, "rationale": rationale, "ref_price": holding.price})
    sells.sort(key=lambda p: p["est_value"], reverse=True)
    return sells


def active_proposals(risk: dict, reports, *, hedge_symbol: str, reinvest_symbol: str | None,
                     max_order_usd: float, conversion: dict | None) -> list[dict]:
    from .portfolio_risk import propose

    base = propose(risk, reports, hedge_symbol=hedge_symbol, reinvest_symbol=reinvest_symbol, max_order_usd=max_order_usd)
    if not conversion:
        return base
    keep = set(conversion["keep"])
    kept_trims = [p for p in base if p.get("kind") == "risk_trim" and p.get("symbol") in keep]
    notes = [p for p in base if p.get("side") == "none"]
    return conversion_proposals(risk, conversion, max_order_usd) + kept_trims + notes
