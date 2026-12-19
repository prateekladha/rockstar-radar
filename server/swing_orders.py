"""Swing stages 2 and 3: each user's OWN swing orders, generated from the model portfolio (server/swing.py).

The model portfolio decides a rebalance on a day's close (`pending`, decided on day D) and fills it at the
next trading day's open (the "fill day"). For every user whose `swing_exec_mode` is 'semi' or 'auto' this
module turns that decision into the user's own orders, once per user per decision day:

  * target  = what the model will hold after the rebalance (its holdings that are not being sold, plus its
              new buys), at most SLOTS stocks;
  * SELL    = the user's full holding of every stock they hold that is not in the target (only what they
              actually hold - holdings are derived from their FILLED swing orders, per mode, and for a live
              user capped at what the broker shows held);
  * BUY     = every target stock the user does not hold, qty = floor((swing target / SLOTS) / close on D), where
              swing target = the user's swing share % x the ONE account's total (server/capital.py).
              For a user who has followed every rebalance this is exactly the model's own buy list; a user who
              starts mid-cycle (or skipped an order) is brought into line with the model at the next rebalance.

'semi' orders wait as `awaiting` for the user's Confirm (Swing page) until 15:00 on the fill day, then
expire. 'auto' orders go straight to `queued`. Orders are paper or live by the user's account mode
(User.trading_mode) AT GENERATION, and a confirm / fill / execution is refused (the order cancelled) if that
mode, or the swing mode, has changed since.

  * PAPER: filled at the fill day's OPEN from the stored daily bars (as the model's own fill is), with
    0.25% cost per side recorded. Runs after each daily recompute (16:15 job).
  * LIVE:  a FYERS CNC (delivery) MARKET order, placed by run_execution() from 09:20 on trading days: sells
    first; buys only once every sell of that rebalance has filled, within min(swing target - swing holdings at
    market value - buys on their way, available funds);
    then the order book is polled until 15:35 to record fills / rejections at the broker's price. Live needs
    the user to have SAVED their own swing share (> 0 %), today's account figure (capital.AccountDay), and a
    fill day inside the app's NSE holiday calendar.

ONE account, ONE capital (server/capital.py): swing has no amount of its own. Its target is a share of the
account's total (start-of-day cash + swing holdings at the last close); intraday trades the rest.

Nothing here touches the intraday `orders` table, its square-off, loss guard, position limit or live sync.
Nothing fires for a user whose swing_exec_mode is 'manual' (the default). Tokens are never logged.
"""
from __future__ import annotations

import math
import socket
import threading
from datetime import date, datetime, timedelta

from sqlalchemy import or_
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from .models import AccountDay, SwingBars, SwingOrder, User
from .swing import _get, _put   # noqa: F401  (_get is also read by server/capital.py through this module)

MODES = ('manual', 'advise', 'semi', 'auto')
# manual = Off (the default; nothing is prepared). advise = MANUAL: each rebalance is shown as advice rows (sell / buy,
# qty, reference close) and NOTHING is sent until the owner taps Place on a row. semi = prepared, owner confirms.
# auto = placed for the owner.
ON_MODES = ('advise', 'semi', 'auto')
OPEN_AT = '09:15'             # a paper order confirmed after this on its fill day fills at the NEXT open
EXEC_FROM = '09:20'           # live orders are placed from here...
PLACE_UNTIL = '15:00'         # ...until here; awaiting/queued orders not done by then expire
SYNC_UNTIL = '15:35'          # the order book is read until here (FYERS day orders end at 15:30)
FUNDS_BUFFER = 1.05           # a market buy may open well above the decision-day close (gap up)
UNCONFIRMED_GRACE_SECONDS = 600   # a sent order with no reply still not in the book after this: unconfirmed
PAPER_MAX_WAIT_DAYS = 5       # a paper order whose stock has not traded for this many sessions is dropped
_LEASE = 'swing-exec'
_exec_lock = threading.Lock()

ACTIVE = ('awaiting', 'queued', 'placed')
# an order whose outcome is not known yet: its symbol gets no new orders until it is resolved
IN_FLIGHT = ACTIVE + ('unconfirmed', 'advice')

# Row kinds, by `side` (the unique key is (user, day, symbol, side), so rows that are NOT a rebalance's own orders get
# their own side codes and can never collide with - or be mistaken for - the rebalance of the same day):
#   BUY / SELL     a rebalance's orders (generate_orders)          ADJL / ADJP   split/bonus restatement (live/paper)
#   ABUY / ASEL    a hand trade in FYERS adopted by the owner       FSEL          follow-up sell of late-credited shares
REBALANCE_SIDES = ('BUY', 'SELL')
ADOPTED_SIDE = {'BUY': 'ABUY', 'SELL': 'ASEL'}
FOLLOW_UP_SELL = 'FSEL'
_BUY_SIDES = ('BUY', 'ABUY')
_SELL_SIDES = ('SELL', 'ASEL', FOLLOW_UP_SELL)


def is_buy(side) -> bool:
    return side in _BUY_SIDES


def is_sell(side) -> bool:
    return side in _SELL_SIDES


def trade_side(side) -> str:
    """'BUY' / 'SELL' as sent to (or done at) the broker; 'ADJ' for a restatement row."""
    return 'BUY' if is_buy(side) else 'SELL' if is_sell(side) else 'ADJ'
CLOSE_BOOK_AT = '15:32'       # FYERS day orders end at 15:30: a still-pending order is final after this


# ---------------------------------------------------------------------------------------------------------
# small helpers
# ---------------------------------------------------------------------------------------------------------
def _now():
    from radar.utils import now_ist
    return now_ist()


def _stamp(now) -> tuple[str, str]:
    return now.date().isoformat(), now.strftime('%H:%M')


def is_fill_day(d: date) -> bool:
    """A regular NSE session: a weekday that is not a listed holiday and NOT a special session (a Muhurat
    hour is no place for a market order meant to fill at the open)."""
    from radar.utils import holiday, is_special_session
    return d.weekday() < 5 and not is_special_session(d) and holiday(d) is None


def calendar_known(day: str) -> bool:
    """True when NSE's OFFICIAL holiday list for `day`'s year is loaded (radar.utils.holiday_table_complete). A year
    with only some dates entered (2027: Republic Day only) is NOT known: a holiday would look like a trading day, so
    live orders for such a day are refused."""
    from radar.utils import holiday_table_complete
    try:
        return holiday_table_complete(int(str(day)[:4]))
    except ValueError:
        return False


def next_trading_day(day: str) -> str:
    d = date.fromisoformat(day) + timedelta(days=1)
    for _ in range(30):
        if is_fill_day(d):
            return d.isoformat()
        d += timedelta(days=1)
    return d.isoformat()


def _calendar_msg(day: str) -> str:
    return (f'Live swing orders are paused: the app has no NSE holiday calendar for {str(day)[:4]} yet, so it '
            f'cannot tell whether {day} is a trading day.')


def account_mode(user: User) -> str:
    return 'live' if (user.trading_mode or 'paper') == 'live' else 'paper'


def swing_settings(user: User, cfg: dict | None = None) -> dict:
    """{mode, share_pct, share_saved}: capital.swing_prefs - the user's OWN saved choices only (missing mode =
    manual, missing share = 0 %). config.json / an admin change can never switch swing on or give it money."""
    from . import capital
    return capital.swing_prefs(user)


def swing_on(st: dict) -> bool:
    """Swing orders are prepared at all: Semi/Auto AND a share above 0 % (0 % means no orders, paper or live)."""
    return st['mode'] in ON_MODES and st['share_pct'] > 0


def account_figure(db: Session, user: User, cfg: dict | None = None, *, latest: bool = False, now=None):
    """(the account's capital figures, reason when there are none) from server/capital.py.
      PAPER: computed on the spot (capital.snapshot).
      LIVE:  today's stored morning figure (capital.stored); None before it has been taken (needs today's
             broker login and the order engine's first pass). latest=True - used when the rebalance is prepared
             after the close on day D, before D+1's morning figure can exist - takes the newest stored live
             figure instead (normally D's own)."""
    from . import capital
    from radar.utils import load_config
    if account_mode(user) == 'paper':
        return capital.snapshot(db, user, cfg if cfg is not None else load_config()), None
    today = (now or _now()).date().isoformat()
    if latest:
        r = (db.query(AccountDay).filter(AccountDay.user_id == user.id, AccountDay.mode == 'live',
                                          AccountDay.day <= today)
             .order_by(AccountDay.day.desc()).first())
        fig = capital._row_dict(r) if r is not None else None
    else:
        fig = capital.stored(db, user, day=today)
    if fig is None:
        return None, ('No account figure yet: it is taken from FYERS each morning once you have logged in to your '
                      'broker; live swing orders wait for it.')
    return fig, None


def swing_target(fig: dict) -> float:
    """What swing aims to hold: the figure's OWN swing_target (share % x account total).
      LIVE:  the stored morning row's split is FIXED for the day - intraday sizes from the same row's
             `intraday` slice, so using a share changed mid-day here could let the two slices add up to more
             than the account. A share change applies from the next morning's figure.
      PAPER: computed on the spot from the current settings, so it is always consistent."""
    return float(fig.get('swing_target') or 0)


MAX_FIGURE_AGE_DAYS = 5       # trading days: a rebalance may be sized from a live figure at most this old


def trading_days_back(day: str, n: int) -> str:
    """The trading day `n` trading days before `day` (regular sessions only)."""
    d = date.fromisoformat(day)
    for _ in range(n):
        d -= timedelta(days=1)
        for _ in range(30):
            if is_fill_day(d):
                break
            d -= timedelta(days=1)
    return d.isoformat()


# Share of a swing sale's proceeds counted as spendable on the SAME day. Whether FYERS lets same-day delivery
# sale proceeds be spent in full is UNVERIFIED, so this is conservative. A buy that does not fit waits for a
# later pass (every few minutes until 15:00) and otherwise expires with the reason shown.
SAME_DAY_SALE_CREDIT = 0.80


def next_rebalance_day(pf: dict | None) -> str | None:
    """The day the model is next expected to DECIDE a rebalance (on that day's close): its pending decision if
    there is one, else REBALANCE_EVERY trading days after the last one (the model's own counter). None when
    the model has no history yet."""
    from .swing import REBALANCE_EVERY
    pf = pf or {}
    if pf.get('pending'):
        return pf['pending'].get('decided')
    curve = pf.get('curve') or []
    if not curve:
        return None
    d = curve[-1][0]
    for _ in range(max(1, REBALANCE_EVERY - int(pf.get('since_rebalance') or 0))):
        d = next_trading_day(d)
    return d


def swing_cash_left(db: Session, uid: int, fig: dict, today: str) -> float:
    """Cash swing may still spend on buys today (live), so it never dips into intraday's slice: that morning's
    swing_reserved + SAME_DAY_SALE_CREDIT of what swing sells filled today brought in (fill price x qty) - swing
    buys filled today (at
    their fill price) or sent and not yet filled (at their sizing price). Compared with a buy's sizing cost, not
    cost x the gap buffer: buys are sized at exactly target / 20, so a buffered check would always cut the last
    slot. A gap-up is still bounded by the FYERS funds check (which keeps the 1.05 buffer), and each fill's
    real price replaces its estimate on the next pass."""
    tot = float(fig.get('swing_reserved') or 0)
    for o in db.query(SwingOrder).filter(SwingOrder.user_id == uid, SwingOrder.mode == 'live',
                                         SwingOrder.fill_day == today).all():
        if is_sell(o.side) and o.status == 'filled':
            tot += SAME_DAY_SALE_CREDIT * float(o.fill_price or o.ref_price or 0) * int(o.filled_qty or o.qty or 0)
        elif is_buy(o.side) and o.status == 'filled':
            tot -= float(o.fill_price or o.ref_price or 0) * int(o.filled_qty or o.qty or 0)
        elif is_buy(o.side) and o.status in ('placed', 'unconfirmed'):
            tot -= float(o.ref_price or 0) * int(o.qty or 0)
    return tot


def _rows(db: Session, sym: str, cache: dict) -> list:
    if sym not in cache:
        import json
        row = db.get(SwingBars, sym)
        try:
            cache[sym] = json.loads(row.bars) if row and row.bars else []
        except ValueError:
            cache[sym] = []
    return cache[sym]


def _close_on(db: Session, sym: str, day: str, cache: dict):
    r = next((x for x in _rows(db, sym, cache) if x[0] == day), None)
    return float(r[4]) if r else None


def _last_close(db: Session, sym: str, cache: dict):
    rows = _rows(db, sym, cache)
    return (float(rows[-1][4]), rows[-1][0]) if rows else (None, None)


def _ledger(db: Session, user_id: int, mode: str):
    """Walk the user's FILLED swing orders in `mode`, oldest first. Returns (open positions
    {symbol: {qty, avg, cost, since}}, realised P&L). `cost` is the recorded buy cost still attached to the
    open shares; a sale takes its share of it, so a buy's cost is counted once - in the open P&L while
    held, in the realised P&L once sold."""
    out: dict = {}
    realised = 0.0
    q = (db.query(SwingOrder).filter(SwingOrder.user_id == user_id, SwingOrder.mode == mode,
                                     SwingOrder.status == 'filled')
         .order_by(SwingOrder.filled_at, SwingOrder.id))
    for o in q.all():
        n = int(o.filled_qty if o.filled_qty is not None else (o.qty or 0))
        px = float(o.fill_price or o.ref_price or 0)
        h = out.setdefault(o.symbol, {'qty': 0, 'avg': 0.0, 'cost': 0.0, 'since': None})
        if is_adj(o.side):                              # split / bonus: same money, more (or fewer) shares
            new = h['qty'] + n
            h['avg'] = h['avg'] * h['qty'] / new if new > 0 else 0.0
            h['qty'] = max(0, new)
        elif is_buy(o.side):
            tot = h['qty'] + n
            h['avg'] = (h['avg'] * h['qty'] + px * n) / tot if tot else 0.0
            h['qty'] = tot
            h['cost'] += float(o.cost or 0)
            h['since'] = h['since'] or o.fill_day or o.day
        else:
            sold = min(n, h['qty'])
            share = h['cost'] * sold / h['qty'] if h['qty'] else 0.0
            realised += (px - h['avg']) * sold - share - float(o.cost or 0)
            h['cost'] -= share
            h['qty'] -= sold
        if h['qty'] <= 0:
            out.pop(o.symbol, None)
    return {s: h for s, h in out.items() if h['qty'] > 0}, round(realised, 2)


def holdings(db: Session, user_id: int, mode: str) -> dict:
    """{symbol: {qty, avg, cost, since}} from the user's FILLED swing orders in `mode`."""
    return _ledger(db, user_id, mode)[0]


def realized(db: Session, user_id: int, mode: str) -> float:
    """Realised P&L of the user's closed swing sells in `mode` (after the recorded costs of both sides)."""
    return _ledger(db, user_id, mode)[1]


def _broker_view(db: Session, user: User, now=None):
    """(app_id, token, {NSE:XXX-EQ: shares held for delivery at the broker}) or (None, None, None)."""
    from . import broker_orders as bo
    from .order_engine import _live_creds
    app_id, token = _live_creds(db, user)
    if not (app_id and token):
        return None, None, None
    try:
        held = bo.fetch_delivery_holdings(app_id, token)
    except bo.OrderError:
        return app_id, token, None
    try:                                                # kept for the Swing page (it makes no broker call)
        from .swing import _put
        _put(db, f'broker:{user.id}', {'at': datetime.utcnow().isoformat(), 'day': (now or _now()).date().isoformat(),
                                       'holdings': held})
    except Exception:
        db.rollback()
    return app_id, token, held


def stored_broker_cap(db: Session, uid: int, held: dict) -> dict | None:
    """The last stored broker read (`broker:<uid>`), made safe to cap the app's live holdings with: a symbol with a
    live swing fill NEWER than that read is not capped by it (the read could not have seen the fill - e.g. the last
    buys of a rebalance fill after the pass that read the holdings, and no broker read follows until the next day).
    None when there is no stored read (nothing is capped)."""
    snap = _get(db, f'broker:{uid}')
    if not isinstance(snap, dict) or not isinstance(snap.get('holdings'), dict):
        return None
    try:
        at = datetime.fromisoformat(snap.get('at') or '')
    except (TypeError, ValueError):
        at = None
    out = dict(snap['holdings'])
    newer = set()
    q = db.query(SwingOrder.symbol, SwingOrder.filled_at).filter(
        SwingOrder.user_id == uid, SwingOrder.mode == 'live', SwingOrder.status == 'filled')
    for sym, filled_at in q.all():
        if at is None or (filled_at is not None and filled_at > at):
            newer.add(sym)
    for sym in newer:
        if sym in held:
            out[sym] = max(int(out.get(sym, 0)), int(held[sym]['qty']))
    return out


DAILY_CHECK_FROM = '09:20'


def daily_broker_check(db: Session, now) -> int:
    """Once per trading day, read the delivery holdings of every LIVE account that holds app swing shares and has
    no broker read today, so "sold outside the app" and the morning capital figures never rest on a read taken
    before the last fills (a month can pass between rebalances with no other broker read). Returns reads made."""
    today = now.date().isoformat()
    uids = {r[0] for r in db.query(SwingOrder.user_id).filter(SwingOrder.mode == 'live',
                                                               SwingOrder.status == 'filled').distinct().all()}
    n = 0
    for uid in sorted(uids):
        snap = _get(db, f'broker:{uid}')
        if isinstance(snap, dict) and snap.get('day') == today:
            continue
        u = db.get(User, uid)
        if u is None or account_mode(u) != 'live' or not holdings(db, uid, 'live'):
            continue
        n += _isolated('broker check', uid, lambda u=u: _check_one(db, u, now), db)
    return n


ADJ_CREDIT_DAYS = 30          # calendar days after a split/bonus in which FYERS may still be crediting the new shares


def _recent_adj(db: Session, uid: int, sym: str, today: str) -> bool:
    since = (date.fromisoformat(today) - timedelta(days=ADJ_CREDIT_DAYS)).isoformat()
    return db.query(SwingOrder.id).filter(SwingOrder.user_id == uid, SwingOrder.mode == 'live', SwingOrder.symbol == sym,
                                          SwingOrder.side == ADJ_SIDE['live'], SwingOrder.fill_day >= since).first() is not None


def _check_one(db: Session, u: User, now) -> int:
    """One account's daily broker check: store the read, then queue the REST of a split/bonus holding the model has
    left. Bonus shares can reach the demat days after the ex-date; a rebalance sell in between is capped at what FYERS
    held then, so the credited rest would otherwise sit unmanaged until the next rebalance a month later."""
    _a, _t, broker = _broker_view(db, u, now)
    if broker is None:
        return 0
    st = swing_settings(u)
    if not swing_on(st) or not st['share_saved']:
        return 1
    pf = _get(db, 'portfolio') or {}
    model = {h['symbol'] for h in pf.get('holdings', [])} | set((pf.get('pending') or {}).get('buy') or [])
    today, hhmm = _stamp(now)
    in_flight = {o.symbol for o in db.query(SwingOrder).filter(SwingOrder.user_id == u.id, SwingOrder.mode == 'live',
                                                               SwingOrder.status.in_(IN_FLIGHT)).all()}
    for sym, h in sorted(capped_holdings(holdings(db, u.id, 'live'), broker).items()):
        if sym in model or sym in in_flight or not _recent_adj(db, u.id, sym, today):
            continue
        if db.query(SwingOrder.id).filter(SwingOrder.user_id == u.id, SwingOrder.day == today, SwingOrder.symbol == sym,
                                          SwingOrder.side == FOLLOW_UP_SELL).first():
            continue
        last_adj = (db.query(SwingOrder).filter(SwingOrder.user_id == u.id, SwingOrder.mode == 'live',
                                                SwingOrder.symbol == sym, SwingOrder.side == ADJ_SIDE['live'])
                    .order_by(SwingOrder.id.desc()).first())
        if db.query(SwingOrder.id).filter(SwingOrder.user_id == u.id, SwingOrder.mode == 'live', SwingOrder.symbol == sym,
                                          SwingOrder.side == FOLLOW_UP_SELL,
                                          SwingOrder.status.in_(('rejected', 'cancelled', 'expired', 'skipped')),
                                          SwingOrder.id > (last_adj.id if last_adj else 0)).first():
            continue                                    # tried once and refused: no new row (and alert) every day
                                                        # until another split, or the owner's Re-place
        fill_day = today if hhmm < PLACE_UNTIL and is_fill_day(now.date()) else next_trading_day(today)
        db.add(SwingOrder(user_id=u.id, day=today, fill_day=fill_day, symbol=sym, side=FOLLOW_UP_SELL, qty=int(h['qty']),
                          ref_price=_last_close(db, sym, {})[0], mode='live',
                          status={'semi': 'awaiting', 'advise': 'advice'}.get(st['mode'], 'queued'),
                          note='rest of a split/bonus holding (credited after the rebalance); the model no longer holds it'))
        db.commit()
    return 1


def _daily_check_due(db: Session, today: str) -> bool:
    for (uid,) in db.query(SwingOrder.user_id).filter(SwingOrder.mode == 'live',
                                                      SwingOrder.status == 'filled').distinct().all():
        snap = _get(db, f'broker:{uid}')
        if not (isinstance(snap, dict) and snap.get('day') == today):
            u = db.get(User, uid)
            if u is not None and account_mode(u) == 'live' and holdings(db, uid, 'live'):
                return True
    return False


NOT_HELD = 'Not held at the broker, so there is nothing to sell.'


def capped_holdings(held: dict, broker: dict | None) -> dict:
    """The app's holdings, each capped at what the broker shows held for delivery (when that is known): shares
    sold outside the app must neither be sold again nor count as invested. The ledger itself is untouched."""
    if broker is None:
        return held
    out = {}
    for sym, h in held.items():
        q = min(int(h['qty']), int(broker.get(sym, 0)))
        if q > 0:
            out[sym] = {**h, 'qty': q}
    return out


def _apply_broker_status(o: SwingOrder, st: str, fq: int, px, closed: bool = False) -> bool:
    """Apply a broker answer for one order. filled -> filled; cancelled/expired (or, once the day is over,
    still pending) with some shares traded -> filled for that part, rest closed; rejected -> rejected;
    cancelled with nothing traded -> cancelled. True when the row changed."""
    if st == 'filled' or (fq > 0 and (st == 'cancelled' or closed)):
        o.status = 'filled'
        o.filled_qty = fq or int(o.qty or 0)
        o.fill_price = float(px) if px else o.ref_price
        o.filled_at = o.filled_at or datetime.utcnow()
        o.error = None
        _book_charges(o)
        if o.filled_qty < int(o.qty or 0):
            _note(o, f'part-filled {o.filled_qty}/{o.qty}; the rest did not fill and was closed at the broker')
        return True
    if st == 'rejected':
        o.status, o.error = 'rejected', 'Rejected by the broker (see the FYERS order book for the reason).'
        return True
    if st == 'cancelled' or (closed and fq == 0):
        o.status = 'cancelled'
        o.error = 'Cancelled at the broker.' if st == 'cancelled' else 'Not filled by the close; the day order ended.'
        return True
    return False


def _book_charges(o: SwingOrder) -> None:
    """A LIVE fill's delivery charges (charges.delivery_leg_charges: FYERS's published CNC rate card, an estimate until
    trued up against a contract note) recorded in `cost`, so live swing P&L is booked net of charges like paper's
    (which records its modelled 0.25 % per side)."""
    if o.mode != 'live':
        return
    from .charges import delivery_leg_charges
    try:
        o.cost = delivery_leg_charges(trade_side(o.side), float(o.fill_price or 0) * int(o.filled_qty or 0))['total']
    except (TypeError, ValueError):
        o.cost = None


def _history_is_final(info: dict) -> bool:
    """An order-history answer good enough to settle an order on: a recognised TERMINAL status, and - for
    anything that may have traded (filled, or cancelled/expired possibly part-filled) - an actual traded
    quantity. A rejection traded nothing."""
    st = info.get('status')
    if st == 'rejected':
        return True
    return st in ('filled', 'cancelled') and info.get('traded_qty') is not None


LOOKUP_TRADING_DAYS = 2       # automatic order-history lookups stop after this many trading days past the fill day
_REMIND_MARK = '[reminded: unconfirmed]'


def lookup_until(o: SwingOrder) -> str:
    """The last day an unconfirmed order is looked up automatically (the 2nd trading day after its fill day)."""
    d = o.fill_day or o.day
    for _ in range(LOOKUP_TRADING_DAYS):
        d = next_trading_day(d)
    return d


def reconcile_unconfirmed(db: Session, user: User, app_id: str, token: str, now=None) -> int:
    """Settle the user's 'unconfirmed' live orders from the broker's own ORDER HISTORY - never from holdings,
    which also hold shares bought outside the app. Order history has no orderTag, so only an order whose
    broker id we know can be matched; one whose send got no reply and never showed in that day's order book
    stays unconfirmed for the user to resolve (Swing page) after checking FYERS. Returns rows settled."""
    from . import broker_orders as bo
    today = (now or _now()).date().isoformat()
    rows = (db.query(SwingOrder).filter(SwingOrder.user_id == user.id, SwingOrder.mode == 'live',
                                        SwingOrder.status == 'unconfirmed', SwingOrder.broker_order_id.isnot(None))
            .order_by(SwingOrder.id).all())
    n = 0
    for o in rows:
        if today > lookup_until(o):
            continue                                    # given up: the user settles it (one reminder is sent)
        day = o.fill_day or o.day
        try:
            hist = bo.fetch_order_history(app_id, token, symbol=o.symbol, from_date=day, to_date=day)
        except bo.OrderError:
            continue
        info = hist.get(str(o.broker_order_id))
        if not info or not _history_is_final(info):
            continue                                    # unknown / not final / no traded qty: stays unconfirmed
        if _apply_broker_status(o, info['status'], int(info.get('traded_qty') or 0), info.get('traded_price')):
            _note(o, 'settled from the broker\'s order history')
            db.commit()
            if o.status == 'rejected':
                _alert_rejected(db, o)
            n += 1
    return n


def resolve(db: Session, user: User, order_id: int, *, filled: bool, qty=None, price=None) -> SwingOrder:
    """The user settles an 'unconfirmed' order after checking FYERS: filled (how many, at what price) or not."""
    o = db.get(SwingOrder, order_id)
    if o is None or o.user_id != user.id:
        raise SwingError('Order not found.', 404)
    if o.status != 'unconfirmed':
        raise SwingError(f'This order is {o.status}; only an unconfirmed order can be settled by hand.')
    if filled:
        try:
            qf, px = float(qty), float(price)
        except (TypeError, ValueError):
            raise SwingError('Give the filled quantity and the average price from FYERS.', 400)
        if isinstance(qty, bool) or isinstance(price, bool) or not (math.isfinite(qf) and math.isfinite(px)) \
                or qf != int(qf):
            raise SwingError('Give a whole quantity and a real price.', 400)
        q = int(qf)
        if not (1 <= q <= int(o.qty or 0)) or px <= 0:
            raise SwingError(f'Quantity must be 1 to {o.qty} and the price above 0.', 400)
        from .charges import delivery_leg_charges
        values = {'status': 'filled', 'filled_qty': q, 'fill_price': px, 'filled_at': datetime.utcnow(), 'error': None,
                  'cost': delivery_leg_charges(trade_side(o.side), q * px)['total'] if o.mode == 'live' else o.cost,
                  'note': ((o.note + ' | ') if o.note else '') + f'marked filled by you: {q} @ {px:g}'}
    else:
        values = {'status': 'cancelled', 'error': None,
                  'note': ((o.note + ' | ') if o.note else '') + 'marked not filled by you'}
    n = (db.query(SwingOrder).filter(SwingOrder.id == o.id, SwingOrder.status == 'unconfirmed')
         .update(values, synchronize_session=False))
    db.commit()
    db.refresh(o)
    if n != 1:
        raise SwingError(f'This order is {o.status} now.')
    return o


# ---------------------------------------------------------------------------------------------------------
# generation (after each recompute)
# ---------------------------------------------------------------------------------------------------------
def _clear_blocked(db: Session, uid: int) -> None:
    from .models import SwingState
    row = db.get(SwingState, f'blocked:{uid}')
    if row is not None:
        db.delete(row)
        db.commit()


def _target(pf: dict) -> list[str]:
    from .swing import SLOTS
    pend = pf.get('pending') or {}
    keep = [h['symbol'] for h in pf.get('holdings', []) if h['symbol'] not in (pend.get('sell') or [])]
    buys = [s for s in (pend.get('buy') or []) if s not in keep]
    return (keep + buys)[:SLOTS]


def generate_orders(db: Session, pf: dict, now=None, cfg: dict | None = None) -> int:
    """Create every opted-in user's orders for the model's newly decided rebalance. Idempotent: a user who
    already has orders for that decision day gets nothing new (also enforced by a unique constraint).
    Only while the decision is fresh - before the fill day's open - so an order is never prepared after
    the price it was meant to trade at is known. Returns the number of orders created."""
    from .swing import SLOTS
    pend = (pf or {}).get('pending')
    if not pend or pend.get('tries'):               # a carried-over fill is not a new decision
        return 0
    day = pend.get('decided')
    if not day:
        return 0
    now = now or _now()
    fill_day = next_trading_day(day)
    if _stamp(now) >= (fill_day, OPEN_AT):
        return 0
    from radar.utils import load_config
    cfg = cfg if cfg is not None else load_config()
    target = _target(pf)
    model_last = {h['symbol']: h.get('last') for h in pf.get('holdings', [])}
    cache: dict = {}
    made = 0
    for u in db.query(User).order_by(User.id).all():
        st = swing_settings(u, cfg)
        mode = st['mode']
        if not swing_on(st):                            # Off, or a 0 % share: no orders, paper or live
            continue
        if db.query(SwingOrder.id).filter(SwingOrder.user_id == u.id, SwingOrder.day == day,
                                          SwingOrder.side.in_(REBALANCE_SIDES),
                                          or_(SwingOrder.note.is_(None),
                                              ~SwingOrder.note.like(f'{_ADOPT_MARK}%'))).first():
            continue                                    # already generated for this decision (its own rows only)
        acct = account_mode(u)
        broker = None
        if acct == 'live':
            if not st['share_saved']:
                print(f'[swing] user {u.id}: live swing skipped - swing share never saved by the user')
                continue
            if not calendar_known(fill_day):
                print(f'[swing] user {u.id}: live swing skipped - no NSE holiday calendar for {fill_day[:4]}')
                continue
            app_id, token, broker = _broker_view(db, u)
            if app_id and token:
                reconcile_unconfirmed(db, u, app_id, token, now)
        fig, why = account_figure(db, u, cfg, latest=True, now=now)
        if acct == 'live' and (fig is None or (fig.get('day') or '') < trading_days_back(day, MAX_FIGURE_AGE_DAYS)):
            # live: sized from the newest morning figure, at most MAX_FIGURE_AGE_DAYS trading days old (normally D's
            # own; older when the user did not log in on D). The fill day re-checks room against its own figure.
            _put(db, f'blocked:{u.id}', {'day': day, 'since': (fig or {}).get('day'), 'at': datetime.utcnow().isoformat()})
            print(f'[swing] user {u.id}: live rebalance of {day} not prepared - no recent account figure')
            continue
        if fig is None:
            continue
        held = holdings(db, u.id, acct)
        if acct == 'live':
            held = capped_holdings(held, broker)        # sold outside the app: neither sold again nor "held"
        # anything with an order still on its way or of unknown outcome (either side, an older decision) is
        # left alone this time - a stuck symbol gets nothing new until it is resolved
        in_flight = {o.symbol for o in db.query(SwingOrder).filter(
            SwingOrder.user_id == u.id, SwingOrder.mode == acct, SwingOrder.status.in_(IN_FLIGHT)).all()}
        status = {'semi': 'awaiting', 'advise': 'advice'}.get(mode, 'queued')
        rows = []
        for sym, h in sorted(held.items()):
            if sym in target or sym in in_flight:
                continue
            qty = int(h['qty'])
            if broker is not None:
                qty = min(qty, int(broker.get(sym, 0)))  # never sell more than the broker shows held
            if qty < 1:
                continue
            rows.append(SwingOrder(user_id=u.id, day=day, fill_day=fill_day, symbol=sym, side='SELL',
                                   qty=qty, ref_price=_close_on(db, sym, day, cache) or model_last.get(sym),
                                   status=status, mode=acct, note='rebalance: no longer in the list'))
        per_slot = swing_target(fig) / SLOTS
        for sym in target:
            if sym in held or sym in in_flight:
                continue                                # already held: skip
            if broker is not None and int(broker.get(sym, 0)) > 0:
                continue                                # the broker already shows it held
            px = _close_on(db, sym, day, cache) or model_last.get(sym)
            if not px or px <= 0:
                continue
            qty = int(math.floor(per_slot / px))
            if qty < 1:
                continue                                # one share costs more than a slot
            rows.append(SwingOrder(user_id=u.id, day=day, fill_day=fill_day, symbol=sym, side='BUY', qty=qty,
                                   ref_price=px, status=status, mode=acct, note='rebalance: new in the list'))
        taken = {(r.symbol, r.side) for r in db.query(SwingOrder).filter(SwingOrder.user_id == u.id,
                                                                          SwingOrder.day == day).all()}
        rows = [r for r in rows if (r.symbol, r.side) not in taken]   # never collide with another row of that day
        if not rows:
            continue
        try:
            db.add_all(rows)
            db.commit()
        except IntegrityError:                          # another process generated them first
            db.rollback()
            continue
        made += len(rows)
        print(f'[swing] user {u.id}: {len(rows)} {acct} swing order(s) for {day} ({mode})')
        _clear_blocked(db, u.id)
        if mode in ('semi', 'advise'):
            try:
                from . import notifications
                notifications.notify_swing_awaiting(db, u, n=len(rows), fill_day=fill_day, live=acct == 'live', mode=mode)
            except Exception:
                pass
    return made


# ---------------------------------------------------------------------------------------------------------
# paper fills (after each recompute)
# ---------------------------------------------------------------------------------------------------------
ADJ_SIDE = {'live': 'ADJL', 'paper': 'ADJP'}   # one restatement row per mode: (user, day, symbol, side) stays unique


def is_adj(side) -> bool:
    return str(side or '').startswith('ADJ')


def _qty_before(db: Session, uid: int, mode: str, sym: str, exdate: str) -> int:
    """Shares of `sym` the user's `mode` ledger held from fills dated BEFORE `exdate` (still in old terms)."""
    q = 0
    rows = (db.query(SwingOrder).filter(SwingOrder.user_id == uid, SwingOrder.mode == mode, SwingOrder.symbol == sym,
                                        SwingOrder.status == 'filled')
            .order_by(SwingOrder.filled_at, SwingOrder.id).all())
    for o in rows:
        if (o.fill_day or o.day or '') >= exdate:
            continue
        n = int(o.filled_qty if o.filled_qty is not None else (o.qty or 0))
        q = q + n if (is_buy(o.side) or is_adj(o.side)) else max(0, q - n)
    return q


def apply_corporate_actions(db: Session, ratios: dict, bars: dict | None, day: str, exdates: dict | None = None) -> int:
    """Restate every user's swing holdings (paper and live) for the splits / bonuses in `ratios` ({symbol: new/old
    price ratio}, the same ratios swing.recompute applies to the model): one ADJL / ADJP ledger row per holding and
    mode, so the shares and the average are in today's terms - same money, no P&L.

    Which shares are restated is decided by TIME, not price: only shares from fills dated before the ex-date
    (`exdates[sym]`, found by swing.refresh from where the old and new histories stop differing; the detection day
    `day` when unknown) are in old terms: old shares -> floor(old / ratio); shares bought on or after the ex-date are
    already in new terms and are left alone. Idempotent per (user, day, symbol, mode). Does NOT commit (swing.recompute
    commits it with clearing the ratios). Returns the rows added."""
    n = 0
    if not ratios:
        return 0
    for uid in sorted({r[0] for r in db.query(SwingOrder.user_id).filter(SwingOrder.status == 'filled').distinct().all()}):
        for mode in ('paper', 'live'):
            held = holdings(db, uid, mode)
            for sym, ratio in sorted(ratios.items()):
                h = held.get(sym)
                if not h or not ratio or float(ratio) <= 0:
                    continue
                side = ADJ_SIDE[mode]
                if db.query(SwingOrder.id).filter(SwingOrder.user_id == uid, SwingOrder.day == day,
                                                  SwingOrder.symbol == sym, SwingOrder.side == side).first():
                    continue
                ex = str((exdates or {}).get(sym) or day)
                qty = int(h['qty'])
                old = min(qty, _qty_before(db, uid, mode, sym, ex))
                new = int(math.floor(old / float(ratio) + 1e-9)) + (qty - old)
                delta = new - qty
                if delta == 0:
                    continue
                db.add(SwingOrder(user_id=uid, day=day, fill_day=day, symbol=sym, side=side, qty=delta,
                                  filled_qty=delta, fill_price=0.0, cost=0.0, status='filled', mode=mode,
                                  filled_at=datetime.utcnow(),
                                  note=(f'split/bonus (ex-date {ex}): {qty} -> {new} shares (price ratio {float(ratio):g}); '
                                        f'no P&L')))
                n += 1
    if n:
        db.flush()
    return n


def held_symbols(db: Session) -> list:
    """Every symbol any user holds through swing (either mode): the daily refresh keeps their bars current even
    after they leave the model's list, so their value, last close and any split stay known."""
    out = set()
    for (uid,) in db.query(SwingOrder.user_id).filter(SwingOrder.status == 'filled').distinct().all():
        for mode in ('paper', 'live'):
            out |= set(holdings(db, uid, mode))
    return sorted(out)


def _paper_hold(db: Session, uid: int, day: str, manual: bool = False):
    """(the first paper sell of rebalance `day` that is not done, whether it can still fill). Paper mirrors live: a
    rebalance's buys wait for every one of its sells, so skipping a sell never takes the portfolio past 20 stocks or
    past its swing target."""
    for o in db.query(SwingOrder).filter(SwingOrder.user_id == uid, SwingOrder.day == day, SwingOrder.mode == 'paper',
                                         SwingOrder.side == 'SELL').order_by(SwingOrder.id).all():
        if o.status == 'filled' or (o.status == 'cancelled' and o.error in (NOT_HELD, 'Nothing held to sell.')):
            continue
        if manual and o.status in _MANUAL_NO_HOLD:
            continue
        return o, o.status in ('awaiting', 'queued')
    return None, False


def fill_paper(db: Session) -> int:
    """Fill queued PAPER orders at the open of their fill day (or the first later session the stock traded),
    from the stored daily bars, with COST_PER_SIDE recorded. Sells before buys. An order whose user has since
    left paper mode or switched swing orders off is cancelled, not filled."""
    from .swing import BENCH, COST_PER_SIDE
    cache: dict = {}
    bench_days = [r[0] for r in _rows(db, BENCH, cache)]
    n = 0
    rows = (db.query(SwingOrder).filter(SwingOrder.mode == 'paper', SwingOrder.status == 'queued')
            .order_by(SwingOrder.id).all())
    users: dict = {}
    for o in sorted(rows, key=lambda r: (not is_sell(r.side), r.id)):
        if o.user_id not in users:
            u = db.get(User, o.user_id)
            users[o.user_id] = bool(u) and account_mode(u) == 'paper' and swing_on(swing_settings(u))
        if not users[o.user_id]:
            o.status = 'cancelled'
            o.error = 'Swing orders were switched off, or the account left paper mode, before it filled.'
            n += 1
            continue
        bar = next((r for r in _rows(db, o.symbol, cache) if r[0] >= (o.fill_day or '')), None)
        if bar is None:
            if sum(1 for d in bench_days if d >= (o.fill_day or '')) >= PAPER_MAX_WAIT_DAYS:
                o.status = 'expired'
                o.error = f'{o.symbol} did not trade for {PAPER_MAX_WAIT_DAYS} sessions after {o.fill_day}.'
                n += 1
            continue
        qty = int(o.qty or 0)
        price = float(bar[1])
        if is_sell(o.side):
            qty = min(qty, int(holdings(db, o.user_id, 'paper').get(o.symbol, {}).get('qty', 0)))
            if qty <= 0:
                o.status, o.error = 'cancelled', 'Nothing held to sell.'
                n += 1
                continue
        else:
            h, waiting = _paper_hold(db, o.user_id, o.day,
                                     manual=swing_settings(db.get(User, o.user_id))['mode'] == 'advise')
            if h is not None and waiting:
                continue                                # its sells have not filled yet: wait for them
            if h is not None:
                o.status = 'expired'
                o.error = (f'Held back: the sell of {h.symbol.replace("NSE:", "").replace("-EQ", "")} '
                           f'{_HOLD_WHY.get(h.status, h.status)}.')
                n += 1
                continue
            from . import capital
            from radar.utils import load_config
            fig = capital.snapshot(db, db.get(User, o.user_id), load_config())
            cash = float((fig or {}).get('cash_sod') or 0)
            need = qty * price * (1 + COST_PER_SIDE)
            if need > cash + 0.01:
                o.status = 'expired'
                o.error = f'Not enough paper cash: needs ₹{need:,.0f}, the paper account has ₹{max(0.0, cash):,.0f}.'
                n += 1
                db.commit()
                continue
        o.status, o.fill_price, o.filled_qty = 'filled', price, qty
        o.filled_at = datetime.utcnow()
        o.cost = round(qty * price * COST_PER_SIDE, 2)
        o.note = f'paper: filled at the {bar[0]} open'
        db.commit()                                     # holdings for the next sell read this fill
        n += 1
    db.commit()
    return n


def after_model_update(db: Session, pf: dict, now=None) -> dict:
    """Called by swing.recompute() after the model portfolio is stepped: fill paper orders whose open is now
    known, then prepare orders for a newly decided rebalance."""
    filled = fill_paper(db)
    made = generate_orders(db, pf, now=now)
    return {'paper_filled': filled, 'generated': made}


# ---------------------------------------------------------------------------------------------------------
# confirm / skip (API)
# ---------------------------------------------------------------------------------------------------------
class SwingError(Exception):
    def __init__(self, message: str, status: int = 409):
        super().__init__(message)
        self.status = status


def _deadline_passed(o: SwingOrder, now) -> bool:
    return _stamp(now) >= (o.fill_day or '', PLACE_UNTIL)


def _claim_awaiting(db: Session, o: SwingOrder, values: dict, frm: tuple = ('awaiting',)) -> None:
    """Move an awaiting (or advice) order on ATOMICALLY (UPDATE ... WHERE status IN frm): a double tap, or a confirm
    racing a skip or the expiry, changes it exactly once."""
    n = (db.query(SwingOrder).filter(SwingOrder.id == o.id, SwingOrder.status.in_(frm))
         .update(values, synchronize_session=False))
    db.commit()
    db.refresh(o)
    if n != 1:
        raise SwingError(f'This order is {o.status}; only an order waiting for your confirmation can be changed.')


def confirm(db: Session, user: User, order_id: int, now=None) -> SwingOrder:
    now = now or _now()
    o = db.get(SwingOrder, order_id)
    if o is None or o.user_id != user.id:
        raise SwingError('Order not found.', 404)
    if o.status != 'awaiting':
        raise SwingError(f'This order is {o.status}; only an order waiting for your confirmation can be confirmed.')
    if _deadline_passed(o, now):
        _claim_awaiting(db, o, {'status': 'expired', 'error': f'Not confirmed by {PLACE_UNTIL} on {o.fill_day}.'})
        raise SwingError('Too late: this order expired at 15:00 on its fill day.')
    if account_mode(user) != o.mode:
        _claim_awaiting(db, o, {'status': 'cancelled',
                                'error': f'Prepared for a {o.mode} account; the account is now {account_mode(user)}.'})
        raise SwingError(f'Your account switched to {account_mode(user)} after this {o.mode} order was prepared, '
                         f'so it was cancelled.')
    st = swing_settings(user)
    if st['mode'] not in ('semi', 'auto'):
        raise SwingError('Swing orders are not set to Semi or Auto in My settings.')
    if st['share_pct'] <= 0:
        raise SwingError('Your swing share is 0 % in My settings, so no swing orders are placed.')
    if o.mode == 'live' and not st['share_saved']:
        raise SwingError('Save your own swing share in My settings before confirming a real order.')
    if o.mode == 'live' and not calendar_known(o.fill_day):
        raise SwingError(_calendar_msg(o.fill_day))
    values = {'status': 'queued', 'error': None, 'note': 'confirmed'}
    if o.mode == 'paper' and _stamp(now) >= (o.fill_day, OPEN_AT):
        nxt = next_trading_day(now.date().isoformat())            # today's open is already known
        values.update(fill_day=nxt, note=f'confirmed after the open: paper fill at the {nxt} open')
    _claim_awaiting(db, o, values)
    return o


def skip(db: Session, user: User, order_id: int) -> SwingOrder:
    o = db.get(SwingOrder, order_id)
    if o is None or o.user_id != user.id:
        raise SwingError('Order not found.', 404)
    _claim_awaiting(db, o, {'status': 'skipped', 'note': 'skipped by you'}, frm=('awaiting', 'advice'))
    return o


def _tag(o: SwingOrder) -> str:
    """The FYERS orderTag of the order's CURRENT attempt: sw<id> for the first one, sw<id>r<n> after the n-th Re-place
    (FYERS: alphanumeric, at most 30 characters)."""
    return o.tag or f'sw{o.id}'


def _next_tag(o: SwingOrder) -> str:
    import re
    m = re.fullmatch(r'sw\d+r(\d+)', o.tag or '')
    return f'sw{o.id}r{int(m.group(1)) + 1 if m else 1}'


_WORKING, _DONE = ('pending', 'open', 'placed', 'transit', 'partial'), ('filled', 'traded')


def _tags_in_book(book: dict) -> dict:
    """{orderTag: broker order id}. Should a tag appear on more than one order (an attempt from before per-attempt tags,
    or a resend), the one still WORKING wins, then a filled one, then any other - never just the last row."""
    def rank(v):
        st = str(v.get('status') or '').lower()
        return 0 if st in _WORKING else 1 if st in _DONE else 2
    out, best = {}, {}
    for bid, v in book.items():
        tag = v.get('tag')
        if not tag:
            continue
        r = rank(v)
        if tag not in out or r < best[tag]:
            out[tag], best[tag] = bid, r
    return out


def _pre_open(now) -> bool:
    """Before the open (EXEC_FROM) of a trading day on which swing orders fill: an order placed now is for TODAY."""
    from radar.utils import is_market_day
    return is_market_day(now.date()) and is_fill_day(now.date()) and _stamp(now)[1] < EXEC_FROM


def place_advice(db: Session, user: User, order_id: int, qty=None, now=None) -> SwingOrder:
    """MANUAL mode: the owner taps Place on an advice row. It then goes through exactly the live (or paper) path of a
    confirmed order - capital room, swing cash, FYERS funds, the broker holdings cap, sells-before-buys holds for a
    sell that is in flight or was rejected (DDPI/eDIS), the NSE calendar - and, inside the session window, is sent
    at once (tagged sw<id>, CNC market). `qty` (optional) places fewer shares than advised, e.g. a one-share test."""
    now = now or _now()
    o = db.get(SwingOrder, order_id)
    if o is None or o.user_id != user.id:
        raise SwingError('Order not found.', 404)
    if o.status != 'advice':
        raise SwingError(f'This order is {o.status}; only an advice row can be placed.')
    if account_mode(user) != o.mode:
        _claim_awaiting(db, o, {'status': 'cancelled', 'error': f'Advised for a {o.mode} account; the account is now '
                                                                   f'{account_mode(user)}.'}, frm=('advice',))
        raise SwingError(f'Your account switched to {account_mode(user)} after this {o.mode} advice was prepared.')
    st = swing_settings(user)
    if st['mode'] != 'advise':
        raise SwingError('Swing orders are not set to Manual in My settings.')
    if st['share_pct'] <= 0:
        raise SwingError('Your swing share is 0 % in My settings, so no swing orders are placed.')
    if o.mode == 'live' and not st['share_saved']:
        raise SwingError('Save your own swing share in My settings before placing a real order.')
    n = int(o.qty or 0)
    if qty not in (None, ''):
        try:
            qf = float(qty)
        except (TypeError, ValueError):
            raise SwingError('Give a whole quantity.', 400)
        if isinstance(qty, bool) or not math.isfinite(qf) or qf != int(qf) or not (1 <= int(qf) <= n):
            raise SwingError(f'Quantity must be a whole number from 1 to {n}.', 400)
        n = int(qf)
    today, hhmm = _stamp(now)
    from radar.utils import is_market_day
    session = is_market_day(now.date()) and is_fill_day(now.date()) and EXEC_FROM <= hhmm < PLACE_UNTIL
    fill_day = o.fill_day if (o.fill_day or '') > today else (today if (session or _pre_open(now))
                                                                else next_trading_day(today))
    if o.mode == 'paper' and _stamp(now) >= (fill_day, OPEN_AT):
        fill_day = next_trading_day(today)              # today's open is already known: the next open
    if o.mode == 'live' and not calendar_known(fill_day):
        raise SwingError(_calendar_msg(fill_day))
    values = {'status': 'queued', 'error': None, 'qty': n, 'fill_day': fill_day,
              'note': ((o.note + ' | ') if o.note else '') + f'placed by you ({n} of {o.qty})'}
    _claim_awaiting(db, o, values, frm=('advice',))
    if o.mode == 'live' and session and fill_day == today:
        _isolated('manual place', user.id, lambda: _place_user(db, user.id, [o], now), db)
        db.refresh(o)
    return o


# ---- adoption of the owner's own FYERS delivery trades (manual mode; never automatic) ---------------------------
_ADOPT_MARK = 'adopted from FYERS'


def adoptable(db: Session, user: User, now=None) -> list:
    """Today's CNC fills in the user's FYERS trade book that the app did NOT place (no sw/rr tag), grouped per stock
    and side - candidates the owner may PICK to bring into the swing ledger. Nothing is adopted automatically (shares
    are fungible: a hand trade may belong to the owner's own long-term holdings). Live accounts only."""
    from . import broker_orders as bo
    from .order_engine import _live_creds
    if account_mode(user) != 'live':
        return []
    app_id, token = _live_creds(db, user)
    if not (app_id and token):
        raise SwingError('Log in to your broker for today to see your FYERS trades.', 403)
    try:
        fills = bo.fetch_tradebook_fills(app_id, token, protective=False, strict=False)   # one odd row: skipped
    except bo.OrderError as e:
        raise SwingError(f'Could not read your FYERS trade book: {str(e)[:80]}', 502)
    today = (now or _now()).date().isoformat()
    groups: dict = {}
    for f in fills:
        tag = str(f.get('tag') or '')
        sym = str(f.get('symbol') or '')
        if f.get('product') != 'CNC' or tag.startswith(('sw', 'rr')) or not (sym.startswith('NSE:') and sym.endswith('-EQ')):
            continue
        side = 'BUY' if int(f['side']) > 0 else 'SELL'
        g = groups.setdefault((sym, side), {'symbol': sym, 'side': side, 'qty': 0, 'value': 0.0, 'orders': []})
        g['qty'] += int(f['qty'])
        g['value'] += int(f['qty']) * float(f['price'])
        if f.get('order_id') and f['order_id'] not in g['orders']:
            g['orders'].append(f['order_id'])
    out = []
    held = holdings(db, user.id, 'live')
    for (sym, side), g in sorted(groups.items()):
        if db.query(SwingOrder.id).filter(SwingOrder.user_id == user.id, SwingOrder.day == today,
                                          SwingOrder.symbol == sym, SwingOrder.side == ADOPTED_SIDE[side]).first():
            continue                                    # already adopted today
        qty = g['qty']
        if side == 'SELL':                              # a hand sale can only close shares the app holds
            qty = min(qty, int((held.get(sym) or {}).get('qty', 0)))
            if qty < 1:
                continue
        out.append({'symbol': sym, 'side': side, 'qty': qty, 'fyers_qty': g['qty'],
                    'avg': round(g['value'] / g['qty'], 4), 'orders': g['orders']})
    return out


def adopt(db: Session, user: User, symbol: str, side: str, now=None) -> SwingOrder:
    """The owner picks one of today's hand-placed FYERS delivery trades (adoptable()) to count as swing: a filled
    live ledger row at FYERS's average price, with its delivery charges. A picked SELL closes app shares (realised P&L);
    a picked BUY becomes an app holding that the rebalances manage from then on."""
    now = now or _now()
    if swing_settings(user)['mode'] != 'advise':
        raise SwingError('Adopting FYERS trades is part of the Manual swing mode (My settings).')
    item = next((x for x in adoptable(db, user, now) if x['symbol'] == symbol and x['side'] == side), None)
    if item is None:
        raise SwingError('That trade is not in today\'s FYERS trade book as an untagged delivery trade (or is already '
                         'adopted).', 404)
    from .charges import delivery_leg_charges
    today = now.date().isoformat()
    o = SwingOrder(user_id=user.id, day=today, fill_day=today, symbol=symbol, side=ADOPTED_SIDE[side], qty=item['qty'],
                   ref_price=item['avg'], status='filled', mode='live', broker_order_id=(item['orders'] or [None])[0],
                   fill_price=item['avg'], filled_qty=item['qty'], filled_at=datetime.utcnow(),
                   cost=delivery_leg_charges(side, item['avg'] * item['qty'])['total'],
                   note=f'{_ADOPT_MARK} (picked by you): orders ' + ','.join(item['orders'])[:300])
    db.add(o)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise SwingError('A swing row for this stock and side already exists today; not adopted.')
    return o


# ---------------------------------------------------------------------------------------------------------
# live execution (scheduler, trading days 09:20-15:35)
# ---------------------------------------------------------------------------------------------------------
def fill_days_used(o: SwingOrder) -> int:
    """How many sessions this order has been tried on: its first fill day (the session after its decision day) up to
    its current fill day, both counted."""
    first = next_trading_day(o.day) if o.day else o.fill_day
    d, n = first, 1
    while d and o.fill_day and d < o.fill_day and n < 60:
        d = next_trading_day(d)
        n += 1
    return n


_TERMINAL_HOLD = ('skipped', 'expired', 'rejected', 'cancelled', 'unconfirmed')


def _can_carry(db: Session, o: SwingOrder) -> bool:
    """A LIVE order not done on its fill day may be tried at the next session, like the model's own unfilled orders
    (swing.MAX_PENDING_TRIES sessions in all) - except a buy held back by a sell that will never fill now."""
    from .swing import MAX_PENDING_TRIES
    if fill_days_used(o) >= MAX_PENDING_TRIES:
        return False
    if o.status == 'advice':
        return True                                     # advice stays valid as long as the model's own order would
    if o.mode != 'live':
        return False
    if is_buy(o.side):
        db.flush()                                      # a sell expired earlier in this pass must be seen
        h = _sell_hold(db, o.user_id, o.day)
        if h is not None and h.status in _TERMINAL_HOLD:
            return False
    return True


def _carry(o: SwingOrder, why: str) -> None:
    from .swing import MAX_PENDING_TRIES
    nxt = next_trading_day(o.fill_day)
    _note(o, f'{why} on {o.fill_day}; tried again on {nxt} (session {fill_days_used(o) + 1} of {MAX_PENDING_TRIES})')
    o.fill_day = nxt


def expire_due(db: Session, now) -> int:
    """awaiting (any mode) orders not confirmed by 15:00 on the fill day expire. A queued LIVE order not placed by
    then is carried to the next session (the model carries its own unfilled orders the same way) until it has had
    swing.MAX_PENDING_TRIES sessions, then expires; a buy held back by a sell that can no longer fill expires at once.
    A live order that was sent but whose outcome the broker never showed on its fill day becomes 'unconfirmed'."""
    today = now.date().isoformat()
    n = 0
    unknown: list = []
    rows = db.query(SwingOrder).filter(SwingOrder.status.in_(ACTIVE + ('advice',))).all()
    for o in sorted(rows, key=lambda r: (not is_sell(r.side), r.id)):   # sells first: a buy's carry looks at its sells
        if o.status == 'awaiting' and _deadline_passed(o, now):
            o.status, o.error = 'expired', f'Not confirmed by {PLACE_UNTIL} on {o.fill_day}.'
            n += 1
        elif o.status == 'advice' and _deadline_passed(o, now):
            if _can_carry(db, o):
                _carry(o, 'not placed by you')
            else:
                o.status, o.error = 'expired', 'Advice not placed in time (the model gives up on an order after 5 sessions).'
            n += 1
        elif o.status == 'queued' and o.mode == 'live' and _deadline_passed(o, now) and _can_carry(db, o):
            _carry(o, 'not placed by ' + PLACE_UNTIL + (f' ({o.error[:120]})' if o.error else ''))
            n += 1
        elif o.status == 'queued' and o.mode == 'live' and _deadline_passed(o, now):
            o.status = 'expired'
            o.error = (f'Not placed by {PLACE_UNTIL} on {o.fill_day}' + (f': {o.error}' if o.error else '.'))[:500]
            n += 1
        elif o.status == 'placed' and o.mode == 'live' and (o.fill_day or '') < today:
            o.status = 'unconfirmed'
            o.error = (f'The broker did not confirm this order on {o.fill_day}. It is looked up in your FYERS order '
                       f'history; if it cannot be found, check FYERS and settle it on the Swing page.')
            unknown.append(o)
            n += 1
    if n:
        db.commit()
    for o in unknown:
        _alert_unconfirmed(db, o)
    return n


_ALERT_MARK = '[alerted: unconfirmed]'


def _alert_unconfirmed(db: Session, o: SwingOrder) -> None:
    """Telegram live alert that an order's outcome is unknown - once per order, whichever path made it
    'unconfirmed' (marked in its note, so it also holds across restarts and pods)."""
    if _ALERT_MARK in (o.note or ''):
        return
    _note(o, _ALERT_MARK)
    db.commit()
    try:
        from . import notifications
        u = db.get(User, o.user_id)
        if u is not None:
            notifications.notify_trade_alert(db, u, f'Swing {_side_label(o)} {o.qty} {o.symbol.replace("NSE:", "").replace("-EQ", "")}: '
                                             f'the broker never confirmed this delivery order. Check your FYERS orders and '
                                             f'settle it on the Swing page.')
    except Exception:
        pass


_REJECT_MARK = '[alerted: rejected]'


def _alert_rejected(db: Session, o: SwingOrder) -> None:
    """Telegram live alert that FYERS REJECTED a swing order - once per order (marked in its note). A rejected SELL holds
    the rebalance's buys back, and the usual cause is a missing DDPI / eDIS authorisation, which only the user can fix."""
    if _REJECT_MARK in (o.note or ''):
        return
    _note(o, _REJECT_MARK)
    db.commit()
    try:
        from . import notifications
        u = db.get(User, o.user_id)
        if u is None:
            return
        name = o.symbol.replace('NSE:', '').replace('-EQ', '')
        why = (' For a delivery SELL this is usually DDPI not active (or no eDIS authorisation today): check the reason in '
               'the FYERS order book. Until it is sold, this rebalance\'s buys are held back.' if is_sell(o.side) else
               ' Check the reason in the FYERS order book (often funds).')
        notifications.notify_trade_alert(db, u, f'Swing {_side_label(o)} {o.qty} {name}: rejected by FYERS.{why}')
    except Exception:
        pass


_CANCEL_MARK = '[alerted: cancelled]'


def _alert_cancelled(db: Session, o: SwingOrder) -> None:
    """Telegram live alert, once per order: a swing order was cancelled at FYERS with nothing traded (taken as the
    owner's own cancel; it is never resent by itself)."""
    if _CANCEL_MARK in (o.note or ''):
        return
    _note(o, _CANCEL_MARK)
    db.commit()
    try:
        from . import notifications
        u = db.get(User, o.user_id)
        if u is not None:
            name = o.symbol.replace('NSE:', '').replace('-EQ', '')
            notifications.notify_trade_alert(db, u, f'Swing {_side_label(o)} {o.qty} {name} was CANCELLED at FYERS with '
                                             f'nothing traded. It is not sent again by itself; tap Re-place on the Swing '
                                             f'page if you still want it.')
    except Exception:
        pass


REPLACEABLE = ('cancelled', 'rejected', 'expired')


def _side_label(o: SwingOrder) -> str:
    return trade_side(o.side) + {'ABUY': ' (adopted)', 'ASEL': ' (adopted)', FOLLOW_UP_SELL: ' (rest of a bonus)'}.get(o.side, '')


def replace_block(db: Session, o: SwingOrder, now=None) -> str | None:
    """Why `o` may NOT be placed again now (None = it may). Re-place is only for an order whose own rebalance is still
    current - within swing.MAX_PENDING_TRIES sessions of its decision, with no newer decision since - and never against
    the model's current list (no SELL of a stock the model holds, no BUY of one it does not)."""
    from .swing import MAX_PENDING_TRIES
    now = now or _now()
    if o.status not in REPLACEABLE or o.side not in REBALANCE_SIDES + (FOLLOW_UP_SELL,) or int(o.filled_qty or 0):
        return f'This order is {o.status}; only a cancelled, rejected or expired order can be placed again.'
    if o.status == 'cancelled' and o.error == NOT_HELD:
        return 'FYERS shows none of these shares, so there is nothing to sell.'
    pf = _get(db, 'portfolio')
    if not isinstance(pf, dict):
        return 'The model portfolio is not available, so it cannot be checked that this order is still wanted.'
    newest = max([(pf.get('pending') or {}).get('decided') or ''] + [r[0] or '' for r in db.query(SwingOrder.day).filter(
        SwingOrder.user_id == o.user_id, SwingOrder.side.in_(REBALANCE_SIDES),
        or_(SwingOrder.note.is_(None), ~SwingOrder.note.like(f'{_ADOPT_MARK}%'))).all()])
    if newest > (o.day or ''):
        return f'A newer rebalance (decided {newest}) has replaced this one; follow that one instead.'
    today = now.date().isoformat()
    first, n = next_trading_day(o.day), 1
    while first < today and n <= MAX_PENDING_TRIES + 1:
        first, n = next_trading_day(first), n + 1
    if n > MAX_PENDING_TRIES:
        return (f'This rebalance was decided more than {MAX_PENDING_TRIES} sessions ago; the model no longer trades it '
                f'(the next rebalance brings your holdings in line).')
    target = set(_target(pf))
    name = o.symbol.replace('NSE:', '').replace('-EQ', '')
    if is_sell(o.side) and o.symbol in target:
        return f'{name} is in the model\'s current list now, so it is not sold.'
    if is_buy(o.side) and o.symbol not in target:
        return f'{name} is no longer in the model\'s current list, so it is not bought.'
    return None


def replace_order(db: Session, user: User, order_id: int, now=None) -> SwingOrder:
    """The owner's one-tap Re-place of a swing order that ended without a fill: cancelled at FYERS, rejected (e.g.
    DDPI now active), or expired. Same checks and path as a placed advice row; never automatic."""
    now = now or _now()
    o = db.get(SwingOrder, order_id)
    if o is None or o.user_id != user.id:
        raise SwingError('Order not found.', 404)
    why = replace_block(db, o, now)
    if why:
        raise SwingError(why)
    if account_mode(user) != o.mode:
        raise SwingError(f'This was a {o.mode} order; your account is now {account_mode(user)}.')
    st = swing_settings(user)
    if not swing_on(st):
        raise SwingError('Swing orders are Off (or the share is 0 %) in My settings.')
    if o.mode == 'live' and not st['share_saved']:
        raise SwingError('Save your own swing share in My settings before placing a real order.')
    today, hhmm = _stamp(now)
    from radar.utils import is_market_day
    session = is_market_day(now.date()) and is_fill_day(now.date()) and EXEC_FROM <= hhmm < PLACE_UNTIL
    fill_day = today if (session or _pre_open(now)) else next_trading_day(today)
    if o.mode == 'paper' and _stamp(now) >= (fill_day, OPEN_AT):
        fill_day = next_trading_day(today)
    if o.mode == 'live' and not calendar_known(fill_day):
        raise SwingError(_calendar_msg(fill_day))
    n = (db.query(SwingOrder).filter(SwingOrder.id == o.id, SwingOrder.status == o.status)
         .update({'status': 'queued', 'error': None, 'broker_order_id': None, 'sent_at': None, 'fill_day': fill_day,
                  'tag': _next_tag(o),           # its own orderTag: a lost reply is matched to THIS attempt only
                  'note': (((o.note + ' | ') if o.note else '') + f'placed again by you (was {o.status}'
                           + (f', FYERS {o.broker_order_id}' if o.broker_order_id else '') + ')')[-500:]},
                 synchronize_session=False))
    db.commit()
    db.refresh(o)
    if n != 1:
        raise SwingError(f'This order is {o.status} now.')
    if o.mode == 'live' and session:
        _isolated('re-place', user.id, lambda: _place_user(db, user.id, [o], now), db)
        db.refresh(o)
    return o


def _note(o: SwingOrder, text: str) -> None:
    o.note = ((o.note + ' | ') if o.note else '') + text
    o.note = o.note[-500:]


def _send(db: Session, o: SwingOrder, app_id: str, token: str) -> bool:
    """Claim the row (queued -> placed, atomically, so two runners can never both send it), commit, then send.
    True when the order is (probably) at the broker."""
    from . import broker_orders as bo
    claimed = (db.query(SwingOrder).filter(SwingOrder.id == o.id, SwingOrder.status == 'queued')
               .update({'status': 'placed', 'sent_at': datetime.utcnow()}, synchronize_session=False))
    db.commit()
    if claimed != 1:
        return False
    db.refresh(o)
    try:
        o.broker_order_id = bo.place_delivery_order(app_id, token, symbol=o.symbol, side=trade_side(o.side), qty=int(o.qty),
                                                    order_tag=_tag(o))
        o.error = None
        _note(o, f'sent to FYERS {o.broker_order_id}')
        ok = True
    except bo.BrokerUncertain as e:
        _note(o, f'sent, reply lost ({str(e)[:60]}): matched by tag')   # stays placed; sync finds it by tag
        ok = True
    except (bo.BrokerUnavailable, bo.RateLimited) as e:
        o.status, o.sent_at = 'queued', None                          # definitely not placed: retry later
        o.error = f'Broker busy, will retry: {str(e)[:80]}'
        ok = False
    except bo.OrderError as e:
        o.status, o.error = 'rejected', f'Broker rejected: {str(e)[:160]}'
        ok = False
    db.commit()
    if o.status == 'rejected':
        _alert_rejected(db, o)
    return ok


def _isolated(label: str, uid, fn, db: Session, default=0):
    """Run one user's share of a pass. An unexpected error is logged by TYPE only (never its text, which could
    carry a token) and rolled back, and the other users still get their pass."""
    try:
        return fn()
    except Exception as e:
        db.rollback()
        print(f'[swing] {label} failed for user {uid}: {type(e).__name__}')
        return default


def _by_user(rows: list) -> dict:
    out: dict = {}
    for o in rows:
        out.setdefault(o.user_id, []).append(o)
    return out


def _committed(db: Session, uid: int, broker: dict | None) -> float:
    """What swing already holds or has on its way for a live user, AT MARKET VALUE: current holdings (capped at
    the broker) at their last close, plus every BUY sent but not yet settled (placed / unconfirmed) at its
    sizing price. Compared with a target that is a share of the whole account (cash + swing value), this brings
    the swing slice back to its share at each rebalance: after gains the account total grows too, so the
    rebalance can still buy back to target."""
    cache: dict = {}
    tot = 0.0
    for sym, h in capped_holdings(holdings(db, uid, 'live'), broker).items():
        last, _d = _last_close(db, sym, cache)
        tot += h['qty'] * float(last if last is not None else h['avg'])
    for o in db.query(SwingOrder).filter(SwingOrder.user_id == uid, SwingOrder.mode == 'live', SwingOrder.side == 'BUY',
                                         SwingOrder.status.in_(('placed', 'unconfirmed'))).all():
        tot += float(o.ref_price or 0) * int(o.qty or 0)
    return tot


_MANUAL_NO_HOLD = ('advice', 'skipped', 'expired', 'cancelled')


def _sell_hold(db: Session, uid: int, day: str, manual: bool = False):
    """The first sell of rebalance `day` that is not done, or None. A rebalance's buys wait while ANY of its sells
    has not filled - awaiting, queued, placed, rejected, unconfirmed, and also skipped or expired - so the
    portfolio never holds more than its 20 stocks or more than its swing target. A sell cancelled because the
    shares were no longer at the broker does not hold anything back."""
    for o in db.query(SwingOrder).filter(SwingOrder.user_id == uid, SwingOrder.day == day, SwingOrder.mode == 'live',
                                         SwingOrder.side == 'SELL').order_by(SwingOrder.id).all():
        if o.status == 'filled' or (o.status == 'cancelled' and o.error == NOT_HELD):
            continue
        if manual and o.status in _MANUAL_NO_HOLD:
            continue        # Manual: the owner decides which advice to follow; room and cash checks still apply
        return o
    return None


_HOLD_WHY = {'awaiting': 'is waiting for your confirmation', 'queued': 'has not been placed yet',
             'placed': 'has not filled yet', 'rejected': 'was rejected by the broker (check DDPI/eDIS with FYERS)',
             'unconfirmed': 'has no confirmed outcome', 'skipped': 'was skipped', 'expired': 'expired',
             'cancelled': 'was cancelled'}


def _place_user(db: Session, uid: int, orders: list, now) -> int:
    from . import broker_orders as bo
    u = db.get(User, uid)
    st = swing_settings(u) if u else {'mode': 'manual', 'share_pct': 0.0, 'share_saved': False}
    if u is None or account_mode(u) != 'live' or not swing_on(st):
        for o in orders:                                # switched off (or 0 %) since: nothing fires
            o.status = 'cancelled'
            o.error = ('Swing trading was switched off, its share set to 0 %, or the account left live mode, '
                       'before it was placed.')
        db.commit()
        return 0
    if not st['share_saved']:
        for o in orders:
            o.error = 'Save your own swing share in My settings; live orders wait until you do.'
        db.commit()
        return 0
    fig, why = account_figure(db, u, now=now)           # today's morning figure
    if fig is None:
        for o in orders:
            o.error = why
        db.commit()
        return 0
    orders = [o for o in orders if calendar_known(o.fill_day) or not _set_err(o, _calendar_msg(o.fill_day))]
    db.commit()
    if not orders:
        return 0
    app_id, token, broker = _broker_view(db, u)
    if not (app_id and token):
        for o in orders:
            o.error = 'Waiting for today\'s broker login.'
        db.commit()
        return 0
    if broker is None:
        for o in orders:
            o.error = 'Could not read your broker holdings; will retry.'
        db.commit()
        return 0
    reconcile_unconfirmed(db, u, app_id, token, now)
    sent = 0
    for o in [x for x in orders if is_sell(x.side)]:
        have = int(broker.get(o.symbol, 0))
        if have < 1:
            o.status, o.error = 'cancelled', NOT_HELD
            db.commit()
            continue
        if have < int(o.qty or 0):
            _note(o, f'reduced from {o.qty} to the {have} shares held at the broker')
            o.qty = have
            db.commit()
        sent += _send(db, o, app_id, token)
    buys = [x for x in orders if is_buy(x.side)]
    for o in buys:
        if int(broker.get(o.symbol, 0)) > 0:
            o.status, o.error = 'cancelled', 'Already held at the broker; not bought again.'
    db.commit()
    buys = [o for o in buys if o.status == 'queued']
    holds = {d: _sell_hold(db, uid, d, manual=st['mode'] == 'advise') for d in {o.day for o in buys}}
    for o in buys:
        h = holds[o.day]
        if h is not None:
            o.error = (f'Held back: the sell of {h.symbol.replace("NSE:", "").replace("-EQ", "")} {_HOLD_WHY.get(h.status, h.status)}. '
                       f'Buying before every sell of this rebalance has filled could take you past 20 stocks or your '
                       f'swing target.')
    db.commit()
    buys = [o for o in buys if holds[o.day] is None]
    if not buys:
        return sent
    try:
        bo.invalidate_funds(app_id)                     # a fresh read: sells may have just freed cash
        avail = float(bo.fetch_funds(app_id, token))
    except bo.OrderError as e:
        for o in buys:
            o.error = f'Could not read available funds: {str(e)[:80]}'
        db.commit()
        return sent
    target = swing_target(fig)                          # today's morning split: fixed for the day
    room = target - _committed(db, uid, broker)        # swing target not yet held (market value) or on its way
    cash = swing_cash_left(db, uid, fig, now.date().isoformat())   # never intraday's cash
    for o in buys:
        cost = float(o.qty or 0) * float(o.ref_price or 0)     # what the capital was sized on
        need = cost * FUNDS_BUFFER                            # cash to have for a market buy that gaps up
        if need > avail or cost > room + 0.01 or cost > cash + 0.01:
            o.error = (f'Waiting for funds: needs about ₹{need:,.0f}; available at FYERS ₹{avail:,.0f}; swing cash left '
                       f'today ₹{max(0.0, cash):,.0f} (80% of today\'s sale proceeds counted); room left in the swing target (₹{target:,.0f}, '
                       f'{float(fig.get("swing_share_pct") or 0):g}% of this morning\'s account) ₹{max(0.0, room):,.0f}.')
            db.commit()
            continue
        if _send(db, o, app_id, token):
            avail -= need
            room -= cost
            cash -= cost
            sent += 1
    return sent


def place_queued_live(db: Session, now) -> int:
    """Place every queued LIVE order whose fill day has come. Per user: re-check against the broker's delivery
    holdings (sell at most what is there; never buy what is already there); sells first; a rebalance's buys only
    once EVERY one of its sells has filled (see _sell_hold), and within min(swing target minus what swing already
    holds at market value or has on its way, the broker's available funds). Each user is isolated from the
    others' errors."""
    today = now.date().isoformat()
    rows = (db.query(SwingOrder).filter(SwingOrder.mode == 'live', SwingOrder.status == 'queued',
                                        SwingOrder.fill_day <= today).order_by(SwingOrder.id).all())
    return sum(_isolated('placing', uid, lambda uid=uid, orders=orders: _place_user(db, uid, orders, now), db)
               for uid, orders in _by_user(rows).items())


def _set_err(o: SwingOrder, msg: str) -> bool:
    o.error = msg
    return True


def _sync_one(db: Session, o: SwingOrder, book: dict, by_tag: dict, closed: bool) -> tuple[int, bool]:
    changed = 0
    if not o.broker_order_id and by_tag.get(_tag(o)):
        o.broker_order_id = by_tag[_tag(o)]
        _note(o, f'found at the broker by tag: {o.broker_order_id}')
        if o.status == 'unconfirmed':
            o.status, o.error = 'placed', None
        changed += 1
    info = book.get(o.broker_order_id) if o.broker_order_id else None
    if info is None:
        if o.status == 'placed' and not o.broker_order_id and o.sent_at and \
                (datetime.utcnow() - o.sent_at).total_seconds() > UNCONFIRMED_GRACE_SECONDS:
            o.status = 'unconfirmed'
            o.error = ('Sent with no reply and not in the broker\'s order book. It is looked for again until '
                       'the close; if it is not found, check FYERS and settle it on the Swing page.')
            db.commit()
            _alert_unconfirmed(db, o)
            changed += 1
        return changed, False
    fq = int(info.get('filled_qty') or 0)
    try:
        raw = int(info.get('raw_status')) if info.get('raw_status') is not None else None
    except (TypeError, ValueError):
        raw = None
    # The DAY order ended with nothing traded (e.g. the stock sat at its circuit all day): tried again at the next
    # session, as the model carries its own unfilled orders - but ONLY when FYERS says Expired (7), or it is still
    # Pending after 15:32. A 0-fill Canceled (1) is the OWNER's cancel whenever it is seen: the docs give no field
    # saying who cancelled (fyers.in/api-docs/v3/api/trading/order-book/get-orders), the app never cancels a swing
    # order, and resending what the owner cancelled by hand (e.g. at 15:29) would sell a stock he chose to keep. It is
    # booked cancelled, alerted once, and the Swing page offers a one-tap Re-place. (Which code FYERS really shows for
    # an unfilled DAY order after the close must be confirmed on the account: if it is 1, such orders are not carried.)
    ended = fq == 0 and (raw == 7 or (closed and info.get('status') == 'pending'))
    if ended and _can_carry(db, o):
        _carry(o, f'FYERS order {o.broker_order_id} ended unfilled'
                  + (' (expired)' if raw == 7 else ' at the close'))
        o.broker_order_id, o.sent_at, o.status = None, None, 'queued'
        return changed + 1, False
    if _apply_broker_status(o, info.get('status'), fq, info.get('traded_price'), closed=closed):
        if o.status == 'rejected':
            db.commit()
            _alert_rejected(db, o)
        elif o.status == 'cancelled' and o.error == 'Cancelled at the broker.':
            db.commit()
            _alert_cancelled(db, o)
        return changed + 1, o.status == 'filled'
    return changed, False


def _sync_user(db: Session, uid: int, orders: list, closed: bool) -> int:
    from . import broker_orders as bo
    from .order_engine import _live_creds
    u = db.get(User, uid)
    app_id, token = _live_creds(db, u) if u else (None, None)
    if not (app_id and token):
        return 0
    try:
        book = bo.fetch_orderbook(app_id, token, protective=False)
    except bo.OrderError:
        return 0
    by_tag = _tags_in_book(book)
    changed, moved = 0, False
    for o in orders:
        try:
            c, m = _sync_one(db, o, book, by_tag, closed)
            changed += c; moved = moved or m
            db.commit()
        except Exception as e:                          # one odd order-book row must not stop the others
            db.rollback()
            print(f'[swing] sync of order {o.id} failed: {type(e).__name__}')
    if moved:
        bo.invalidate_funds(app_id)
    return changed


def sync_live(db: Session, now=None) -> int:
    """Read each user's order book and record fills / rejections of their placed LIVE swing orders (and of
    today's unconfirmed ones). An order whose reply was lost is matched by its tag sw<id>; one still missing
    after a grace period is marked 'unconfirmed', never assumed rejected. After the close an order still
    pending is final: its filled part is booked and the rest closed. Each user (and order) is isolated."""
    now = now or _now()
    today, hhmm = _stamp(now)
    closed = hhmm >= CLOSE_BOOK_AT
    rows = [o for o in db.query(SwingOrder).filter(SwingOrder.mode == 'live',
                                                   SwingOrder.status.in_(('placed', 'unconfirmed'))).all()
            if o.status == 'placed' or o.fill_day == today]
    return sum(_isolated('sync', uid, lambda uid=uid, orders=orders: _sync_user(db, uid, orders, closed), db)
               for uid, orders in _by_user(rows).items())


def _reconcile_user(db: Session, uid: int, now) -> int:
    from .order_engine import _live_creds
    u = db.get(User, uid)
    if u is None:
        return 0
    today = now.date().isoformat()
    for o in db.query(SwingOrder).filter(SwingOrder.user_id == uid, SwingOrder.mode == 'live',
                                         SwingOrder.status == 'unconfirmed').all():
        if today > lookup_until(o) and _REMIND_MARK not in (o.note or ''):
            _note(o, _REMIND_MARK)                      # automatic lookups have ended: one reminder
            db.commit()
            try:
                from . import notifications
                notifications.notify_trade_alert(db, u, f'Reminder: swing {_side_label(o)} {o.qty} '
                                                 f'{o.symbol.replace("NSE:", "").replace("-EQ", "")} is still unconfirmed and '
                                                 f'is no longer looked up automatically. Check FYERS and settle it on the Swing page.')
            except Exception:
                pass
    app_id, token = _live_creds(db, u)
    return reconcile_unconfirmed(db, u, app_id, token, now) if app_id and token else 0


def _reconcile_all(db: Session, now=None) -> int:
    now = now or _now()
    uids = {o.user_id for o in db.query(SwingOrder).filter(SwingOrder.mode == 'live',
                                                            SwingOrder.status == 'unconfirmed').all()}
    return sum(_isolated('reconcile', uid, lambda uid=uid: _reconcile_user(db, uid, now), db) for uid in uids)


def run_execution(db: Session, now=None) -> dict:
    """One execution pass (the scheduler calls this every few minutes on trading days, 09:20-15:35). Only one
    pass runs at a time across pods (the 'swing-exec' lease) and within this process (a lock)."""
    from radar.utils import is_market_day
    from .models import EngineLease
    from .order_engine import _hold_lease
    now = now or _now()
    _day, hhmm = _stamp(now)
    check = is_market_day(now.date()) and DAILY_CHECK_FROM <= hhmm <= SYNC_UNTIL and _daily_check_due(db, _day)
    if not check and not db.query(SwingOrder.id).filter(SwingOrder.status.in_(ACTIVE + ('unconfirmed', 'advice'))).first():
        return {'idle': True}
    if not _exec_lock.acquire(blocking=False):
        return {'busy': True}
    holder = f'{socket.gethostname()}:{threading.get_ident()}'
    try:
        if not _hold_lease(db, holder, name=_LEASE, ttl=300):
            return {'busy': True}
        out = {'expired': _isolated('expiry', '-', lambda: expire_due(db, now), db)}
        trading = is_market_day(now.date())
        window = trading and EXEC_FROM <= hhmm <= SYNC_UNTIL
        out['reconciled'] = _reconcile_all(db, now) if window else 0
        out['sent'] = place_queued_live(db, now) if trading and EXEC_FROM <= hhmm < PLACE_UNTIL else 0
        out['synced'] = sync_live(db, now) if window else 0
        out['broker_checks'] = daily_broker_check(db, now) if check else 0
        return out
    finally:
        try:
            db.query(EngineLease).filter(EngineLease.name == _LEASE, EngineLease.holder == holder).delete(
                synchronize_session=False)
            db.commit()
        except Exception:
            db.rollback()
        _exec_lock.release()


# ---------------------------------------------------------------------------------------------------------
# view (API)
# ---------------------------------------------------------------------------------------------------------
def _starts_tomorrow(db: Session, user: User, fig: dict) -> str:
    """Swing is on, but the live figure in force was taken while it was off (0 % target): say exactly what that
    means for the rebalances."""
    pf = _get(db, 'portfolio') or {}
    pend = pf.get('pending') or {}
    msg = (f"Swing is on, but the account figure of {fig.get('day')} was taken with swing off, so swing's target "
           f"for that day is ₹0. Swing starts with tomorrow morning's account figure.")
    if pend.get('decided') and not pend.get('tries') and pend['decided'] >= (fig.get('day') or '') and \
            not db.query(SwingOrder.id).filter(SwingOrder.user_id == user.id, SwingOrder.day == pend['decided']).first():
        nxt = next_rebalance_day({**pf, 'pending': None, 'since_rebalance': 0, 'curve': [[pend['decided']]]})
        return (msg + f" The rebalance decided on {pend['decided']} was sized from that figure, so it buys nothing "
                f"for you; your first buys come at the next rebalance, expected to be decided on {nxt}"
                f" (filled at the next open).")
    nxt = next_rebalance_day(pf)
    return msg + (f" Your first buys come at the next rebalance, expected to be decided on {nxt} (filled at the next "
                  f"open)." if nxt else " Your first buys come at the next rebalance.")


def user_view(db: Session, user: User) -> dict:
    st = swing_settings(user)
    acct = account_mode(user)
    cache: dict = {}

    snap = None
    if acct == 'live':
        snap = _get(db, f'broker:{user.id}')            # the last broker read by a swing job (no call here)
    ledger = holdings(db, user.id, acct)
    broker = stored_broker_cap(db, user.id, ledger) if acct == 'live' else None
    short = [{'symbol': sym, 'app_qty': h['qty'], 'broker_qty': int((broker or {}).get(sym, 0))}
             for sym, h in sorted(ledger.items()) if broker is not None and int(broker.get(sym, 0)) < h['qty']]
    today_ = _now().date().isoformat()
    credit = [x for x in short if acct == 'live' and _recent_adj(db, user.id, x['symbol'], today_)]
    outside = [x for x in short if x not in credit]

    def table(m):
        out = []
        rows = capped_holdings(ledger, broker) if m == acct else holdings(db, user.id, m)
        for sym, h in sorted(rows.items()):
            last, last_day = _last_close(db, sym, cache)
            last = last or h['avg']
            value = h['qty'] * last
            pnl = (last - h['avg']) * h['qty'] - h['cost']
            out.append({'symbol': sym, 'qty': h['qty'], 'avg': round(h['avg'], 2), 'last': last, 'last_day': last_day,
                        'since': h['since'], 'value': round(value, 2), 'cost': round(h['cost'], 2),
                        'pnl': round(pnl, 2),
                        'pct': round((last / h['avg'] - 1) * 100, 2) if h['avg'] else None})
        return out
    live_login = False
    try:
        from . import scanners
        own = scanners._own_broker(db, user)
        live_login = bool(own and own.token_enc and scanners._token_is_fresh_today(own))
    except Exception:
        pass
    orders = (db.query(SwingOrder).filter(SwingOrder.user_id == user.id)
              .order_by(SwingOrder.id.desc()).limit(100).all())
    other = 'paper' if acct == 'live' else 'live'
    fig, why = account_figure(db, user, latest=True)
    account = None
    if fig is not None:
        tgt = swing_target(fig)
        value = float(fig.get('swing_value') or 0)
        today = _now().date().isoformat()
        account = {'day': fig.get('day'), 'source': fig.get('source'), 'cash_sod': fig.get('cash_sod'),
                   'total': fig.get('total'), 'swing_value': value, 'swing_target': round(tgt, 2),
                   'share_pct': fig.get('swing_share_pct'),
                   'swing_reserved': fig.get('swing_reserved'), 'intraday': fig.get('intraday'),
                   'today': fig.get('day') == today,
                   'swing_cash_left': (round(max(0.0, swing_cash_left(db, user.id, fig, today)), 2)
                                       if acct == 'live' and fig.get('day') == today else None)}
    blockers = []
    if st['mode'] in ('semi', 'auto') and st['share_pct'] <= 0:
        blockers.append('Your swing share is 0 % in My settings, so no swing orders are prepared (paper or live).')
    blocked = _get(db, f'blocked:{user.id}') if acct == 'live' else None
    if isinstance(blocked, dict) and blocked.get('day') and not db.query(SwingOrder.id).filter(
            SwingOrder.user_id == user.id, SwingOrder.day == blocked['day']).first():
        blockers.append(f"Rebalance of {blocked['day']} not prepared: no account figure since "
                        f"{blocked.get('since') or 'ever'} (it is taken each morning after your broker login; a "
                        f"rebalance may use one at most {MAX_FIGURE_AGE_DAYS} trading days old).")
    owed = _get(db, 'restated_users')
    if isinstance(owed, dict) and owed and any(s_ in ledger for s_ in owed):
        blockers.append('A split/bonus in ' + ', '.join(sorted(s_.replace('NSE:', '').replace('-EQ', '') for s_ in owed
                                                               if s_ in ledger))
                        + ' could not be applied to your swing holdings yet (it is retried after each daily refresh); '
                          'their share count and average may be shown in old terms until then.')
    missed = _get(db, 'missed')
    if swing_on(st) and isinstance(missed, dict) and missed.get('decided') and not db.query(SwingOrder.id).filter(
            SwingOrder.user_id == user.id, SwingOrder.day == missed['decided']).first():
        last = (db.query(SwingOrder.day).filter(SwingOrder.user_id == user.id).order_by(SwingOrder.day.desc()).first())
        if last is None or last[0] < missed['decided']:
            blockers.append(f"The model's rebalance decided on {missed['decided']} was processed late (the daily price "
                            f"refresh did not complete that evening), after its fill day's open, so no orders were "
                            f"prepared for you. Your holdings are brought back in line at the next rebalance.")
    if acct == 'live' and swing_on(st) and fig is not None and not float(fig.get('swing_target') or 0):
        blockers.append(_starts_tomorrow(db, user, fig))
    if acct == 'live' and swing_on(st):
        if not st['share_saved']:
            blockers.append('Live swing orders need a swing share you saved yourself in My settings.')
        if fig is None:
            blockers.append(why)
        nxt = next_trading_day(_now().date().isoformat())
        if not calendar_known(nxt):
            blockers.append(_calendar_msg(nxt))
    return {'exec_mode': st['mode'], 'share_pct': st['share_pct'], 'share_saved': st['share_saved'],
            'account': account,
            'account_mode': acct, 'broker_login_today': live_login, 'live_blockers': blockers,
            'holdings': table(acct), 'other_mode': other, 'other_holdings': table(other),
            'sold_outside': outside, 'credit_pending': credit, 'broker_checked_at': (snap or {}).get('at') if isinstance(snap, dict) else None,
            'realized': realized(db, user.id, acct),
            'orders': [{**o.public(), 'can_replace': o.status in REPLACEABLE and swing_on(st) and o.mode == acct
                        and replace_block(db, o) is None} for o in orders],
            'awaiting': sum(1 for o in orders if o.status == 'awaiting'),
            'advice': sum(1 for o in orders if o.status == 'advice'),
            'unconfirmed': sum(1 for o in orders if o.status == 'unconfirmed'),
            'deadline': PLACE_UNTIL, 'exec_from': EXEC_FROM}
