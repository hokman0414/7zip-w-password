---
name: silent-stocks-daily
description: Daily Silent Stocks run. Refreshes Robinhood market and portfolio snapshots through the Robinhood MCP, runs deep-research subagents, runs the 100-assignment pipeline and portfolio risk checks, then executes only guardrail-approved risk-reducing trades on the agentic Robinhood account. A named trading request uses the poteto-mode playbook first. Use for the scheduled weekday run or when asked to "run the daily stock checks".
---

# Silent Stocks daily run

A message that names a trade, a trim, an exit, a review, or fill feedback follows `.cursor/skills/poteto-mode/SKILL.md` and `silent-stocks parse-request` before this checklist. The steps below are the unattended weekday run.

Work from the repo root and run the steps in order. Use `.venv/bin/silent-stocks` if a venv exists; otherwise run
`python3 -m venv .venv && .venv/bin/pip install -q -e .` first. Times are America/New_York, and the schedule targets 09:45 ET on weekdays.

The weekday run is the planning cycle, in the wheel's order: Observe, Assess, Plan, Implement, Evaluate.

1. Observe — refresh the Robinhood snapshot, including monthly history.
2. Assess — research the due names, then run the 100-assignment daily pass.
3. Plan — `plan-orders`, after yesterday's fills have been scored.
4. Implement — review and place only the armed plan, sells first.
5. Evaluate — score each recorded fill once against a later regular-session price, and write the lesson the next morning reads.

The morning starts by finishing yesterday's Evaluate, so the lesson is already in the rules before today's Plan. The commit at the end is the record the next cycle reads. A lesson changes the size of the next named trim of that setup. It does not create an order, and it does not change `config/autotrade.json`.

## Hard rules
- Only call `place_equity_order` for orders listed in `orders` of today's `data/orders/<date>.json`. Use exactly
  the params and `ref_id` given there. Never invent, enlarge, re-size or repeat an order. Never trade options, crypto,
  or symbols outside the plan.
- Never edit `config/autotrade.json`, `silent_stocks/execution.py` or `silent_stocks/portfolio_risk.py` during a run
  to loosen limits.
- The words "do trade" are the yes for that run. Run the checklist straight through, with no pause between the snapshot, the plan, and the orders. Place every buy and every sell in `orders`. If `armed` is false only because `ROBINHOOD_AGENTIC_ACCOUNT` is unset, place `would_place_if_armed` with those params and `ref_id`s. Any other blocked reason means place nothing and report it. Do not ask for a second yes. Do not repeat a rejected order later the same day.
- The 12 December 2026 five-fund policy does not inherit an earlier "do trade". Place nothing for that policy until the operator approves the exact orders and confirms the settled cash in the same conversation. Do not use margin, options, leverage, or short sales.
- A scheduled weekday run places every order in `orders` when `armed` is true. It does not wait for a chat message, and it does not treat itself as the words "do trade", so an unset account still places nothing.
- If `plan-orders` reports `armed: false` and the user did not say "do trade", place nothing. Report the `blocked_reasons`.
- If any step fails or the data looks wrong, stop trading for the day and report what happened. Research and reports may still finish.
- The account number comes only from the `ROBINHOOD_AGENTIC_ACCOUNT` env var. Never write it to a file, commit or message.
- Mask account numbers as ••••last4 in any text.

## 1. Sync
`git pull --ff-only`. If `data/STOP_TRADING` exists, still do steps 2–5 but skip step 6.

## 2. Observe — refresh Robinhood snapshots (read-only MCP calls)
1. Run `silent-stocks refresh-plan`. It prints the symbols in batches of 10 and the historicals parameters.
2. For each batch, call these Robinhood tools:
   - `get_equity_quotes(symbols)`
   - `get_equity_fundamentals(symbols)`
   - `get_equity_historicals(symbols, start_time, end_time, interval="month")` with the times from the plan.
3. Write `data/snapshots/robinhood/<YYYY-MM-DD>/market.json`:
   ```json
   {"source": "robinhood-mcp", "captured_at": "<UTC now>", "market_date": "<date>",
    "tools": ["get_equity_quotes", "get_equity_fundamentals", "get_equity_historicals(interval=month)"],
    "securities": {"SYM": {"company": "...", "price": 0.0, "price_time": "...Z", "market_cap": 0, "shares_outstanding": 0,
       "float": 0, "avg_volume_30d": 0, "high_52w": 0, "low_52w": 0, "pe_ratio": null, "pb_ratio": 0,
       "sector": "...", "industry": "...", "hq": "City, ST, US", "employees": 0, "listing_status": null,
       "price_12m_ago": 0.0, "monthly_closes": [12 closes oldest -> newest]}}}
   ```
   How to fill the fields:
   - `price`: whichever of `last_trade_price` / `last_non_reg_trade_price` has the newer timestamp. `price_time` is that timestamp.
   - `price_12m_ago`: the first month bar's `open_price`.
   - Drop bars with `interpolated: true`.
   - Store a negative P/E as null.
   - `listing_status`: Robinhood's `financial_status_description` when it isn't blank.
4. Get the account number from the `ROBINHOOD_AGENTIC_ACCOUNT` env var, then call these Robinhood tools on it:
   - `get_portfolio(account_number)`
   - `get_equity_positions(account_number)`
5. Write `data/snapshots/robinhood/<date>/portfolio.json`:
   ```json
   {"source": "robinhood-mcp", "captured_at": "<UTC now>", "positions": {
     "account_last4": "0643", "account_type": "limited_margin", "option_level": null,
     "portfolio": {"total_value": 0, "equity_value": 0, "crypto_value": 0, "cash": 0, "buying_power": 0},
     "benchmark": {"symbol": "SPY", "price": 0, "monthly_closes": [...]},
     "holdings": [{"symbol": "X", "quantity": 0, "available": 0, "price": 0, "monthly_closes": [...]}]}}
   ```
   How to fill the fields:
   - `available` is `shares_available_for_sells`.
   - `price` is the quote from step 3.
   - Copy `asset_type` and `leverage` tags for each symbol from the previous portfolio snapshot. Known tags: BITU is `leveraged_etf` with leverage 2.0, GLD is `commodity_etf`, EWY is `country_etf`. Add tags for new funds only when certain.
6. Run `silent-stocks validate-snapshot`. Fix every **error** by re-checking the MCP output; errors block trading.
   Read the warnings and fix any transcription mistakes they reveal.

## 3. Assess — deep research (subagents)
1. Run `silent-stocks research-tasks --limit 24`. It returns tickers that have no research or research older than
   7 days, ordered holdings first, then the watchlist, then discoveries without critical vetoes.
2. Launch up to 4 `generalPurpose` subagents in parallel, each with up to 6 tickers. Give each one the full text of
   `silent_stocks/prompts/research_agent.md`, its tickers, and the output paths.
3. On Mondays, also launch one subagent to refresh `data/research/policy/policy_events.json` with the same
   sourcing rules. Keep the existing format: `{"researched_at", "agent_id", "events": [{"id", "country", "policy", "stage",
   "event_date", "expiration_date", "industries", "bottlenecks", "direction", "summary", "source_url", "source_title"}]}`.
   Cover the US, China, EU, Japan, South Korea, Taiwan, India, Canada, Australia and NATO.
4. Run `silent-stocks validate-research`, and fix or delete any invalid file.

## 4. Assess — analysis
1. Run `silent-stocks daily`. It writes `reports/briefs/<date>.md` and `.json`, `data/state/*`, and today's proposals.
   Check 100 reads public Form 4 filings. A yes requires two or more reporting owners buying in the open market over 180 days. Grants, gifts, option exercises, and Rule 10b5-1 sales do not count.
   The run also writes `data/state/sat_feedback.json`: today's ACH leading hypothesis and red-team result for each
   holding, compared with the previous run, plus monthly-return correlations. A pair above 0.75 is research for the
   next run. It does not create an order by itself.
2. Read the brief, including the SAT feedback loop and the correlation pairs.

## 5. Evaluate — historic fills
1. Run `silent-stocks learn-fills`. It reads `data/executions/*.json` and the snapshot just written.
2. A fill is scored once, against a regular-session price (09:30–16:00 ET, weekday) that is later than the fill. A print outside that window is a note, and the fill stays unscored for the next regular snapshot.
3. A sell that carries a playbook `rule` other than `exit` moves that shared fraction by 0.25 when the median move of the setup is 5% or more. `exit` stays 1.0. A buy, an exit, and a fill with no rule are written into `data/state/playbook_rules.json` as a lesson and do not move a fraction.
4. Read the new gaps. The lesson does not create an order. The next named trim of that setup uses the new fraction.

## 6. Plan and implement
A buy of a single stock is sent only when the calibrated SAT posterior is at least 75% and the political, economic, and strategic reads agree that the thesis can work over the coming months. A Monte Carlo rate is not that probability. The five-fund policy is VTI 35%, VXUS 20%, SCHD 15%, AVUV 15%, and SGOV 15%. `config/etf_conversion.json` is paused: `enabled`, `buys`, and `sells` are false, so the plan does not sell the book and does not buy those funds on its own. Do not buy VOO, SPY, QQQ, CIBR, or BUG. Do not sell a holding only to reach a target weight, and do not sell an unrealized gain unless that sale was in the approved order list. Retirement accounts are out of scope. Any order that is approved still obeys the window, the $400 cap, the daily turnover cap, the 5% cash reserve, the symbol cooldown, and the 30% halt. The 15% drawdown halt still blocks `stock_buy`, `research_buy`, `hedge`, and `core_reinvest`. A day that has already filled six orders has spent the order cap and the turnover cap, so it does not send a second batch.
1. Run `silent-stocks plan-orders`, which writes `data/orders/<date>.json`.
   - If the user said "do trade" and the only blocked reason is the unset account variable, use `would_place_if_armed`. Otherwise, if `armed` is false, skip to step 7.
2. Sells are included. A `risk_trim` is a sell, and sells are placed before buys. For each entry in `orders`, or in `would_place_if_armed` when the sentence above says to use it:
   1. Call `review_equity_order`. Use the entry's `params`, but replace `account_number` with `ROBINHOOD_AGENTIC_ACCOUNT`.
   2. Skip the order and record `skipped` with a reason when any of these happens:
      - the review returns any `order_checks` or alerts;
      - the quote moves more than `max_quote_drift_pct` from `ref_price`, when `ref_price` is set;
      - the instrument isn't active or tradable.
   3. Otherwise call `place_equity_order` with the same params and the entry's `ref_id`. Retry transient errors
      once, with the same `ref_id`.
   4. Append `{"ref_id", "symbol", "side", "kind", "rule", "verb", "status": "placed|skipped|failed", "reason", "order_id", "broker_state", "usd", "fill_price", "fill_quantity", "filled_at"}`
      to a list. `rule` and `verb` come from the plan when it has them. Leave out the account number. A later cycle can score a fill only when `fill_price` and `filled_at` are present.
3. Write the list to `/tmp/executions.json`.
4. Run `silent-stocks record-executions /tmp/executions.json --total-value <portfolio total_value>`.

## 7. Commit and report
1. Commit `data/snapshots`, `data/research`, `data/state`, `data/orders`, `data/executions` and `reports/briefs`
   with the message `daily: <date>`, then push.
2. Reply with a short summary covering:
   - account value and portfolio beta;
   - orders placed, skipped and blocked, with reasons;
   - new alerts, including any tracked-company move of 5% or more;
   - the tracked-company trend (price, change versus the prior print, rising/falling/flat);
   - anything QUALIFIED or UNDER REVIEW;
   - the evaluate step: which fills were scored, which are waiting on a regular-session price, and any fraction that moved;
   - SAT feedback: hypothesis changes, red-team flips, and correlation pairs that crossed 0.75;
   - data problems.

The refresh plan includes the disclosed public companies (GS, MMC, KR, FCF, WTFC, MCS, LUMI). Their prices are a trend log. A drastic move is not a research buy, and it is not added to the order plan.
