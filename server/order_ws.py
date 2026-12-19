"""Real-time order sync via the FYERS Order WebSocket (#10 tight OCO, #13 near-real-time broker sync).

The SDK's `order_ws.FyersOrderSocket` (wss://socket.fyers.in/trade/v3) pushes order-status changes the
instant they happen. An event for one of the user's orders flags that user for a sync on the engine's very
next pass (instead of up to ~20s later); a full-size stop/target leg fill also cancels its sibling (OCO) at once.

This is an ACCELERATOR, not a replacement, and it never writes a row: the REST `_sync_live` reconciler is the
single owner of every row's status, quantity and prices (audit L-A2). If the socket drops, misses a message,
or isn't connected, nothing is lost - the poll does the same work on its own cadence.

`apply_order_event` is pure w.r.t. the socket and unit-tested. The socket plumbing (connect /
subscribe / per-user lifecycle) is thin and delegates to it; the exact `access_token` form and message
envelope are the only things a live connection must confirm (noted inline).
"""
from __future__ import annotations

import threading
import tempfile

from .models import Order, User

# The FYERS SDK writes its log under log_path (empty -> the CWD, which is /app and NOT writable by the
# non-root container user -> PermissionError that kills the socket). Point it at the temp dir, like
# broker_orders._model does for the REST client.
_WS_LOG_DIR = tempfile.gettempdir()

# FYERS order status ints (orderbook + order websocket): see broker_orders._FY_STATUS.
_FILLED, _CANCELLED, _REJECTED = 2, 1, 5


def apply_order_event(db, user: User, app_id: str, token: str, ev: dict) -> bool:
    """React to ONE FYERS order-update event. The socket NEVER writes a row (audit L-A2, 2026-12-18): an event's
    quantity and price are not FYERS's order book (a fill could open the position at the ROW's size and price, not
    what FYERS filled; a leg fill could close it at the ROW's stop price). The REST poll - `_resolve_entry` /
    `_sync_open`, from the order book and the trade book - is the SINGLE owner of a row's status, quantity and
    prices. An event for one of this user's orders only asks the engine to sync this user on its very next pass.

    One broker action is kept, because it needs no row change and only ever removes risk: when a stop/target leg
    that covers the WHOLE position reports FILLED, its sibling is cancelled at once (OCO), so it cannot fill into a
    reverse position before the poll closes the row. Returns True when the event was one of ours."""
    oid = str(ev.get('id') or '')
    if not oid:
        return False
    status = ev.get('status')
    from .order_engine import _BOOK_URGENT, _OWN_CANCELS, _SOCKET_OCO, _mono   # lazy: avoid an import cycle

    # 1) Is this our ENTRY order?
    o = db.query(Order).filter_by(user_id=user.id, broker_order_id=oid).first()
    if o is not None:
        if o.status != 'pending' or status not in (_FILLED, _CANCELLED, _REJECTED):
            return False   # already advanced (the poll got there first), or nothing final yet
        _BOOK_URGENT.add(user.id)      # the poll opens it (FYERS's size, the trade book's price) and places its legs
        return True

    # 2) Is this a protective LEG of an open position?
    if status != _FILLED:
        return False
    leg = (db.query(Order)
           .filter(Order.user_id == user.id, Order.status == 'open',
                   (Order.stop_order_id == oid) | (Order.target_order_id == oid)).first())
    if leg is None:
        return False
    _BOOK_URGENT.add(user.id)          # the poll books the fill at its real price and closes the row
    # OCO only for a leg that covers the WHOLE position and says it filled all of it. After a part fill the sizes
    # differ (the stop was resized, shares were booked); the REST poll owns that.
    ev_qty, ev_filled = ev.get('qty'), ev.get('filledQty')
    if (leg.booked_qty or 0) or not ev_qty or int(ev_qty) != int(leg.qty or 0) \
            or (ev_filled is not None and int(ev_filled or 0) != int(leg.qty or 0)):
        return True
    if 'STOP RESIZE FAILED' in (leg.note or ''):
        return True    # the stop was left larger than the position: only the poll can account for that fill
    sibling = leg.target_order_id if leg.stop_order_id == oid else leg.stop_order_id
    from .order_engine import _pass_must_stop
    if sibling and _pass_must_stop():
        # This process no longer (surely) holds the engine lease: an event already in flight must not act. The
        # engine that holds the lease cancels the sibling from its own socket / REST poll.
        return True
    if sibling:
        from .broker_orders import cancel_live_order, OrderError
        # Recorded BEFORE the call: ours (the poll must not read it as a broker refusal), and cancelled because its
        # partner FILLED - so the poll must not re-place it while its order book still lags this push (review R1b:
        # a new target SELL on a flat account). order_engine._socket_oco_hold reads it.
        _OWN_CANCELS.add(sibling)
        _SOCKET_OCO[sibling] = (oid, _mono())
        try:
            cancel_live_order(app_id, token, sibling)   # OCO: the other leg must go, now
        except OrderError:
            _OWN_CANCELS.discard(sibling); _SOCKET_OCO.pop(sibling, None)
            # the poll cancels it when it closes the row; the closed-row sweep retries until it is dead
    return True


class OrderSocketManager:
    """Keeps at most one live Order WebSocket per user (FYERS allows one connection per app). Thread-safe;
    each socket runs on its own daemon thread and reconciles via apply_order_event on a fresh DB session."""
    def __init__(self) -> None:
        self._socks: dict[int, tuple] = {}   # user_id -> (socket, app_id)
        self._lock = threading.Lock()

    def ensure(self, user_id: int, app_id: str, token: str) -> None:
        with self._lock:
            cur = self._socks.get(user_id)
            if cur and cur[1] == app_id:
                return   # already connected for this app
            if cur:
                self._close(user_id)   # app changed -> reconnect
            self._connect(user_id, app_id, token)

    def stop(self, user_id: int) -> None:
        with self._lock:
            self._close(user_id)

    def active_users(self) -> set[int]:
        with self._lock:
            return set(self._socks)

    # --- internals (hold the lock) ---
    def _connect(self, user_id: int, app_id: str, token: str) -> None:
        from fyers_apiv3.FyersWebsocket import order_ws
        # Auth: the model client uses "<app_id>:<token>"; the general socket header is "<appId:accessToken>".
        # We pass the same combined form — a live connection must confirm this (403 on a wrong token).
        access = f'{app_id}:{token}'
        holder: dict = {}

        def on_connect():
            # Docs (general-socket): subscribe inside on_connect, THEN call keep_running() here.
            try:
                holder['sock'].subscribe(data_type='OnOrders')
                holder['sock'].keep_running()
            except Exception as e:
                print(f'order-ws subscribe failed (user {user_id}): {e}')

        def on_orders(message):
            self._on_orders(user_id, app_id, token, message)

        sock = order_ws.FyersOrderSocket(
            access_token=access, write_to_file=False, log_path=_WS_LOG_DIR,
            on_connect=on_connect, on_close=lambda m=None: None,
            on_error=lambda e=None: print(f'order-ws error (user {user_id}): {e}'),
            on_orders=on_orders)
        holder['sock'] = sock
        threading.Thread(target=sock.connect, name=f'order-ws-{user_id}', daemon=True).start()
        self._socks[user_id] = (sock, app_id)

    def _close(self, user_id: int) -> None:
        cur = self._socks.pop(user_id, None)
        if not cur:
            return
        try:
            cur[0].close_connection()
        except Exception:
            pass

    def _on_orders(self, user_id: int, app_id: str, token: str, message) -> None:
        # The SDK delivers the parsed event under the 'orders' key; the raw socket uses other key names,
        # so accept a few shapes. A live message confirms the exact envelope.
        ev = None
        if isinstance(message, dict):
            ev = message.get('orders') or (message if 'id' in message else None)
        if not ev:
            return
        # One line per event (no secrets): proves which orders reach the socket - including ones placed by hand
        # in the FYERS app (source M mobile / W web) - and records the real field names.
        try:
            print(f"order-ws event (user {user_id}): {ev.get('symbol')} side={ev.get('side')} qty={ev.get('qty')} "
                  f"status={ev.get('status')} source={ev.get('source')} tag={ev.get('orderTag')} "
                  f"filled={ev.get('filledQty')}")
        except Exception:
            pass
        # Any order on the account - the app's or one placed by hand in the FYERS app - may have moved the
        # balance and the positions: drop the cached funds/positions (debounced, no broker call here) so the
        # next on-demand read before an entry, and the engine's next positions read, are fresh.
        try:
            from .broker_orders import funds_changed
            funds_changed(app_id)
        except Exception:
            pass
        from .db import SessionLocal
        db = SessionLocal()
        try:
            user = db.get(User, user_id)
            if user is not None:
                apply_order_event(db, user, app_id, token, ev)
        except Exception as e:
            print(f'order-ws reconcile failed (user {user_id}): {e}')
        finally:
            db.close()


_MANAGER = OrderSocketManager()


def sync_order_sockets(db) -> int:
    """Keep exactly one Order WebSocket per user who is in LIVE mode with a fresh broker token; disconnect
    the rest (went paper, token expired). Called periodically by the engine. Returns the live socket count.
    Never raises — a per-user failure is logged and the REST reconciler remains the backstop."""
    from . import scanners
    from .crypto import decrypt
    want: set[int] = set()
    for u in db.query(User).all():
        if getattr(u, 'trading_mode', 'paper') != 'live' or u.sim_enabled:
            continue
        try:
            own = scanners._own_broker(db, u)
            if not own or not own.token_enc or not scanners._token_is_fresh_today(own):
                continue
            token = decrypt(own.token_enc)
            if not token:
                continue
            _MANAGER.ensure(u.id, own.app_id, token)
            want.add(u.id)
        except Exception as e:
            print(f'order-ws connect failed (user {u.id}): {e}')
    for uid in (_MANAGER.active_users() - want):
        _MANAGER.stop(uid)
    return len(want)
