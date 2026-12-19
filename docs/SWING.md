# Swing trading — stages 2 and 3 (your own orders)

Stage 1 (already live) is the **model portfolio** in `server/swing.py`: a paper portfolio of the top 20
momentum stocks, rebalanced every 21 trading days, decided on a close and filled at the next open. From
2026-12-15 it starts at **₹10,00,000** (was ₹2,00,000, which could not buy a stock priced above about ₹10,000).

Stages 2 and 3 (`server/swing_orders.py`) turn each model rebalance into **each user's own orders**:

| `swing_exec_mode` (My settings → Swing) | What happens at a rebalance |
|---|---|
| `manual` (default, shown as **Off**) | Nothing. No orders are prepared. |
| `advise` (shown as **Manual**) | The rebalance is shown as **advice rows** (sell / buy, qty, reference close). Nothing is sent until you tap **Place** on a row (you may place fewer shares than advised). A placed row goes through exactly the Semi/Auto path below. You can also **adopt** delivery trades you made yourself in FYERS today. |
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
  1. Expires *awaiting* (Semi, not confirmed) orders at 15:00 on the fill day. A live *queued* order not placed by
     15:00 is **carried to the next session** instead, the way the model carries its own unfilled orders
     (`swing.MAX_PENDING_TRIES` = 5 sessions in all), then expires. A buy held back by a sell that can no longer
     fill (rejected, skipped, expired, cancelled, unconfirmed) expires at once instead of being carried.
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
     is final: any part that traded (`filledQty`) is booked and the rest closed. If **nothing** traded (e.g. the
     stock sat at its circuit all day) the order is queued again for the next session (same 5-session limit; the
     old FYERS id is kept in the note). Carried ONLY when FYERS shows the order **Expired (7)** or still **Pending
     after 15:32**. A 0-fill **Canceled (1)** is always taken as the owner's own cancel - the docs have no field saying
     who cancelled (https://fyers.in/api-docs/v3/api/trading/order-book/get-orders) and the app never cancels a swing
     order - so it is never resent: one Telegram alert, and a one-tap **Re-place** on the Swing page
     (`POST /api/swing/orders/{id}/replace`, also for rejected or expired orders; same checks as Place). **To
     confirm on the account:** which code FYERS really shows for an unfilled DAY order after the close. If it is 1,
     circuit-stuck orders are not carried and need a Re-place.
     Each live fill records its **delivery charges** in `cost` (`charges.delivery_leg_charges`, FYERS's published
     CNC rate card; an estimate until trued up against a contract note), so live swing P&L is net of charges like
     paper's.
     A rejection (at send or in the order book / order history) sends **one Telegram live alert**; for a sell it
     says the usual cause is DDPI / eDIS and that the rebalance's buys are held back.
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
- **Daily broker check (live):** once per trading day (first pass from 09:20) the delivery holdings of every live
  account holding app swing shares are read, even with no orders open, so the Swing page and the morning capital
  figure never rest on a read taken before the newest fills. A fill newer than the stored read is never capped by
  it (before this, the last buys of a rebalance showed as "sold outside the app" and were left out of the account
  figure until the next rebalance, a month later).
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

## Paper = live rules
Paper follows the live rules where they matter for money: a rebalance's buys wait for all of its sells, and expire
if one of them can no longer fill (skipped, expired...); a paper buy never spends more than the paper cash. Paper
still fills at the open with the model's 0.25 % per side; live fills at FYERS's price with the estimated FYERS
delivery charges (about 0.12 % per side plus ₹14.75 DP per sell), so paper is the more conservative of the two.

## Row kinds (the `side` column)
The unique key is (user, day, symbol, side), so rows that are not a rebalance's own orders have their own side codes
and can never collide with, or be mistaken for, a rebalance of the same day: `BUY`/`SELL` (rebalance), `ABUY`/`ASEL`
(adopted hand trades), `FSEL` (follow-up sell of late-credited bonus shares), `ADJL`/`ADJP` (split/bonus, live/paper).
"Already prepared for this decision" counts only the rebalance's own rows. Orders are sent to FYERS as BUY or SELL.

## Manual mode (`advise`)
- **Advice rows** (status `advice`) are prepared like Semi's orders, with a Telegram ping. They are never sent by the
  scheduler. Unplaced advice is carried with the model's own orders (5 sessions in all), then expires.
- **Place** (`POST /api/swing/orders/{id}/place`, optional `{"qty": n}`, 1..advised): inside 09:20-15:00 on a
  trading day a live row is sent at once as a CNC market order tagged `sw<id>`; otherwise it waits for the next
  session (paper: fills at the next open). The same checks apply as for Semi/Auto: swing target room, swing cash,
  FYERS funds, the broker holdings cap, the 2027 calendar refusal. A buy is held back only by a sell of that
  rebalance that is **in flight or failed** (queued, placed, rejected - e.g. DDPI/eDIS - or unconfirmed); an advice
  sell you have not placed, or skipped, does not hold it.
- **Adopt** (`GET /api/swing/adoptable`, `POST /api/swing/adopt {symbol, side}`): today's delivery (CNC) fills in
  the FYERS trade book with no app tag, grouped per stock and side, are offered; only the one you pick becomes a
  filled swing ledger row (FYERS average price, delivery charges). Nothing is ever adopted automatically (shares are
  fungible: a hand trade may belong to your own long-term holdings). A hand SELL is offered only up to the shares the
  app holds (never more). A trade-book row that cannot be read is skipped. Live only; today's trade book only.
- An adopted BUY (`ABUY`) counts as held: a later rebalance neither buys that stock again nor tops it up to a full
  slot (a stock already held is skipped, whatever its size).
- **Re-place** is offered (and accepted) only while the order's own rebalance is current - at most 5 sessions after
  its decision and no newer decision since - and never against the model's current list: no SELL of a stock the
  model now holds, no BUY of one it no longer holds.
- Tracking is the same ledger as the other modes: P&L after charges, splits/bonuses, "sold outside the app".

## Splits and bonuses
When the daily refresh sees a stock's history restated (`swing.restatement_ratio`), it also records the **ex-date**
(`swing.ex_date`: the first day where the stored and the fresh closes agree again). The model's holdings AND every
user's swing holdings are restated: one row per mode (`ADJL` live / `ADJP` paper, shown as "Split/bonus"), so a user
holding the stock in both modes can never break the unique key. Only shares from fills dated **before the ex-date**
are restated (by time, not by price); shares bought on or after it are already in new terms. If restating users'
ledgers fails for any reason, the model and everyone else carry on: the ratios are kept as owed
(`restated_users`), retried after each refresh, and the Swing page says so.
**Late credit:** bonus shares reach the demat days after the ex-date. For 30 days after a restatement, a gap
between the ledger and FYERS is shown as "not credited yet", not "sold outside the app". A rebalance sell is capped
at what FYERS holds; once the rest is credited, the daily broker check queues a follow-up SELL for it (Auto: queued;
Semi: awaiting; Manual: advice) when the model no longer holds the stock. If that follow-up is rejected (e.g. no
DDPI), cancelled, skipped or expired, no new one is made (and no new alert sent) until another split or your
Re-place. Fractional entitlements paid in cash are
not booked (check the contract note).

## No stop-loss (owner decision needed)
Swing holdings have **no protective order at the broker**. The tested rule exits only at the monthly rebalance;
intraday SL orders are DAY orders and would not carry overnight anyway. FYERS offers GTT (single and OCO) orders for
CNC holdings (`place_gtt_order`, productType CNC/MARGIN/MTF; fyers.in/api-docs/v3/api/trading/order-placement/gtt-orders/),
which could carry a stop across days. Adding one changes the strategy, so it needs a backtest and the owner's yes
first. Until then a gap-down on a held stock is not limited by the app.

## Known limits
- A rebalance processed late (the decision day's evening job never completed, so the next day's run decided AND
  filled it) prepares no user orders: the fill day's open has passed. The Swing page says so (`missed`), and the next
  rebalance brings holdings back in line.
- Holdings bought outside the app count as "already held" (they are not bought again), but are never sold
  by the app. The broker's delivery quantity is the FYERS `holdings` start-of-day `quantity` plus today's
  CNC net position. The docs define `remainingQuantity` as `quantity` minus today's sales, which the CNC net
  position already contains. A T1 row counts max(`quantity`, `qty_t1`) - never their sum - because the docs only
  define `qty_t1` as "Quantity t+1 day"; how a real account reports T1 shares is still unverified (the one-share test
  below settles it).
- Shares are fungible at FYERS: if the user sells app shares by hand and later buys the same stock outside the app,
  the app counts those shares (up to its own quantity) as its own again and may sell them at a rebalance.
- Switching swing **Off** (or the account to paper) leaves live swing shares in FYERS untouched: the app stops
  managing them; sell them by hand if wanted.
- The Order History field names (`data`, `id_fyers`, `status` as text, `tradedQty`/`tradedqty`,
  `traded_price`) come from the FYERS docs and are read defensively. They are unverified against a real
  account.
- Live cash used by swing buys reduces the broker balance that intraday live sizing reads (`fetch_funds`).
- The CronJob task runner (`server/tasks.py`) does not run the swing jobs (the 16:15 refresh was not there
  either). They run in the in-process scheduler (`RADAR_SCHED=1`, the scanner pod).

## FYERS behaviour relied on (checked 2026-12-19)
- CNC = delivery, "carried forward"; INTRADAY = bought and sold the same day; type 2 = market (with Market Price
  Protection); validity DAY: https://fyers.in/api-docs/v3/getting-started/guides/order-placement-guide/
- Holdings rows: `quantity` = start-of-day quantity, `remainingQuantity` = quantity minus today's sales, `qty_t1` =
  "Quantity t+1 day", `holdingType`: https://fyers.in/api-docs/v3/api/account/holdings/
- Without DDPI, a delivery sell needs an eDIS authorisation (TPIN on the CDSL page) for that day; "You can sell only
  authorised holdings"; DDPI skips this: https://fyers.in/api-docs/v3/api/account/edis-ddpi/
- GTT single/OCO orders exist for longer-validity stops/targets on holdings:
  https://fyers.in/api-docs/v3/api/trading/order-placement/gtt-orders/ (SDK `place_gtt_order`: productType CNC, MARGIN, MTF)
- Funds rows ("Limit at start of the day", "Available Balance"): https://fyers.in/api-docs/v3/api/account/funds/
- Delivery charges (brokerage ₹20 or 0.3 %, STT 0.1 % both sides, stamp 0.015 % buy, NSE 0.0030699 %, SEBI ₹10/cr,
  NSE IPFT ₹0.01/crore, GST 18 %, DP ₹12.5 + GST per scrip on sell): https://fyers.in/charges-list/ (the intraday
  intraday cost model in `server/charges.py` and `config.json` now uses the same list: IPFT ₹0.01/crore, NSE exchange
  0.0030699 %, and GST on brokerage + exchange + SEBI + IPFT)
- Order book status codes 1 Canceled, 2 Traded, 4 Transit, 5 Rejected, 6 Pending, 7 Expired; `message` carries error
  text; no field says who cancelled: https://fyers.in/api-docs/v3/api/trading/order-book/get-orders/
- **Not confirmed in the docs:** how T1 shares appear in `holdings` (own row vs `qty_t1`), whether same-day sale
  proceeds are fully usable for delivery buys (the app counts 80 %), whether a DAY market order left pending at a
  circuit is cancelled as status 1 or 7 (both are read as cancelled), order-history field names
  (`tradedQty`/`tradedqty`), and pledged shares (`collateralQuantity`) being sellable.

## Go-live checklist (owner, plain language)
Swing stays **Off** (`manual`) for everyone until you switch it on yourself. Do these in order:
1. **DDPI active.** In the FYERS app (Profile → DDPI) check it shows *Active*. Without it every app sell is
   rejected (you get a Telegram alert) and that month's buys are held back.
2. **NSE 2027 holiday list.** When NSE publishes its 2027 circular (expected in December 2026), add the dates to
   `radar/utils.py` `_HOLIDAYS` and add 2027 to `_HOLIDAY_YEARS_COMPLETE`. Until then live swing refuses every 2027 day.
3. **One-share test by hand (no app involved)**, on a normal trading day:
   a. In FYERS, buy **1 share** of a cheap liquid stock as **Delivery (CNC)**, market order.
   b. Next trading day, open Holdings: note whether it shows as T1 and whether the quantity is in "quantity" or
      "T1 quantity" (send me a screenshot; this settles the one unverified holdings field).
   c. The same day (or the day after), **sell that 1 share** as Delivery. With DDPI active there must be **no TPIN /
      CDSL prompt**. If a prompt appears, DDPI is not active: stop and fix that first.
   d. Keep the contract notes of both days: compare the charges with the app's estimate (₹20 brokerage cap,
      STT 0.1 %, ₹14.75 DP on the sell) so the rates can be trued up.
4. **Save your swing share explicitly** in My settings → Swing (e.g. 10 %). Live swing never runs on a default.
   The share applies from the next morning's account figure.
5. **First live month in Manual.** Set Swing orders to *Manual*. At the next rebalance you get a Telegram ping and
   the advice rows appear on the Swing page. Between 09:20 and 15:00 on the fill day, set the quantity of ONE cheap
   buy to **1** and tap **Place (real)**: this is the one-share test through the app. Check it fills in FYERS as
   CNC, shows on the Swing page with its charges, and that the next morning's page does not call it "sold outside
   the app". Then place (or skip) the rest. Later, sell that one share the same way at a rebalance, or by hand in
   FYERS and pick it under "Your own FYERS delivery trades" the same day.
6. Log in to FYERS every trading day (orders, fill checks and the morning figure all need the day's login).
7. Only after a clean Manual month, consider *Semi*, then *Auto*.
8. Remember: there is **no stop-loss** on swing holdings (see above). Decide whether you want a GTT stop before
   putting a large share into swing.
