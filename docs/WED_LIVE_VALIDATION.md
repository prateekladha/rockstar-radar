# Live-trading validation — closing the broker assumptions

The FYERS-facing code is unit-tested against the documented contract, but unit tests mock the broker.
These steps close the gap with the real broker. **Most can be done off-market today; only the SL-M order
placement needs a live market order.**

## 0. Backstops (why this is safe to validate incrementally)
Even if a check below fails, real money is protected by layers that do **not** depend on the thing being
validated: the app-managed **stop leg** at the broker, the **session square-off** (`_square_off_live`),
the **kill-switch** (`_flatten_user_live`), and FYERS's own **MIS auto-square**. The WebSocket is only an
accelerator — the **~20s REST poll** (`_sync_live`) reconciles everything regardless.

## 1. OFF-MARKET, read-only — run today (no orders placed)
```
.venv/bin/python scripts/fyers_smoke.py --email <you@example.com>
```
Confirm from its output:
- [ ] **funds** — a row `title='Available Balance'` (id 10) with `equityAmount`; "parsed available" is a sane ₹.
- [ ] **positions** — `realized_profit` and `unrealized_profit` both **present** in the sample keys; the
      parsed snapshot's `realized/unrealized/total` look right. *(Closes the broker-P&L field assumption.)*
- [ ] **orderbook** — sample keys include `status`, `tradedPrice`, `orderTag`; any tag is `1:`-prefixed.
- [ ] **websocket** — `connected=True` (no 403). *(Closes the auth form + connect/keep_running assumptions.
      No order events off-market is expected.)*
- [ ] No `RateLimited` / 429 surfaced during the run.

If funds/positions fail with `-8` / `-16`, the token isn't fresh — re-login and re-run.

## 2. LIVE market order — Wednesday, tiny size (1 share), one symbol, during market hours
Set your account to **live** + one strategy to **auto** (or **semi** and confirm one). Then watch one real
trade end-to-end and confirm:
- [ ] **Entry fills** → the poll (and/or socket) marks it `open` with the real `fill_price`.
- [ ] **B1 protective stop leg lands** at the broker right after the fill (a type-3 **SL-M** at your stop),
      and it is a valid trigger (not rejected for being the wrong side of LTP / non-tick).
- [ ] **Target leg lands** (type-1 limit).
- [ ] **OCO** — let it hit the target (or manually move the stop to trigger): the filled leg closes the
      position and the **sibling leg is cancelled** within a tick (socket) or ≤20s (poll). No naked leg left.
- [ ] **Manual edit** — move the stop in the UI; confirm the **broker stop leg actually moves** (modify).
- [ ] **Square-off** — near your `square_off_time`, confirm the position is flattened at the broker and
      working legs cancelled.
- [ ] **Kill-switch** — flip `trading_halted` (or breach the daily-loss limit): open live positions flatten.
- [ ] **Broker P&L banner** on the Trades page matches the FYERS app's P&L.

## 3. Still-open interpretation to confirm by eye (docs don't state it)
- [ ] **Realized P&L gross vs net of charges** — compare the banner's realised figure to the FYERS app's
      realised P&L for the same trade. The banner no longer claims "net"; if FYERS's `realized_profit` is
      gross, note it so the label/accounting is correct.

## 4. Rate-limit sanity (free/Standard plan)
- [ ] Over a full session, no `-429` / `-360` / 429 in the logs (the governor should keep us under 8/sec,
      170/min — well below the 10/sec, 200/min cap, so the ">3 breaches/day = blocked" trap is never hit).
- [ ] If Valkey is deployed, confirm `VALKEY_URL` is set in the pods (`helm get values`) and the pacing is
      shared; if not, each pod uses the in-process fallback (safe, just not cross-pod coordinated).

## Abort criteria for Wednesday
Stop and go back to paper if: the SL-M stop leg does **not** land/trigger, the sibling leg is **not**
cancelled after an OCO fill, or a square-off/kill-switch fails to flatten at the broker. Any of these means
a live position could sit unmanaged — not acceptable for real money.
