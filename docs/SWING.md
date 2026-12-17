# Swing trading — stages 2 and 3 (your own orders)

Stage 1 (already live) is the **model portfolio** in `server/swing.py`: a paper portfolio of the top 20
momentum stocks, rebalanced every 21 trading days, decided on a close and filled at the next open. From
2026-12-15 it starts at **₹10,00,000** (was ₹2,00,000, which could not buy a stock priced above about ₹10,000).

Stages 2 and 3 (`server/swing_orders.py`) turn each model rebalance into **each user's own orders**:

| `swing_exec_mode` (My settings → Swing) | What happens at a rebalance |
|---|---|
| `manual` (default) | Nothing. No orders are prepared. |
| `semi` (stage 2) | Orders are prepared as *Waiting for you* on the Swing page (Telegram ping if the alert bot is set). Confirm or Skip each before **15:00 on the fill day**, or it expires. |
| `auto` (stage 3) | Orders are queued and executed without a confirm. |

The mode comes **only from the user's own saved setting**; a missing setting means Off. `swing_exec_mode` and
`swing_share_pct` are per-user only: the global (admin) config writer refuses them, so no config change can
switch swing orders on for anyone.

Paper or live follows the account's existing `trading_mode` **at the time the orders are prepared**. A
confirm or an execution is refused (and the order cancelled) if the account mode or the swing mode has
changed since then.

## What the orders are
- **One account, one capital** (`server/capital.py`). Swing has no amount of its own. The user saves a
  **swing share** (`swing_share_pct`, 0–100 %; missing = 0 %), and swing aims to hold that share of the
  account:
  - account total = start-of-day cash + swing holdings at the last close;
  - swing target = share % × total;
  - intraday trades with the cash that is not reserved for swing.

  A 0 % share means no swing orders, paper or live, even in Semi/Auto. The Swing page says so.
  - **Live:** the figure is the morning `AccountDay` row the order engine stores each day
    (`capital.refresh_all`; FYERS "Limit at start of the day").
  - **Paper:** it is computed on the spot (`capital.snapshot`: the paper capital setting minus paper swing
    cost, plus paper swing value).
  - **Live: the day's split is fixed by the morning figure.** Swing uses that row's own `swing_target`
    (its share × total), the same row intraday sizes from. A share change applies from the **next morning's**
    figure, and the Swing page says so. **Turning swing on during the day:** the figure in force was taken
    with swing off (target ₹0), so swing starts with tomorrow morning's figure. A rebalance decided from that
    figure buys nothing for the user. The Swing page says exactly that and gives the date the next rebalance
    is expected to be decided: the model's pending decision + 21 trading days, or 21 − days-since-rebalance
    trading days after its last step. Using a share changed mid-day could let the two slices add up to more
    than the account. Paper is computed on the spot from the current settings, so it is always consistent.
    Paper realised swing P&L flows into the paper cash through `server/capital.py`.
- **Rebalance list:** the target list is what the model holds after the rebalance. **SELL** the user's full
  holding of every stock they hold that is not in the target. **BUY** every target stock they do not hold,
  with qty = floor((swing target / 20) / the decision-day close).
- **Which live figure is used when:**
  - The rebalance is prepared after the close on decision day D, before D+1's morning figure can exist, so
    it is sized from the newest stored live figure: normally D's own. If the user did not log in on D, an
    older one is used, at most **5 trading days** old. Older than that, no live orders are prepared, and the
    Swing page shows "Rebalance of D not prepared: no account figure since …". The fill day still re-checks
    room and cash against its own morning figure and waits or cuts buys that do not fit.
  - On the fill day, orders are placed against **that morning's** figure. Until the figure exists (it needs
    the broker login and the order engine's first pass) live orders wait, with the reason shown. A user who followed every rebalance gets exactly
  the model's buy list. A user who starts mid-cycle, or skipped an order, is brought into line with the model.
- **Holdings** come from the user's *filled* swing orders, one set per mode. Paper holdings are never sold
  with real orders.
- Orders are prepared only before the fill day's 09:15 open, and once per user per decision day (also
  enforced by a unique key).

## Execution
- **Paper:** filled at the fill day's **open** from the stored daily bars, the same price the model uses,
  with 0.25% cost per side recorded. A paper order confirmed after 09:15 on the fill day fills at the
  *next* open. If the user has since switched swing orders off or left paper mode, the order is cancelled
  instead. This runs after the 16:15 refresh.
- **Live:** a FYERS **CNC (delivery) MARKET** order (`broker_orders.place_delivery_order`, tag `sw<id>`).
  The scheduler runs `swing_orders.run_execution` every 3 minutes from 09:20 to 15:35 on trading days,
  under the `swing-exec` lease. Each pass does this:
  1. Expires *awaiting* orders and unplaced live *queued* orders at 15:00 on the fill day.
  2. Re-reads the broker's delivery holdings (`fetch_delivery_holdings`: FYERS holdings plus today's CNC
     positions). A sell is capped at what the broker shows held (cancelled if nothing is held). A buy of a
     stock the broker already shows held is cancelled.
  3. Places **sells first**. A rebalance's **buys wait until every one of its sells has filled**. A sell that
     is awaiting, rejected (e.g. no DDPI/eDIS), skipped, expired or of unknown outcome holds the buys back
     until they expire, and the Swing page says which sell and why. Only a sell cancelled because the shares
     were no longer at FYERS does not hold anything back.
  4. Buys must fit within **min(swing target − swing holdings at market value − buys still on their way,
     available funds)**, worked out after the rebalance's sells have filled. Holdings are valued at the last
     close and capped at what FYERS holds. Funds are read fresh and need qty × decision close × **1.05**.
     Buys are also capped by **swing cash left today**, so swing never spends intraday's slice. That is the
     morning's `swing_reserved`, plus **80 %** of today's filled swing sells (fill price × qty), minus today's
     swing buys
     (filled, at their fill price; sent, at their sizing price). Only 80 % of the proceeds count because
     whether FYERS lets same-day delivery sale proceeds be spent in full is unverified. A buy that doesn't fit
     waits for later passes until 15:00, then expires with the reason shown. This cap is compared with sizing cost, not
     cost × 1.05: buys are sized at exactly target / 20, so a buffered check would always cut the last slot.
     A gap-up is bounded by the FYERS funds check, and fills replace estimates on the next pass. The Swing
     page shows the cash left today.
     Market value is right here because the target is a share of the whole account: gains raise the account
     total too, so value against target brings the swing slice back to its share at each rebalance. (An
     earlier cost-basis rule existed only while swing had a fixed amount, and has been removed.)
  5. Reads the order book until 15:35. An order whose reply was lost is matched by its tag `sw<id>`, and
     is looked for again on every pass of the fill day. An order still pending at the close (after 15:32)
     is final: any part that traded (`filledQty`) is booked and the rest closed.
  6. An order whose outcome is still unknown becomes **unconfirmed**, and the user gets a Telegram live
     alert. It is settled **only from the broker's own records, never from holdings** (holdings include
     shares bought outside the app):
     - on the fill day, by tag in the order book;
     - on later days, by broker order id in FYERS **Order History** (`broker_orders.fetch_order_history`).
       The docs show no `orderTag` on order-history rows, so a send that got no reply cannot be found there.
       Settlement needs a recognised final status, either text (Executed / Rejected / Cancelled) or the order-book
       codes (2 filled, 5 rejected, 1/7 cancelled or expired). A fill, or a cancel that may have part-filled,
       also needs a traded-quantity field. Anything else stays unconfirmed.

     One Telegram alert is sent per order, whichever path made it unconfirmed. Automatic lookups stop after the
     **2nd trading day** past the fill day; one reminder is then sent, and the order stays unconfirmed for the
     user to settle.
  7. Each user is processed in isolation: an unexpected error for one user (or one order during sync) is
     rolled back and logged by exception type only, and everyone else's pass continues.
- **Shares sold outside the app (live):** whenever a swing job reads the broker's delivery holdings, each
  holding in the app is capped at what FYERS shows. Missing shares are neither sold again nor counted as
  invested, and a stock still in the list can be bought again. The Swing page lists the difference as "Sold
  outside the app", using the last broker read stored by the job; the page itself makes no broker call. The
  order history is never changed.
- **Breaker:** swing reads of holdings, positions and the order book are not protective, so an open circuit
  breaker stops them rather than being bypassed. They still share the app's breaker and pacer with intraday
  trading. The `_call` API's only separate lane is `data=True`, which is meant for market-data endpoints and
  has its own small allowance, and putting account/order calls there would hide them from the order pacer.
  Swing timeouts and errors can therefore still count toward the intraday breaker. Separating them would need
  a breaker change, which was not made.

     Anything still unknown waits for the user, who marks it **filled (qty, average price)** or **not
     filled** on the Swing page after checking FYERS. Until then that stock gets no new swing orders.
- **Live preconditions:** the user must have saved their own swing share, above 0 %. Today's account figure
  must exist. The fill day must also lie in a year covered by the app's NSE holiday list
  (`radar/utils.py _HOLIDAYS`). That list holds only **2026** today, so live swing orders for 2027 fill days
  are refused, with the reason shown on the Swing page, until the official NSE 2027 list is added. Special
  sessions (Muhurat) are never fill days.
- Swing orders are **not** in the intraday `orders` table. Intraday readers of broker positions
  (`fetch_positions`, `broker_pnl_snapshot`) now see **only intraday product rows**, so a same-day CNC trade
  of the same stock never changes an intraday square-off, kill-switch flatten or exit size. The Trades
  page's "Broker P&L" is now labelled as intraday-only.

## How to switch it on
1. Deploy. The new `swing_orders` table is created by `create_all` at startup.
2. **Optional one-off model reset at ₹10 lakh.** Run this on a pod that has the production DB:
   ```
   python -c "from server.db import SessionLocal; from server import swing; db=SessionLocal(); print(swing.reset_model_portfolio(db)); print(swing.recompute(db))"
   ```
   The old document is kept as `swing_state['portfolio_backup']`. The recompute steps only the latest day
   and decides a rebalance, which is filled at the next open by the next day's 16:15 run.
3. Each user sets **My settings → Swing → Swing orders** to *Semi* (recommended first) or *Auto*, and
   saves a **swing share** above 0 %.
4. Real orders need: the account in **live** mode, today's FYERS login, and, for **sells**, FYERS DDPI/eDIS
   authorisation for the demat account.

## Known limits
- Splits and bonuses are restated for the model portfolio but **not** for users' derived holdings. A held
  stock with a corporate action shows a distorted average, and a live sell would be for the old share count.
  Check by hand.
- Holdings bought outside the app count as "already held" (they are not bought again), but are never sold
  by the app. The broker's delivery quantity is the FYERS `holdings` start-of-day `quantity` plus today's
  CNC net position. The docs define `remainingQuantity` as `quantity` minus today's sales, which the CNC net
  position already contains. That T1 shares appear as their own rows (`qty_t1` not added) is unverified
  against a real account.
- The Order History field names (`data`, `id_fyers`, `status` as text, `tradedQty`/`tradedqty`,
  `traded_price`) come from the FYERS docs and are read defensively. They are unverified against a real
  account.
- Live cash used by swing buys reduces the broker balance that intraday live sizing reads (`fetch_funds`).
- The CronJob task runner (`server/tasks.py`) does not run the swing jobs (the 16:15 refresh was not there
  either). They run in the in-process scheduler (`RADAR_SCHED=1`, the scanner pod).
