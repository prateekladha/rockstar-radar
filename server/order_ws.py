"""Real-time order sync via the FYERS Order WebSocket (#10 tight OCO, #13 near-real-time broker sync).

The SDK's `order_ws.FyersOrderSocket` (wss://socket.fyers.in/trade/v3) pushes order-status changes the
instant they happen; we apply each to the matching local Order immediately — an entry fill places the
protective legs, and a stop/target leg fill closes the position and cancels its sibling (OCO) within a
tick instead of up to ~20s later.

This is an ACCELERATOR, not a replacement: the REST `_sync_live` reconciler keeps running as the
backstop, so if the socket drops, misses a message, or isn't connected, state is still corrected on the
next poll. That makes the feature safe to ship ahead of a live smoke-test — it can only make sync
faster, never less correct.

`apply_order_event` is pure w.r.t. the socket and fully unit-tested. The socket plumbing (connect /
subscribe / per-user lifecycle) is thin and delegates to it; the exact `access_token` form and message
envelope are the only things a live connection must confirm (noted inline).
"""
from __future__ import annotations

import threading
import tempfile
from datetime import datetime

from .models import Order, User

# The FYERS SDK writes its log under log_path (empty -> the CWD, which is /app and NOT writable by the
# non-root container user -> PermissionError that kills the socket). Point it at the temp dir, like
# broker_orders._model does for the REST client.
_WS_LOG_DIR = tempfile.gettempdir()

# FYERS order status ints (orderbook + order websocket): see broker_orders._FY_STATUS.
_FILLED, _CANCELLED, _REJECTED = 2, 1, 5


def apply_order_event(db, user: User, app_id: str, token: str, ev: dict) -> bool:
    """Apply ONE FYERS order-update event to the matching local Order. Handles the entry order (fill ->
    open + protective legs; cancel/reject -> status) and the protective legs (a stop/target fill -> OCO
    close + cancel the sibling). Returns True if something changed and was committed. Idempotent: a
    repeat event for an already-advanced order is a no-op. Safe from the socket thread (own session)."""
    oid = str(ev.get('id') or '')
    if not oid:
        return False
    status = ev.get('status')
    traded = ev.get('tradedPrice') or ev.get('tradePrice') or ev.get('price_traded')

    # 1) Is this our ENTRY order?
    o = db.query(Order).filter_by(user_id=user.id, broker_order_id=oid).first()
    if o is not None:
        if o.status != 'pending':
            return False   # already advanced (poll or an earlier event got there first)
        if status == _FILLED:
            o.status = 'open'
            o.fill_price = traded or o.entry
            o.filled_at = datetime.utcnow()
            # NB: we deliberately DO NOT place the protective legs here. The REST _sync_live poll is the
            # SINGLE owner of leg placement (it has an "open + no stop_order_id -> place" branch). If both
            # this socket thread and the poll placed legs — each on its own DB session, both seeing the
            # fill before either commits — we'd get TWO stop orders at the broker, the untracked one able
            # to open a reverse position after the exit. Marking the fill here (fast UI/sync) with the poll
            # owning legs keeps leg placement single-threaded, and the protection timing is unchanged (the
            # poll would place the leg on the same pass it detected the fill anyway).
            db.commit()
            return True
        if status == _CANCELLED:
            if int(ev.get('filledQty') or 0) > 0:
                return False   # part-filled then cancelled = a real position: the poll opens + protects it
            o.status = 'cancelled'; db.commit(); return True
        if status == _REJECTED:
            o.status = 'rejected'; db.commit(); return True
        return False

    # 2) Is this a protective LEG of an open position?
    if status != _FILLED:
        return False
    leg = (db.query(Order)
           .filter(Order.user_id == user.id, Order.status == 'open',
                   (Order.stop_order_id == oid) | (Order.target_order_id == oid)).first())
    if leg is None:
        return False
    # Only a leg that covers the WHOLE position is closed from the push. After a part fill the sizes differ
    # (the stop was resized, shares were booked); the REST poll owns that accounting.
    ev_qty = ev.get('qty')
    if (leg.booked_qty or 0) or (ev_qty and int(ev_qty) != int(leg.qty or 0)):
        return False
    if 'STOP RESIZE FAILED' in (leg.note or ''):
        return False   # the stop was left larger than the position: only the poll can account for that fill
    from .order_engine import mark_closed          # lazy: avoid import cycle
    from .broker_orders import cancel_live_order, OrderError
    if leg.stop_order_id == oid:
        mark_closed(leg, traded or leg.stop, note='Stopped out (protective stop leg, live push).', reason='stop')
        sibling = leg.target_order_id
    else:
        mark_closed(leg, traded or leg.target, note='Target hit (protective target leg, live push).', reason='target')
        sibling = leg.stop_order_id
    if sibling:
        try:
            cancel_live_order(app_id, token, sibling)   # OCO: the other leg must go, now
        except OrderError:
            pass   # the engine's closed-row sweep (_sync_live) retries this cancel until the leg is dead
    db.commit()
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
