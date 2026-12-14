"""Daily run: screen -> analyze watchlist + discoveries -> persist -> alerts on material change -> portfolio risk
proposals -> markdown brief. Never places orders."""
from __future__ import annotations

import hashlib
import json
import logging
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from .config import DEFAULT_WATCHLIST, Settings
from .connectors.market import SnapshotMarketConnector
from .connectors.sec_edgar import SecEdgar
from .connectors.usaspending import UsaSpending
from .db import Store
from .discovery import enrich_and_filter, screen_universe
from .http import CachedHttp
from .models import CompanyReport, Status
from .pipeline import Sources, analyze_universe, load_research
from .portfolio_risk import assess
from .price_trend import render_trend, update_from_market

log = logging.getLogger(__name__)


def make_executor(settings: Settings):
    if settings.openai_api_key and settings.llm_model:
        from .llm import LlmExecutor
        return LlmExecutor(settings.openai_api_key, settings.llm_model)
    return None


def state_hash(r: CompanyReport) -> str:
    basis = {"status": r.status.value, "iyes": r.tally.independent_yes // 5, "vetoes": sorted(v.code for v in r.vetoes),
             "gate": r.tally.passes_gate, "bull2x": r.valuation.bull_meets_double}
    return hashlib.sha1(json.dumps(basis, sort_keys=True).encode()).hexdigest()[:16]


SOURCED = ("research-agent", "sec-edgar-fts", "usaspending")


def compact(r: CompanyReport) -> dict:
    """Small per-ticker state committed to the repo so diffs and alert dedupe survive fresh automation VMs."""
    return {"status": r.status.value, "vetoes": sorted(v.code for v in r.vetoes), "iyes": r.tally.independent_yes,
            "evidence": sorted(e.id for e in r.evidence if e.provider.startswith(SOURCED)), "as_of": r.as_of.isoformat()}


def diff(prev: dict | None, cur: CompanyReport) -> list[tuple[str, str]]:
    if prev is None:
        return [("new", f"{cur.ticker} first analyzed: {cur.status.value}")]
    out = []
    if prev["status"] != cur.status.value:
        out.append(("status", f"{cur.ticker} status {prev['status']} -> {cur.status.value}"))
    codes = {v.code for v in cur.vetoes}
    new_v, gone_v = codes - set(prev["vetoes"]), set(prev["vetoes"]) - codes
    if new_v:
        out.append(("veto", f"{cur.ticker} new risk flags: {', '.join(sorted(new_v))}"))
    if gone_v:
        out.append(("veto_cleared", f"{cur.ticker} cleared: {', '.join(sorted(gone_v))}"))
    if abs(cur.tally.independent_yes - prev["iyes"]) >= 5:
        out.append(("score", f"{cur.ticker} independent YES {prev['iyes']} -> {cur.tally.independent_yes}"))
    old_ev = set(prev["evidence"])
    fresh = [e for e in cur.evidence if e.id not in old_ev and e.provider.startswith(SOURCED)]
    if fresh:
        out.append(("evidence", f"{cur.ticker} {len(fresh)} new sourced items, e.g. {fresh[0].claim[:120]}"))
    return out


def _load_json(p: Path, default):
    return json.loads(p.read_text()) if p.exists() else default


def run_daily(settings: Settings, watchlist: list[str] | None = None, discoveries: int = 20, screen_limit: int = 40,
              now: datetime | None = None, offline: bool = False) -> dict:
    now = now or datetime.now(timezone.utc)
    watchlist = [t.upper() for t in (watchlist or DEFAULT_WATCHLIST)]
    run_id = f"daily-{now:%Y%m%dT%H%M%SZ}"
    store = Store(settings.db_path)
    http = CachedHttp(settings.cache_dir, settings.sec_user_agent, offline=offline)
    sec, usa = SecEdgar(http), UsaSpending(http)
    market = SnapshotMarketConnector(settings.snapshot_dir)
    trend = update_from_market(settings, market, now)
    findings, events = load_research(settings, now)
    src = Sources(settings, sec, usa, market, findings, events)

    screen_meta: dict[str, dict] = {}
    try:
        rows = enrich_and_filter(sec, screen_universe(sec, now.date()), limit=screen_limit)
        for r in rows:
            screen_meta[r.ticker] = {"period": r.period, "revenue_q": r.revenue_q, "growth_yoy": round(r.growth_yoy, 4),
                                     "acceleration": r.acceleration, "fundamental_score": r.fundamental_score,
                                     "sic": r.sic, "sic_description": r.sic_description, "sources": r.sources[:4]}
    except Exception as exc:  # noqa: BLE001
        log.error("discovery screen failed: %s", exc)
    holdings = [h["symbol"].upper() for h in (market.positions or {}).get("positions", {}).get("holdings", [])
                if float(h["quantity"]) * float(h["price"]) >= 1.0]
    held_equities = [t for t in holdings if t not in watchlist and sec.cik_for(t)]
    candidates = [t for t in screen_meta if t not in watchlist and t not in held_equities]
    need_snapshot = [t for t in candidates if market.get(t) is None]
    analyzed = watchlist + held_equities + [t for t in candidates if market.get(t) is not None]
    store.start_run(run_id, now.isoformat(), now.isoformat(), "daily", len(analyzed))
    reports = analyze_universe(analyzed, now, src, discovery_meta=screen_meta, run_id=run_id, executor=make_executor(settings))

    sdir = settings.data_dir / "state"
    sdir.mkdir(parents=True, exist_ok=True)
    last = _load_json(sdir / "last_reports.json", {})
    keys: list[str] = _load_json(sdir / "alert_keys.json", [])
    seen = set(keys)
    alerts = []
    for r in reports:
        h = state_hash(r)
        store.save_report(r, h)
        for kind, msg in diff(last.get(r.ticker), r):
            key = hashlib.sha1(f"{r.ticker}|{kind}|{h}|{msg if kind == 'evidence' else ''}".encode()).hexdigest()
            store.add_alert(key, run_id, r.ticker, now.isoformat(), kind, msg)
            if key not in seen:
                seen.add(key)
                keys.append(key)
                alerts.append({"ticker": r.ticker, "kind": kind, "message": msg})
        last[r.ticker] = compact(r)
    for alert in trend["alerts"]:
        key = hashlib.sha1(alert["message"].encode()).hexdigest()
        store.add_alert(key, run_id, alert["ticker"], now.isoformat(), alert["kind"], alert["message"])
        if key not in seen:
            seen.add(key)
            keys.append(key)
            alerts.append(alert)
    (sdir / "last_reports.json").write_text(json.dumps(last, indent=1, sort_keys=True))
    (sdir / "alert_keys.json").write_text(json.dumps(keys[-5000:]))

    by_t = {r.ticker: r for r in reports}
    disc = sorted([r for r in reports if r.ticker in candidates], key=lambda r: r.discovery_score or 0, reverse=True)[:discoveries]
    risk, proposals = None, []
    if market.positions:
        from .execution import AutotradeConfig
        cfg = AutotradeConfig.load()
        from .conversion import active_proposals, annotate_holdings, load_conversion
        conversion = load_conversion()
        if conversion:
            annotate_holdings(market.positions, conversion)
        risk = assess(market.positions, by_t, core_symbol=cfg.reinvest_symbol)
        proposals = active_proposals(risk, by_t, hedge_symbol=cfg.hedge_symbol, reinvest_symbol=cfg.reinvest_symbol,
                                     max_order_usd=cfg.max_order_usd, conversion=conversion)
        store.save_proposals(run_id, now.isoformat(), proposals)
        (sdir / "latest_proposals.json").write_text(json.dumps({"run_id": run_id, "created_at": now.isoformat(),
                                                                "proposals": proposals}, indent=1, default=str))
    from .feedback import update_feedback
    feedback = update_feedback(settings, reports, risk, now) if risk else None
    store.finish_run(run_id, datetime.now(timezone.utc).isoformat(),
                     f"{len(reports)} analyzed; {len(need_snapshot)} discoveries need a market snapshot")
    brief = write_brief(settings, run_id, now, [by_t[t] for t in watchlist if t in by_t], disc, alerts, risk, proposals,
                        need_snapshot, holdings_reports=[by_t[t] for t in held_equities if t in by_t],
                        trend_text=render_trend(trend["rows"], now), feedback=feedback)
    return {"run_id": run_id, "reports": reports, "watchlist": watchlist, "discoveries": disc, "alerts": alerts,
            "holdings": held_equities,
            "risk": risk, "proposals": proposals, "need_snapshot": need_snapshot, "brief": brief}


def _row(r: CompanyReport) -> str:
    v = r.valuation
    up = next((s.upside_pct for s in v.scenarios if s.name == "bull"), None)
    vetoes = ", ".join(x.code for x in r.vetoes if x.severity == "critical") or "-"
    return (f"| {r.ticker} | {r.status.value} | {r.price if r.price is not None else 'n/a'} | {r.tally.independent_yes}/{r.tally.yes}/{r.tally.no}/{r.tally.unknown} | "
            f"{r.discovery_score if r.discovery_score is not None else 'n/a'} | {f'{v.ev_revenue:.2f}x' if v.ev_revenue else 'n/a'} | "
            f"{f'{up:+.0%}' if up is not None else 'n/a'} | {vetoes} |")


def write_brief(settings: Settings, run_id: str, now: datetime, watch: list[CompanyReport], disc: list[CompanyReport],
                alerts: list[dict], risk: dict | None, proposals: list[dict], need_snapshot: list[str],
                holdings_reports: list[CompanyReport] | None = None, trend_text: str | None = None,
                feedback: dict | None = None) -> Path:
    et = now.astimezone(ZoneInfo(settings.timezone))
    out_dir = settings.reports_dir / "briefs"
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / f"{et:%Y-%m-%d}.md"
    hdr = "| Ticker | Status | Price | Indep YES / YES / NO / UNK | Discovery | EV/Rev | Bull case | Critical vetoes |\n|---|---|---|---|---|---|---|---|"
    lines = [f"# Silent Stocks daily brief — {et:%Y-%m-%d %H:%M %Z}", "",
             f"Run `{run_id}`. Orders, if any, are placed only by the guarded executor; see data/orders and data/executions.",
             "Vote counts are an evidence threshold, not a probability. 80/100 is not an 80% chance of doubling.", ""]
    q = [r for r in watch + disc if r.status == Status.QUALIFIED]
    lines += ["## Qualified", ""] + ([f"- **{r.ticker}** {r.tally.independent_yes}/100 independent YES" for r in q] or ["- None today."]) + [""]
    lines += ["## Watchlist", "", hdr] + [_row(r) for r in watch] + [""]
    if holdings_reports:
        lines += ["## Holdings (SEC filers)", "", hdr] + [_row(r) for r in holdings_reports] + [""]
    lines += [f"## Top {len(disc)} discoveries", "", hdr] + [_row(r) for r in disc] + [""]
    if need_snapshot:
        lines += [f"Screened but no market snapshot (run the MCP refresh): {', '.join(need_snapshot)}", ""]
    if trend_text:
        body = "\n".join(trend_text.splitlines()[2:]).strip()
        lines += ["## Tracked companies", "", body, ""]
    lines += ["## Alerts (new since last run)", ""] + ([f"- [{a['kind']}] {a['message']}" for a in alerts] or ["- None."]) + [""]
    if risk:
        lines += ["## Portfolio risk", "",
                  f"- Total ${risk['total_value']:,.2f}; cash ${risk['cash']:,.2f}; beta {risk['portfolio_beta']:.2f}; "
                  f"vol {risk['portfolio_vol']:.0%}; effective positions {risk['effective_positions']:.1f}",
                  f"- Method: {risk['method']}", ""] + [f"- **{f['symbol']}** {f['flag']}: {f['detail']}" for f in risk["flags"]] + [""]
        rules_path = settings.data_dir / "state" / "playbook_rules.json"
        if rules_path.exists():
            rules = json.loads(rules_path.read_text())
            gaps = rules.get("gaps") or []
            if gaps:
                lines += ["## Playbook gaps", ""] + [f"- {g['gap']}" for g in gaps[-3:]] + [""]
        if feedback:
            lines += ["## SAT feedback loop", ""]
            lines += [f"- {n}" for n in feedback.get("notes") or []]
            top = [p for p in (risk.get("correlation_pairs") or []) if abs(p["corr"]) >= 0.5][:8]
            if top:
                lines.append("- Strongest monthly correlations: " + ", ".join(
                    f"{p['a']}-{p['b']} {p['corr']:+.2f}" for p in top))
            lines.append("")
        lines += ["## Proposed actions (executed only if the guarded executor is armed)", ""]
        for p in proposals:
            amt = f"{p['quantity']} sh (~${p['est_value']:,.2f})" if "quantity" in p else (f"${p['dollar_amount']:,.2f}" if "dollar_amount" in p else "")
            lines.append(f"- `{p['status'].split(' ')[0]}` {p['side'].upper()} {p['symbol']} {amt}: {p['rationale']}")
        lines.append("")
    path.write_text("\n".join(lines))
    (out_dir / f"{et:%Y-%m-%d}.json").write_text(json.dumps(
        {"run_id": run_id, "alerts": alerts, "proposals": proposals, "need_snapshot": need_snapshot,
         "holdings": [r.model_dump(mode="json", include={"ticker", "status", "tally", "vetoes"}) for r in holdings_reports or []],
         "watchlist": [r.model_dump(mode="json", include={"ticker", "status", "tally", "vetoes", "discovery_score"}) for r in watch],
         "discoveries": [r.model_dump(mode="json", include={"ticker", "status", "tally", "vetoes", "discovery_score"}) for r in disc]},
        indent=2, default=str))
    return path
