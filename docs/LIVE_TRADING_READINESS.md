# Live Trading Readiness — Gap Analysis & Required Changes

> What the FYERS pilot needs before it can place **real-money** orders safely. Produced from a thorough
> code audit (2026-12-06). Severity: **BLOCKER** = do not trade real money until closed · **IMPORTANT** =
> close before scaling · **MINOR** = cleanup. File refs are into `server/` and `radar/`.

---

## TL;DR

- Today the system is **PAPER**. The automated engine is **hard-coded `mode='paper'`** and the live-sync
  path is **read-only** — the algo can **never autonomously fire a real order**. This is a strong safety
  property. **Preserve it** (build a human confirm-gate; do not flip the engine to autonomous live).
- The **real-order primitives already exist and work on the MANUAL tap path**: `broker_orders.place_live_order`,
  `cancel_live_order`, `square_off_live`, `fetch_funds/positions/orderbook/order_margin`, and `_sync_live`.
- **6 blockers** and several important gaps sit between here and safe real trading. The design (CLAUDE.md:
  semi-automatic, "tap to confirm") is the right target — but the confirm→fire bridge is **not built**.

**Do not place real money through this system until B1–B5 are closed.** A live position today can end up
with **no stop at the broker**, is **not auto-flattened** by the app, has **no daily loss limit**, and can
be **double-placed or orphaned** on a retry/timeout.

---

## 1. Current state (the foundation that exists)

**Real-order path (manual only):** `POST /api/orders` (`routers/trading.py:90`) → `place_live_order`
(`broker_orders.py:22`). `mode` comes from `user.trading_mode`. Cancel + manual Close (square-off) are
wired (`trading.py:369`, `:235`). `_sync_live` (`order_engine.py:1009`) polls the broker orderbook/positions
every ~20s during market hours and reconciles status (read-only).

**Auto path (paper only):** `_auto_trade` / `_auto_trade_smc` create `Order(mode='paper')`
(`order_engine.py:632,802,829`); fills are **simulated** (`process_paper`, `_entry_triggered`, `_exit_hit`).
No broker call anywhere in the auto path.

**Risk controls genuinely enforced in code:** per-trade risk sizing (`:619,:811`), notional cap
(`_cap_qty`, `:203`), re-entry block after a stop-out and after a manual exit, per-symbol trade-count cap,
new-entry cutoff (`new_trade_cutoff`), stop-clamp on paper exits (`_exit_capped_at_stop`), and feed
fail-closed (`engine.halt` suppresses signals on a data/auth/rate-limit outage — note: a *feed* halt, not a
*loss* halt). Live order preconditions: own-broker required, fresh daily token, per-user opt-in, per-order
human confirm, real-balance check (`trading.py:127-177`).

---

## 2. BLOCKERS — must close before any real money

### B1. A live position may have NO protective stop, and the app places no exit legs
`place_live_order` sends `stopLoss`/`takeProfit` as **offsets on a plain `INTRADAY` order**
(`broker_orders.py:42-46`). FYERS v3 removed the bracket (BO) product; whether these offsets actually
create protective legs on a bare INTRADAY order is **unverified and doubtful**. If they're ignored, the
position sits at the broker with **no stop and no target**, and the app's own exits are paper-only/software
— nothing pushes a real exit order. Also, the live risk-ceiling check is skipped when no stop is supplied
(`trading.py:168`) → a no-stop live order = unbounded loss.
**Change:** verify on a real FYERS order whether the SL/target legs exist. If not, build an **app-managed
protective exit** (place real stop + target orders, OCO/one-cancels-other, re-placed on fill) or use FYERS's
actual bracket mechanism. **Require a stop** on every live order (reject no-stop). *(CLAUDE.md §5 requires
verifying broker mechanics against a live source — this one isn't.)*

### B2. No automatic LIVE intraday square-off (no guaranteed flat-by-cutoff)
`_square_off_paper` filters `mode='paper'`; `square_off_live` is called **only** from the manual Close
(`trading.py:244`). The system **never flattens a live position at the cutoff** — it relies entirely on the
broker's MIS auto-square-off (~15:20) or the user tapping Close. Directly contradicts "flat by 3:20 PM IST,
always."
**Change:** a system-driven live square-off at the cutoff — iterate open live positions, `square_off_live`
each, verify net-0, retry on failure, and **catch up on restart** (the engine loop only runs 09:00–15:45, so
a pod outage across the window skips square-off today).

### B3. No daily max-loss / kill-switch / global halt
There is **nothing** that tracks the day's cumulative realised+open P&L against a threshold to (a) stop new
entries or (b) flatten on breach. `compute_pnl` computes P&L for display only; no gate consumes it. The docs
promise a −2% (₹12k) halt; it is not implemented. (Backtest memory shows SMC auto-trade had net-negative,
multi-R losing days — an unbounded-loss day is realistic.)
**Change:** a daily-loss **kill-switch**: track realised+open P&L live; when it crosses −X% of capital, block
all new entries **and** flatten open positions; plus a **manual kill switch** (one toggle halts + flattens).

### B4. No idempotency / duplicate-order / orphan handling
`POST /api/orders` has **no idempotency key or dedup** — a double-tap or client retry places **two** broker
orders. Worse, a **network failure mid-order** (request reaches FYERS, response times out) raises before any
`broker_order_id` is stored, so a **real order is live at the broker but invisible to the app** — not tracked,
not stopped, not squared off; `_sync_live` only reconciles orders that already hold an id (it never adopts
orphans by symbol). A user who retries then holds a **double position**.
**Change:** a client/idempotency order id + a unique DB constraint on `broker_order_id`; **reconcile-by-symbol**
to adopt orphaned broker orders; an in-flight lock / debounce on placement; and a per-day/per-tick order-count
ceiling.

### B5. Live funds/risk gate is weaker than paper and partly wrong
The live manual path checks real balance (`fetch_funds`, `trading.py:158`) — good — but requires **full
notional cash** (ignores MIS leverage → over-rejects) and **skips the risk ceiling when no stop** (B1). If the
auto `_gate_entry` were reused for live it would be **worse**: it funds against **configured** capital (not
real buying power) and only counts **paper** committed margin (`order_engine.py:215-240`), and it's toggleable
off (`paper_margin_gate`).
**Change:** live sizing must check **real broker buying power with correct MIS leverage**, count **real** open
margin, require a stop, and never be bypassable.

### B6. The confirm→fire bridge (the design's whole premise) is missing
Telegram is **send-only** — no inbound webhook / callback handler, no inline buttons; there is no dashboard
"Approve → place order" control. The CLAUDE.md semi-automatic intent ("system prepares the order; user taps
Approve before anything fires") is **documented but unbuilt**. Enabling auto-real today would mean *fully
autonomous* firing, which the design (and the SMC net-negative backtest) argue against.
**Change:** build the confirm-gate — a prepared ticket → **Telegram inline Approve/Skip (needs an inbound
webhook)** and/or a **dashboard one-tap Approve** → routes to the hardened live placement (B1–B5). This is the
safe bridge; keep the engine itself paper/non-firing.

---

## 3. IMPORTANT — close before scaling

- **I1. Live lifecycle reconciliation is thin.** `_sync_live` has **no partial-fill handling** (`filledQty`
  never read), infers close from net-qty-0 and books the exit at **LTP, not the real traded price**
  (`order_engine.py:1045`) → wrong size/P&L; can't tell stop vs target vs broker EOD; **silent failures**
  (bare except / `return 0`); no sync after 15:45. **Change:** read partial fills, capture the real exit
  traded price, alert on sync errors, sync late fills.
- **I2. Modify/amend doesn't reach the broker.** The `/target`, `/stop`, `/entry`, `/qty` endpoints mutate only
  the **local DB** for a live order — the broker order is unchanged. UI implies control it doesn't have.
  **Change:** wire modify to a broker `modify_order` for live orders (or disable editing a resting live order).
- **I3. Adaptive exits don't reach the broker for live.** Breakeven / partial / trailing / velocity / SMC
  dynamic-target all mutate the **paper** order in software; for a live order those aren't pushed, so the
  position rides a static broker bracket while the engine *thinks* it's managing it. **Change:** reconcile the
  exit model — push adaptive exits to the broker, or run an app-side live exit manager.
- **I4. Daily token has no auto-refresh** (SEBI manual login; PIN refresh coded but never called). Fine for
  **semi-auto** (the user logs in to tap Approve); a **blocker for unattended** auto-live.
- **I5. No portfolio-level controls** (docs promise, code lacks): max concurrent open positions, account-wide
  max-trades/day, consecutive-loser pause, India-VIX/regime breaker. Code only prevents stacking the *same*
  symbol; total exposure is bounded only by margin.
- **I6. Audit trail is thin for real-money reconciliation:** no immutable order-event log (status mutated in
  place), no broker contract-note/real-charges capture (charges are *modelled* for paper), FYERS SDK log is in
  the container's ephemeral tempdir, no broker API request/response logging.

---

## 4. MINOR — cleanup

- Square-off cutoff is **inconsistent** across config/code/docs (14:30 / 15:00 / 15:15 / 15:20) — reconcile to
  one source of truth.
- `max_trades_per_symbol` code fallback (4) disagrees with config (2) if the key is ever missing.
- Capital is ₹1,00,000 in config here vs ₹6,00,000 assumed in the parent-repo docs.

---

## 5. Recommended sequence (safety-first)

1. **Phase 0 — harden the manual live path** (it's the only thing that fires real money today): B1 (verified /
   app-managed stop + require-stop), B4 (idempotency + orphan reconcile), B2 (system live square-off), B5
   (real buying-power check). After this, a *manual* real order is safe to trust.
2. **Phase 1 — account safety:** B3 (daily kill-switch + manual halt) and I5 (portfolio caps).
3. **Phase 2 — the confirm→fire bridge:** B6 — prepared signal → Telegram/dashboard Approve → hardened live
   placement. This delivers the intended semi-automatic trading.
4. **Phase 3 — reconciliation & audit:** I1 (partial fills, real exit price, alerting), I2/I3 (modify + exit
   model), I6 (event log + broker charges).
5. **Phase 4 (later, if ever):** autonomous auto-live — only with B3's kill-switch proven and a track record,
   and never for a strategy that isn't backtest+paper positive.

**Preserve throughout:** the engine stays paper/non-firing; real orders flow only through the hardened,
confirm-gated placement. Do not reach safe real trading by flipping `mode='paper'`→`'live'` in the engine —
that one line is the *least* of what safety requires.
