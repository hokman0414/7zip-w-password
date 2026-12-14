"""Portfolio risk assessment and risk-reducing trade PROPOSALS.

This module never places orders. Each proposal carries the exact parameters a human (or an MCP session acting on a
human's explicit approval) would pass to Robinhood `review_equity_order` first, then `place_equity_order`.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from math import log, sqrt

import numpy as np

from .models import CompanyReport, Status

APPROVAL = "PROPOSED — requires human approval; not submitted"


@dataclass
class RiskLimits:
    max_position_weight: float = 0.10
    trim_to_weight: float = 0.08
    max_fund_weight: float = 0.20
    fund_trim_to_weight: float = 0.18
    # The configured core fund only. Buys stop at core_target_weight and a trim waits
    # until core_max_weight, so a small rally does not sell the shares back. Other
    # funds keep the 20% cap. max_order_usd is the largest single order a proposal may
    # instruct; the planner applies the same cap again.
    core_max_weight: float = 0.40
    core_target_weight: float = 0.35
    max_order_usd: float = 400.0
    max_leveraged_etf_weight: float = 0.03
    high_vol_threshold: float = 0.80
    max_high_vol_weight: float = 0.04
    vetoed_max_weight: float = 0.01
    target_beta: float = 1.0
    beta_tolerance: float = 0.15
    cash_reserve: float = 0.05
    max_new_position_weight: float = 0.04
    min_trade_usd: float = 5.0
    dust_usd: float = 1.0


@dataclass
class Holding:
    symbol: str
    quantity: float
    price: float
    monthly_closes: list[float]
    asset_type: str | None = None
    leverage: float | None = None
    available: float | None = None
    value: float = 0.0
    weight: float = 0.0
    vol: float | None = None
    beta: float | None = None
    report_status: str | None = None
    critical_vetoes: list[str] = field(default_factory=list)
    review_vetoes: list[str] = field(default_factory=list)


def _rets(closes: list[float], price: float) -> list[float]:
    s = [c for c in closes if c and c > 0] + [price]
    return [log(b / a) for a, b in zip(s, s[1:])]


def _beta(r: list[float], m: list[float]) -> float | None:
    n = min(len(r), len(m))
    if n < 6:
        return None
    a, b = np.array(r[-n:]), np.array(m[-n:])
    var = float(np.var(b, ddof=1))
    if var <= 0:
        return None
    raw = float(np.cov(a, b, ddof=1)[0, 1] / var)
    # Blume shrinkage toward 1: 12 monthly observations give very noisy raw betas.
    return 0.67 * raw + 0.33


FUND_TYPES = {"commodity_etf", "country_etf", "index_etf", "treasury_etf"}
# Only vetoes derived from the company's own filings/listing/research justify selling a holding. Data-availability
# vetoes (missing fundamentals for ETFs or foreign filers, stale data) are not evidence about the security.
ACTIONABLE_VETOES = {"GOING_CONCERN", "CASH_RUNWAY", "SEVERE_DILUTION", "NEGATIVE_EQUITY", "LISTING_NONCOMPLIANT",
                     "SUB_DOLLAR", "RESTATEMENT", "CRITICAL_RESEARCH_RISK"}


def _limit(h: "Holding", lim: "RiskLimits", core_symbol: str | None = None) -> tuple[float, float]:
    if core_symbol and h.symbol == core_symbol:
        return lim.core_max_weight, lim.core_target_weight
    if h.asset_type in FUND_TYPES:
        return lim.max_fund_weight, lim.fund_trim_to_weight
    return lim.max_position_weight, lim.trim_to_weight


def assess(snapshot: dict, reports: dict[str, CompanyReport] | None = None, limits: RiskLimits | None = None,
           core_symbol: str | None = None) -> dict:
    lim = limits or RiskLimits()
    pos = snapshot["positions"]
    port = pos["portfolio"]
    bench = pos["benchmark"]
    m_rets = _rets(bench["monthly_closes"], bench["price"])
    total = float(port["total_value"])
    holdings: list[Holding] = []
    for h in pos["holdings"]:
        x = Holding(h["symbol"], float(h["quantity"]), float(h["price"]), list(h.get("monthly_closes") or []),
                    h.get("asset_type"), h.get("leverage"),
                    float(h["available"]) if h.get("available") is not None else None)
        x.value = x.quantity * x.price
        x.weight = x.value / total if total else 0.0
        r = _rets(x.monthly_closes, x.price)
        x.vol = float(np.std(r, ddof=1) * sqrt(12)) if len(r) >= 6 else None
        x.beta = _beta(r, m_rets)
        rep = (reports or {}).get(x.symbol)
        if rep:
            x.report_status = rep.status.value
            codes = [v.code for v in rep.vetoes if v.severity == "critical" and v.code in ACTIONABLE_VETOES]
            # Without filed revenue/cash-flow history (recent IPOs, foreign filers) share-count and runway metrics
            # can reflect preferred conversion or merger issuance, so they are surfaced for review, not traded on.
            if any(v.code == "MISSING_FUNDAMENTALS" for v in rep.vetoes):
                x.review_vetoes = codes
            else:
                x.critical_vetoes = codes
        holdings.append(x)
    live = [h for h in holdings if h.value >= lim.dust_usd]
    equity_w = sum(h.weight for h in live)
    known_beta = [h for h in live if h.beta is not None]
    beta_cov = sum(h.weight for h in known_beta)
    port_beta = sum(h.weight * h.beta for h in known_beta) / beta_cov * equity_w if beta_cov else None

    full = [h for h in live if len(_rets(h.monthly_closes, h.price)) >= 11]
    port_vol = None
    clusters: list[list[str]] = []
    correlation_pairs: list[dict] = []
    if len(full) >= 2:
        n = min(len(_rets(h.monthly_closes, h.price)) for h in full)
        R = np.array([_rets(h.monthly_closes, h.price)[-n:] for h in full])
        w = np.array([h.weight for h in full])
        cov = np.cov(R, ddof=1) * 12
        port_vol = float(sqrt(max(w @ cov @ w, 0.0)) / w.sum() * equity_w)
        corr = np.corrcoef(R)
        for i in range(len(full)):
            for j in range(i + 1, len(full)):
                c = float(corr[i, j])
                if not np.isfinite(c):
                    continue
                correlation_pairs.append({"a": full[i].symbol, "b": full[j].symbol, "corr": round(c, 3)})
        correlation_pairs.sort(key=lambda p: abs(p["corr"]), reverse=True)
        seen: set[int] = set()
        for i in range(len(full)):
            if i in seen:
                continue
            grp = [j for j in range(len(full)) if j != i and corr[i, j] > 0.75 and j not in seen]
            if grp:
                seen |= {i, *grp}
                clusters.append(sorted([full[i].symbol] + [full[j].symbol for j in grp]))
    hhi = sum(h.weight ** 2 for h in live)
    flags = []
    for h in live:
        cap, _ = _limit(h, lim, core_symbol)
        if h.weight > cap:
            flags.append({"symbol": h.symbol, "flag": "concentration", "detail": f"{h.weight:.1%} > {cap:.0%} {'fund' if h.asset_type in FUND_TYPES else 'single-name'} limit"})
        if h.leverage and h.leverage > 1:
            flags.append({"symbol": h.symbol, "flag": "leveraged_etf", "detail": f"{h.leverage:.0f}x daily-reset product: volatility decay over multi-month holds"})
        if h.vol and h.vol > lim.high_vol_threshold:
            flags.append({"symbol": h.symbol, "flag": "high_volatility", "detail": f"realized vol {h.vol:.0%} (monthly, annualized)"})
        if h.critical_vetoes:
            flags.append({"symbol": h.symbol, "flag": "research_veto", "detail": ", ".join(h.critical_vetoes)})
        if h.review_vetoes:
            flags.append({"symbol": h.symbol, "flag": "veto_needs_review",
                          "detail": f"{', '.join(h.review_vetoes)} with incomplete SEC fundamentals; not traded automatically"})
    for c in clusters:
        w = sum(h.weight for h in live if h.symbol in c)
        if w > 0.20:
            flags.append({"symbol": "+".join(c), "flag": "correlated_cluster", "detail": f"{w:.1%} in names with pairwise return correlation > 0.75"})
    if port_beta is not None and port_beta > lim.target_beta + lim.beta_tolerance:
        flags.append({"symbol": "PORTFOLIO", "flag": "high_beta", "detail": f"beta {port_beta:.2f} vs target {lim.target_beta:.2f}"})
    if float(port.get("cash") or 0) / total < lim.cash_reserve if total else False:
        flags.append({"symbol": "PORTFOLIO", "flag": "no_cash_reserve", "detail": f"cash {float(port.get('cash') or 0):.2f} < {lim.cash_reserve:.0%} reserve"})
    cash = float(port.get("cash") or 0)
    bp = port.get("buying_power")
    return {"total_value": total, "cash": cash, "cash_spendable": min(cash, float(bp)) if bp is not None else cash,
            "crypto_value": float(port.get("crypto_value") or 0),
            "holdings": holdings, "portfolio_beta": port_beta, "portfolio_vol": port_vol, "hhi": hhi,
            "effective_positions": 1 / hhi if hhi else None, "clusters": clusters,
            "correlation_pairs": correlation_pairs, "flags": flags,
            "account_type": pos.get("account_type"), "option_level": pos.get("option_level"),
            "method": ("monthly log returns, last 12 months vs SPY; betas Blume-adjusted (0.67*raw+0.33); "
                       "directly held crypto has no beta estimate and is excluded from beta; historical estimates, not forecasts")}


def _order(symbol: str, side: str, *, quantity: float | None = None, dollar_amount: float | None = None) -> dict:
    p = {"account_number": os.environ.get("ROBINHOOD_AGENTIC_ACCOUNT", "<set ROBINHOOD_AGENTIC_ACCOUNT>"),
         "symbol": symbol, "side": side, "type": "market", "time_in_force": "gfd", "market_hours": "regular_hours"}
    if quantity is not None:
        p["quantity"] = f"{quantity:.6f}"
    else:
        p["dollar_amount"] = f"{dollar_amount:.2f}"
    return p


# A buy needs this calibrated SAT posterior. ACH and the Monte Carlo rate are not probabilities.
CONFIDENCE_TO_BUY = 0.75
_ACTIVE_POLICY = {"implementation", "enforcement", "enacted", "funded"}
# Matches max_orders_per_day. The rest of the researched book stays for the next daily run.
_DAILY_STOCK_BUYS = 6


def _technique(r, name: str):
    for t in getattr(r, "techniques", []) or []:
        if getattr(t, "technique", None) == name:
            return t
    return None


def months_confidence(r) -> tuple[float | None, int]:
    """Calibrated chance the thesis is ahead over the coming months.

    The number exists only when political theory, economic theory, and strategic
    intel agree with the ACH compounder hypothesis and the red team. The count is
    how many of those five checks pass.
    """
    ach = _technique(r, "Analysis of Competing Hypotheses")
    red = _technique(r, "Red Team Analysis")
    cross = _technique(r, "Cross-Impact Analysis")
    bayes = _technique(r, "Bayesian Update")
    states = (getattr(cross, "details", None) or {}).get("driver_states") or {}
    dims = {getattr(d, "dimension", None): getattr(d, "assessment", None) for d in getattr(r, "stemple", []) or []}
    checks = [
        (getattr(ach, "details", None) or {}).get("leading") == "H1",
        (getattr(red, "details", None) or {}).get("survives") is True,
        states.get("policy_tailwind") == "favorable" or dims.get("political") == "supportive",
        states.get("demand_growth") == "favorable" and states.get("financing_risk") != "adverse",
        dims.get("military") == "supportive",
    ]
    posterior = None
    if bayes is not None and getattr(bayes, "applied", False):
        posterior = (getattr(bayes, "details", None) or {}).get("posterior")
    passed = sum(bool(c) for c in checks)
    if passed < len(checks) or not isinstance(posterior, (int, float)):
        return None, passed
    return float(posterior), passed


def _stemple_view(r) -> tuple[int, list[str], str, list]:
    dims = {getattr(d, "dimension", None): d for d in getattr(r, "stemple", []) or []}
    supportive = [k for k, d in dims.items() if k and getattr(d, "assessment", None) == "supportive"]
    political = dims.get("political")
    stance = getattr(political, "assessment", None) or "insufficient"
    chains = [c for c in getattr(r, "policy_chains", []) or []
              if getattr(c, "evidence_of_company_revenue", False) and getattr(c, "stage", "") in _ACTIVE_POLICY]
    score = len(supportive) + (1 if chains else 0) + (1 if len(chains) >= 2 else 0)
    return score, supportive, stance, chains


def _stemple_candidates(reports: dict, holdings: list, lim: RiskLimits) -> list:
    """Companies with a supportive STEMPLE read or a live policy linkage. Funds are excluded."""
    weights = {h.symbol: h.weight for h in holdings}
    funds = {h.symbol for h in holdings if getattr(h, "asset_type", None) in FUND_TYPES}
    found = []
    for r in reports.values():
        if r.ticker in funds or not getattr(r, "price", None):
            continue
        vetoes = getattr(r, "vetoes", []) or []
        if any(getattr(v, "code", None) in ACTIONABLE_VETOES | {"MATERIAL_WEAKNESS"} for v in vetoes):
            continue
        score, supportive, stance, chains = _stemple_view(r)
        if stance == "adverse" or not (supportive or chains):
            continue
        val = getattr(r, "valuation", None)
        if val is None or getattr(val, "revenue_ttm", None) is None:
            continue
        margin = getattr(val, "operating_margin", None)
        fcf = getattr(val, "fcf_ttm", None)
        growth = getattr(val, "revenue_growth_yoy", None) or 0.0
        ret = getattr(val, "return_12m", None)
        makes_money = margin is not None and margin > 0
        growing_cash = growth > 0 and fcf is not None and fcf > 0
        if not (makes_money or growing_cash):
            continue
        if ret is not None and ret >= 0.80:
            continue
        if weights.get(r.ticker, 0.0) >= lim.trim_to_weight:
            continue
        found.append((score, len(chains), growth, r))
    found.sort(key=lambda row: row[:3], reverse=True)
    return [row[3] for row in found[:_DAILY_STOCK_BUYS]]


def propose(risk: dict, reports: dict[str, CompanyReport] | None = None, limits: RiskLimits | None = None,
            hedge_symbol: str = "SH", reinvest_symbol: str | None = None,
            max_order_usd: float | None = None) -> list[dict]:
    lim = limits or RiskLimits()
    order_cap = lim.max_order_usd if max_order_usd is None else max_order_usd
    total = risk["total_value"]
    out: list[dict] = []
    proceeds = 0.0
    target_w: dict[str, float] = {}
    for h in risk["holdings"]:
        if h.value < lim.dust_usd:
            continue
        cap, trim_to = _limit(h, lim, reinvest_symbol)
        caps = [(trim_to, f"weight {h.weight:.1%} above {cap:.0%} {'fund' if h.asset_type in FUND_TYPES else 'single-name'} limit")] if h.weight > cap else []
        if h.leverage and h.leverage > 1 and h.weight > lim.max_leveraged_etf_weight:
            caps.append((lim.max_leveraged_etf_weight, f"{h.leverage:.0f}x leveraged ETF at {h.weight:.1%}; cap {lim.max_leveraged_etf_weight:.0%}"))
        if h.vol and h.vol > lim.high_vol_threshold and h.weight > lim.max_high_vol_weight:
            caps.append((lim.max_high_vol_weight, f"realized vol {h.vol:.0%} at {h.weight:.1%}; high-vol cap {lim.max_high_vol_weight:.0%}"))
        if h.critical_vetoes and h.weight > lim.vetoed_max_weight:
            caps.append((lim.vetoed_max_weight, f"research critical veto ({', '.join(h.critical_vetoes)}); cap {lim.vetoed_max_weight:.0%}"))
        if not caps:
            continue
        tw, _ = min(caps)
        sell_usd = (h.weight - tw) * total
        if sell_usd < lim.min_trade_usd:
            continue
        qty = min(round(sell_usd / h.price, 6), h.available if h.available is not None else h.quantity)
        if qty * h.price < lim.min_trade_usd:
            continue
        target_w[h.symbol] = tw
        proceeds += qty * h.price
        out.append({"symbol": h.symbol, "side": "sell", "quantity": qty, "est_value": round(qty * h.price, 2),
                    "order_type": "market", "from_weight": round(h.weight, 4), "to_weight": tw,
                    "rationale": "; ".join(r for _, r in caps), "kind": "risk_trim", "status": APPROVAL,
                    "review_equity_order": _order(h.symbol, "sell", quantity=qty)})

    beta_after = None
    if risk["portfolio_beta"] is not None:
        beta_after = risk["portfolio_beta"]
        for h in risk["holdings"]:
            if h.symbol in target_w and h.beta is not None:
                beta_after -= (h.weight - target_w[h.symbol]) * h.beta
    # Buys are funded only from cash already spendable in the snapshot; today's sale proceeds fund the next run.
    available = max(risk.get("cash_spendable", risk["cash"]) - lim.cash_reserve * total, 0.0)
    if beta_after is not None and beta_after > lim.target_beta + lim.beta_tolerance:
        need = (beta_after - lim.target_beta) * total
        hedge = min(need, available)
        if risk.get("option_level"):
            note = "options enabled: protective SPY puts are an alternative; not sized here"
        else:
            note = "account has no options level, so the hedge uses a -1x inverse S&P 500 ETF (daily reset; review weekly)"
        if hedge >= lim.min_trade_usd:
            out.append({"symbol": hedge_symbol, "side": "buy", "dollar_amount": round(hedge, 2), "order_type": "market",
                        "rationale": f"portfolio beta {beta_after:.2f} after trims vs target {lim.target_beta:.2f}; "
                                     f"${need:,.0f} short-beta needed, sized to available proceeds; {note}",
                        "kind": "hedge", "status": APPROVAL,
                        "review_equity_order": _order(hedge_symbol, "buy", dollar_amount=hedge)})
            available -= hedge
        else:
            out.append({"symbol": hedge_symbol, "side": "none", "rationale": f"beta {beta_after:.2f} above target but no spendable cash above the reserve yet; sale proceeds fund it next run",
                        "kind": "hedge_unfunded", "status": "INFORMATIONAL"})

    qualified = [r for r in (reports or {}).values() if r.status == Status.QUALIFIED and r.price]
    held = {h.symbol for h in risk["holdings"] if h.value >= lim.dust_usd}
    fresh = [r for r in qualified if r.ticker not in held]
    if not fresh:
        if qualified:
            rationale = "Qualified names are already held. No new research buy."
        else:
            scored = [r for r in (reports or {}).values() if getattr(getattr(r, "tally", None), "independent_yes", None) is not None]
            if scored:
                best = max(scored, key=lambda r: r.tally.independent_yes)
                gate = getattr(best.tally, "threshold", 80)
                ceiling = f" Best independent YES this run is {best.ticker} {best.tally.independent_yes}/100. The gate is {gate}."
            else:
                ceiling = ""
            rationale = ("No candidate passed the independent-evidence gate with bull case >= 2x and no critical veto; "
                         "no research buys." + ceiling)
        ranked = sorted(((months_confidence(r)[1], r.ticker) for r in (reports or {}).values()
                         if getattr(r, "price", None)), reverse=True)
        if ranked:
            rationale += f" SAT buy bar is {CONFIDENCE_TO_BUY:.0%}. Closest structured read is {ranked[0][1]} at {ranked[0][0]} of 5 checks."
        else:
            rationale += f" SAT buy bar is {CONFIDENCE_TO_BUY:.0%}."
        out.append({"symbol": "-", "side": "none", "kind": "no_buy", "rationale": rationale, "status": "INFORMATIONAL"})
        picks = [r for r in _stemple_candidates(reports or {}, risk["holdings"], lim)
                 if (months_confidence(r)[0] or 0.0) >= CONFIDENCE_TO_BUY]
        share = available / len(picks) if picks else 0.0
        for r in picks:
            room = (lim.trim_to_weight - next((h.weight for h in risk["holdings"] if h.symbol == r.ticker), 0.0)) * total
            amt = min(order_cap, share, room, available)
            if amt < lim.min_trade_usd:
                continue
            conf, _passed = months_confidence(r)
            out.append({"symbol": r.ticker, "side": "buy", "dollar_amount": round(amt, 2), "order_type": "market",
                        "ref_price": r.price,
                        "rationale": (f"SAT posterior {conf:.0%} over the coming months. Political, economic, "
                                      f"and strategic reads agree."),
                        "kind": "stock_buy", "status": APPROVAL,
                        "review_equity_order": _order(r.ticker, "buy", dollar_amount=amt)})
            available -= amt
    else:
        fresh = [r for r in fresh if (months_confidence(r)[0] or 0.0) >= CONFIDENCE_TO_BUY]
        per = min(lim.max_new_position_weight * total, available / max(len(fresh), 1))
        for r in sorted(fresh, key=lambda r: r.tally.independent_yes, reverse=True):
            if per < lim.min_trade_usd:
                continue
            conf, _passed = months_confidence(r)
            out.append({"symbol": r.ticker, "side": "buy", "dollar_amount": round(per, 2), "order_type": "market",
                        "ref_price": r.price,
                        "rationale": (f"QUALIFIED ({r.tally.independent_yes}/100 independent YES) and SAT posterior "
                                      f"{conf:.0%} over the coming months"),
                        "kind": "research_buy", "status": APPROVAL,
                        "review_equity_order": _order(r.ticker, "buy", dollar_amount=per)})
            available -= per
    if reinvest_symbol and not any(p.get("kind") == "stock_buy" for p in out) and available >= lim.min_trade_usd:
        core = next((h for h in risk["holdings"] if h.symbol == reinvest_symbol), None)
        room = lim.core_target_weight * total - (core.value if core else 0.0)
        amt = min(available, room)
        order_amt = min(amt, order_cap)
        if order_amt >= lim.min_trade_usd:
            out.append({"symbol": reinvest_symbol, "side": "buy", "dollar_amount": round(order_amt, 2),
                        "room_usd": round(amt, 2), "order_type": "market",
                        "rationale": f"idle cash above the {lim.cash_reserve:.0%} reserve goes to the core fund "
                                     f"(${amt:,.0f} of room up to {lim.core_target_weight:.0%}; "
                                     f"this order is capped at ${order_cap:,.0f}; trimmed only above {lim.core_max_weight:.0%})",
                        "kind": "core_reinvest", "status": APPROVAL,
                        "review_equity_order": _order(reinvest_symbol, "buy", dollar_amount=order_amt)})
    return out
