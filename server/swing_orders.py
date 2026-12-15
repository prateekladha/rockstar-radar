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

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from .models import AccountDay, SwingBars, SwingOrder, User
from .swing import _get, _put   # noqa: F401  (_get is also read by server/capital.py through this module)

MODES = ('manual', 'semi', 'auto')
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
IN_FLIGHT = ACTIVE + ('unconfirmed',)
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
    """True when the app's NSE holiday list (radar.utils._HOLIDAYS) covers `day`'s year. Without it, a
    holiday looks like a trading day; live orders for such a day are refused."""
    from radar.utils import _HOLIDAYS
    return any(k[:4] == str(day)[:4] for k in _HOLIDAYS)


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
    return st['mode'] in ('semi', 'auto') and st['share_pct'] > 0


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
        if o.side == 'SELL' and o.status == 'filled':
            tot += SAME_DAY_SALE_CREDIT * float(o.fill_price or o.ref_price or 0) * int(o.filled_qty or o.qty or 0)
        elif o.side == 'BUY' and o.status == 'filled':
            tot -= float(o.fill_price or o.ref_price or 0) * int(o.filled_qty or o.qty or 0)
        elif o.side == 'BUY' and o.status in ('placed', 'unconfirmed'):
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
        if o.side == 'BUY':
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


def _broker_view(db: Session, user: User):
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
        _put(db, f'broker:{user.id}', {'at': datetime.utcnow().isoformat(), 'holdings': held})
    except Exception:
        db.rollback()
    return app_id, token, held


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
        values = {'status': 'filled', 'filled_qty': q, 'fill_price': px, 'filled_at': datetime.utcnow(), 'error': None,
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
        if db.query(SwingOrder.id).filter(SwingOrder.user_id == u.id, SwingOrder.day == day).first():
            continue                                    # already generated for this decision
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
        status = 'awaiting' if mode == 'semi' else 'queued'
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
        if mode == 'semi':
            try:
                from . import notifications
                notifications.notify_swing_awaiting(db, u, n=len(rows), fill_day=fill_day, live=acct == 'live')
            except Exception:
                pass
    return made


# ---------------------------------------------------------------------------------------------------------
# paper fills (after each recompute)
# ---------------------------------------------------------------------------------------------------------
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
    for o in sorted(rows, key=lambda r: (r.side != 'SELL', r.id)):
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
        if o.side == 'SELL':
            qty = min(qty, int(holdings(db, o.user_id, 'paper').get(o.symbol, {}).get('qty', 0)))
            if qty <= 0:
                o.status, o.error = 'cancelled', 'Nothing held to sell.'
                n += 1
                continue
        price = float(bar[1])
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


def _claim_awaiting(db: Session, o: SwingOrder, values: dict) -> None:
    """Move an awaiting order on ATOMICALLY (UPDATE ... WHERE status='awaiting'): a double tap, or a confirm
    racing a skip or the expiry, changes it exactly once."""
    n = (db.query(SwingOrder).filter(SwingOrder.id == o.id, SwingOrder.status == 'awaiting')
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
        raise SwingError('Swing trading is set to Off in My settings; switch it to Semi or Auto first.')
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
    _claim_awaiting(db, o, {'status': 'skipped', 'note': 'skipped by you'})
    return o


# ---------------------------------------------------------------------------------------------------------
# live execution (scheduler, trading days 09:20-15:35)
# ---------------------------------------------------------------------------------------------------------
def expire_due(db: Session, now) -> int:
    """awaiting (any mode) and queued LIVE orders not done by 15:00 on the fill day expire; a live order that
    was sent but whose outcome the broker never showed on its fill day becomes 'unconfirmed' (it is then
    checked against the broker's holdings before being treated as not filled)."""
    today = now.date().isoformat()
    n = 0
    unknown: list = []
    for o in db.query(SwingOrder).filter(SwingOrder.status.in_(ACTIVE)).all():
        if o.status == 'awaiting' and _deadline_passed(o, now):
            o.status, o.error = 'expired', f'Not confirmed by {PLACE_UNTIL} on {o.fill_day}.'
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
            notifications.notify_trade_alert(db, u, f'Swing {o.side} {o.qty} {o.symbol.replace("NSE:", "").replace("-EQ", "")}: '
                                             f'the broker never confirmed this delivery order. Check your FYERS orders and '
                                             f'settle it on the Swing page.')
    except Exception:
        pass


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
        o.broker_order_id = bo.place_delivery_order(app_id, token, symbol=o.symbol, side=o.side, qty=int(o.qty),
                                                    order_tag=f'sw{o.id}')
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


def _sell_hold(db: Session, uid: int, day: str):
    """The first sell of rebalance `day` that is not done, or None. A rebalance's buys wait while ANY of its sells
    has not filled - awaiting, queued, placed, rejected, unconfirmed, and also skipped or expired - so the
    portfolio never holds more than its 20 stocks or more than its swing target. A sell cancelled because the
    shares were no longer at the broker does not hold anything back."""
    for o in db.query(SwingOrder).filter(SwingOrder.user_id == uid, SwingOrder.day == day, SwingOrder.mode == 'live',
                                         SwingOrder.side == 'SELL').order_by(SwingOrder.id).all():
        if o.status == 'filled' or (o.status == 'cancelled' and o.error == NOT_HELD):
            continue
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
    for o in [x for x in orders if x.side == 'SELL']:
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
    buys = [x for x in orders if x.side == 'BUY']
    for o in buys:
        if int(broker.get(o.symbol, 0)) > 0:
            o.status, o.error = 'cancelled', 'Already held at the broker; not bought again.'
    db.commit()
    buys = [o for o in buys if o.status == 'queued']
    holds = {d: _sell_hold(db, uid, d) for d in {o.day for o in buys}}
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
    if not o.broker_order_id and by_tag.get(f'sw{o.id}'):
        o.broker_order_id = by_tag[f'sw{o.id}']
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
    if _apply_broker_status(o, info.get('status'), int(info.get('filled_qty') or 0),
                            info.get('traded_price'), closed=closed):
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
    by_tag = {v.get('tag'): bid for bid, v in book.items() if v.get('tag')}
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
                notifications.notify_trade_alert(db, u, f'Reminder: swing {o.side} {o.qty} '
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
    if not db.query(SwingOrder.id).filter(SwingOrder.status.in_(ACTIVE + ('unconfirmed',))).first():
        return {'idle': True}
    if not _exec_lock.acquire(blocking=False):
        return {'busy': True}
    holder = f'{socket.gethostname()}:{threading.get_ident()}'
    try:
        if not _hold_lease(db, holder, name=_LEASE, ttl=300):
            return {'busy': True}
        out = {'expired': _isolated('expiry', '-', lambda: expire_due(db, now), db)}
        _day, hhmm = _stamp(now)
        trading = is_market_day(now.date())
        window = trading and EXEC_FROM <= hhmm <= SYNC_UNTIL
        out['reconciled'] = _reconcile_all(db, now) if window else 0
        out['sent'] = place_queued_live(db, now) if trading and EXEC_FROM <= hhmm < PLACE_UNTIL else 0
        out['synced'] = sync_live(db, now) if window else 0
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
    broker = (snap or {}).get('holdings') if isinstance(snap, dict) else None
    ledger = holdings(db, user.id, acct)
    outside = [{'symbol': sym, 'app_qty': h['qty'], 'broker_qty': int((broker or {}).get(sym, 0))}
               for sym, h in sorted(ledger.items()) if broker is not None and int(broker.get(sym, 0)) < h['qty']]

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
            'sold_outside': outside, 'broker_checked_at': (snap or {}).get('at') if isinstance(snap, dict) else None,
            'realized': realized(db, user.id, acct),
            'orders': [o.public() for o in orders],
            'awaiting': sum(1 for o in orders if o.status == 'awaiting'),
            'unconfirmed': sum(1 for o in orders if o.status == 'unconfirmed'),
            'deadline': PLACE_UNTIL, 'exec_from': EXEC_FROM}
