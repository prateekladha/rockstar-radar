"""Data model (v1). Designed for multi-tenancy + RBAC/family from the start.

Household = tenant (a family or firm). Users belong to a household with a role. Watchlist
and Settings are per-user now, shareable within a household later. BrokerConnection stores
per-user, per-capability broker credentials (encrypted) for the data-vs-orders split.
"""
from __future__ import annotations
import json
from datetime import datetime

from sqlalchemy import (Column, DateTime, Float, ForeignKey, Identity, Index, Integer, String,
                        Text, UniqueConstraint)
from sqlalchemy.orm import relationship

from .db import Base, DecimalSafeJSON

ROLES = ('admin', 'trader')   # admin manages org + members + strategy; trader trades


def _now():
    return datetime.utcnow()


class Household(Base):
    __tablename__ = 'households'
    id = Column(Integer, Identity(), primary_key=True)
    name = Column(String(120), nullable=False, default='My Household')
    owner_user_id = Column(Integer)   # the creator; protected from role change / removal by others
    created_at = Column(DateTime, default=_now)
    users = relationship('User', back_populates='household', cascade='all, delete-orphan')


class User(Base):
    __tablename__ = 'users'
    id = Column(Integer, Identity(), primary_key=True)
    household_id = Column(Integer, ForeignKey('households.id'), nullable=False)
    google_sub = Column(String(64), unique=True, index=True)   # Google account id
    email = Column(String(255), unique=True, index=True, nullable=False)
    name = Column(String(160))
    first_name = Column(String(80))
    last_name = Column(String(80))
    picture = Column(String(512))
    role = Column(String(16), default='admin')                 # admin | trader
    onboarded = Column(Integer, default=0)                      # completed name step?
    # Per-user, set by an admin on the team page. Default: paper ON, auto OFF.
    trading_mode = Column(String(8), default='paper')          # paper | live
    auto_paper_trade = Column(Integer, default=0)              # algo auto-trades on paper
    telegram_chat_id = Column(String(64))                      # for daily reconnect reminders
    # Practice/testing feed simulation (per-user, no admin needed, no broker needed).
    sim_enabled = Column(Integer, default=0)
    sim_start = Column(String(5), default='09:15')             # HH:MM — sim session open (real clock)
    sim_end = Column(String(5), default='15:30')               # HH:MM — sim session close
    created_at = Column(DateTime, default=_now)
    last_login = Column(DateTime, default=_now)

    household = relationship('Household', back_populates='users')
    watchlist = relationship('Watchlist', back_populates='user', uselist=False,
                             cascade='all, delete-orphan')
    settings = relationship('Settings', back_populates='user', uselist=False,
                            cascade='all, delete-orphan')
    broker_connections = relationship('BrokerConnection', back_populates='user',
                                      cascade='all, delete-orphan')

    @property
    def initials(self) -> str:
        fn, ln = (self.first_name or '').strip(), (self.last_name or '').strip()
        if fn or ln:
            return ((fn[:1] + ln[:1]) or fn[:1]).upper()
        return (self.name or self.email or '?')[:1].upper()

    @property
    def display_name(self) -> str:
        full = f'{self.first_name or ""} {self.last_name or ""}'.strip()
        return full or self.name or self.email

    def public(self) -> dict:
        return {'id': self.id, 'email': self.email, 'name': self.display_name,
                'first_name': self.first_name, 'last_name': self.last_name,
                'initials': self.initials, 'picture': self.picture, 'role': self.role,
                'is_admin': self.role == 'admin', 'onboarded': bool(self.onboarded),
                'household_id': self.household_id,
                'trading_mode': self.trading_mode or 'paper',
                'auto_paper_trade': bool(self.auto_paper_trade)}


class Watchlist(Base):
    __tablename__ = 'watchlists'
    id = Column(Integer, Identity(), primary_key=True)
    user_id = Column(Integer, ForeignKey('users.id'), unique=True, nullable=False)
    symbols_text = Column(Text, default='')
    updated_at = Column(DateTime, default=_now, onupdate=_now)
    user = relationship('User', back_populates='watchlist')


class Settings(Base):
    __tablename__ = 'settings'
    id = Column(Integer, Identity(), primary_key=True)
    user_id = Column(Integer, ForeignKey('users.id'), unique=True, nullable=False)
    data = Column(DecimalSafeJSON, default=dict)          # strategy/risk config overrides
    # Prerequisite checks (mandatory before strategy evaluation)
    prereq_min_rvol = Column(Float, default=1.0)
    prereq_rvol_enabled = Column(Integer, default=1)
    prereq_min_liquidity_cr = Column(Float)
    prereq_min_price = Column(Float)
    prereq_max_price = Column(Float)
    prereq_allowed_sectors = Column(Text)      # JSON array
    prereq_blocked_symbols = Column(Text)      # JSON array
    # RVOL calculation settings
    rvol_anchor_timeframe = Column(String(16), default='day')
    rvol_length = Column(Integer, default=10)
    rvol_calculation_mode = Column(String(16), default='cumulative')
    # EMA crossover strategy settings (EMA fast/slow — defaults 5/20, close, no offset)
    ema_fast_length = Column(Integer, default=5)
    ema_slow_length = Column(Integer, default=20)
    ema_source = Column(String(8), default='close')
    ema_offset = Column(Integer, default=0)
    updated_at = Column(DateTime, default=_now, onupdate=_now)
    user = relationship('User', back_populates='settings')


class AlertConfig(Base):
    """Per-user alert rules + channel config (Telegram token encrypted)."""
    __tablename__ = 'alert_configs'
    id = Column(Integer, Identity(), primary_key=True)
    user_id = Column(Integer, ForeignKey('users.id'), unique=True, nullable=False)
    enabled = Column(Integer, default=1)
    states = Column(DecimalSafeJSON, default=lambda: ['RETEST_READY', 'CONFIRMED'])
    min_score = Column(Integer, default=0)
    # SMC (Smart Money Concepts) alert settings
    smc_alerts_enabled = Column(Integer, default=0)
    smc_min_score = Column(Integer, default=70)
    channels = Column(DecimalSafeJSON, default=lambda: {'telegram': True, 'inapp': True, 'email': False})
    telegram_token_enc = Column(Text)
    telegram_chat_id = Column(String(64))
    quiet_from = Column(String(5))     # HH:MM
    quiet_to = Column(String(5))
    updated_at = Column(DateTime, default=_now, onupdate=_now)
    user = relationship('User')


class AlertDelivery(Base):
    """One row per alert pushed — both the dedup key and the audit trail.

    Persisted rather than held in memory because the sweep re-reads the same radar state every
    few seconds: without a durable record, a server restart mid-session would re-announce every
    signal that already fired today. The unique constraint is the real guard — two workers racing
    on the same signal means one insert fails rather than two messages going out.
    """
    __tablename__ = 'alert_deliveries'
    id = Column(Integer, Identity(), primary_key=True)
    user_id = Column(Integer, ForeignKey('users.id'), index=True, nullable=False)
    day = Column(String(10), index=True)           # YYYY-MM-DD (IST trading day)
    symbol = Column(String(40))
    side = Column(String(8))
    state = Column(String(24))
    sent_at = Column(DateTime, default=_now)
    ok = Column(Integer, default=0)
    detail = Column(Text)
    __table_args__ = (UniqueConstraint('user_id', 'day', 'symbol', 'side', 'state',
                                       name='uq_alert_once_per_day'),)


class SignalLog(Base):
    """Every signal/trade a user saw — backbone of audit, insights, journal, debugger."""
    __tablename__ = 'signal_logs'
    id = Column(Integer, Identity(), primary_key=True)
    user_id = Column(Integer, ForeignKey('users.id'), index=True, nullable=False)
    ts = Column(DateTime, default=_now, index=True)
    day = Column(String(10), index=True)           # YYYY-MM-DD (IST trading day)
    symbol = Column(String(40))
    side = Column(String(8))
    state = Column(String(24))
    score = Column(Integer, default=0)
    entry = Column(String(16))
    stop = Column(String(16))
    target = Column(String(16))
    net_rr = Column(String(16))
    rvol = Column(String(16))
    qty = Column(Integer)
    risk_amount = Column(String(16))
    provisional = Column(Integer, default=0)
    note = Column(Text)
    outcome = Column(String(16), default='open')   # target | stop | open | expired
    result_r = Column(String(16))                  # realised R multiple
    strategy = Column(String(8), default='ORB')    # which engine flagged it: ORB | SMC ('via' column)
    timeline = Column(DecimalSafeJSON, default=list)          # list of {t, event, detail} for the debugger


class Order(Base):
    """A trade the user took (paper or live). Source of truth for Journal, Positions, P&L."""
    __tablename__ = 'orders'
    id = Column(Integer, Identity(), primary_key=True)
    user_id = Column(Integer, ForeignKey('users.id'), index=True, nullable=False)
    created_at = Column(DateTime, default=_now, index=True)
    closed_at = Column(DateTime)
    symbol = Column(String(40), index=True)
    side = Column(String(8))                 # LONG | SHORT
    qty = Column(Integer, default=0)
    entry = Column(Float)
    stop = Column(Float)
    target = Column(Float)
    exit_price = Column(Float)
    # Lifecycle: pending (working/unfilled -> Cancel) -> open (filled position -> Close)
    #            -> closed. Or pending -> cancelled / rejected. Only `closed` counts toward P&L.
    status = Column(String(12), default='pending', index=True)
    order_type = Column(String(8), default='limit')            # market | limit (entry trigger)
    mode = Column(String(8), default='paper')                  # paper | live
    sim = Column(Integer, default=0)                           # placed in the practice simulation?
    source = Column(String(16), default='manual')              # signal | manual
    broker_order_id = Column(String(64))                        # broker's ENTRY order id (live orders)
    stop_order_id = Column(String(64))       # B1: broker id of the app-managed protective STOP leg (live)
    target_order_id = Column(String(64))     # B1: broker id of the app-managed TARGET leg (live, OCO)
    target_locked = Column(Integer, default=0)   # 1 = user set the target manually; dynamic-target won't override
    exit_order_id = Column(String(64))       # broker id of a market EXIT in flight ('?' = sent, reply lost)
    exit_sent_at = Column(DateTime)          # when that exit was sent
    exit_attempt = Column(Integer, default=0)   # numbers each exit attempt so every one has its own tag
    # One book: how many of the user's own exit-side fills in this stock (untagged FYERS orders, intraday, per the order
    # book) are already reflected in this row - counted at adoption/merge, raised when a manual part-close is booked or a
    # user order adopted as a leg is booked. Fills beyond it are not on the row yet: an exit never sends those shares.
    # NULL = not counted yet (rows from before this column): set from the order book on first sight.
    user_fills_absorbed = Column(Integer)
    fyers_merged = Column(Integer, default=0)   # shares added in the FYERS app were merged into this row (one book)
    # Every broker order id ever attached to this row (entry, stop, target, exit), comma-separated: a leg that was
    # replaced or dropped after filling keeps its id here, so its fills are still known as the app's (reports).
    # Kept by the attribute listeners below; nothing in the engine reads it.
    past_order_ids = Column(Text)
    # Broker order ids whose FILLS ARE ALREADY BOOKED on this row (a stop/target/exit that part-filled and was then
    # detached), comma-separated. Durable, so a leg found again by its tag (rr<id>s / rr<id>t) after an exit retry or
    # an engine restart is never attached - and booked - a second time. Written by order_engine._drop_leg only.
    booked_order_ids = Column(Text)
    # One book: how this row's prices were worked out (letters; NULL = a row from before this column = not proven):
    #   F  the FYERS-placed shares in it are priced from the user's own fills (order_engine._lot_cost)
    #   A  ...or only approximately (FYERS's day average / the last price) - the row's P&L is then approximate
    #   P  shares closed outside the app were priced from the user's own exit fills
    #   X  ...or only approximately (the last price)
    price_flags = Column(String(16))
    stop_sent_at = Column(DateTime)          # the STOP leg was sent and its reply lost (wait before re-placing)
    target_sent_at = Column(DateTime)        # same, for the TARGET leg
    fill_price = Column(Float)               # actual entry fill price (set when it fills -> open)
    filled_at = Column(DateTime)             # when it filled
    pnl = Column(Float)                      # realised ₹ when closed
    result_r = Column(Float)                 # realised R multiple when closed
    note = Column(Text)
    # Adaptive paper-exit state (Phase 0 exit engine). init_stop preserves the ORIGINAL stop so 1R is
    # still measurable after the live stop is moved to breakeven. booked_* track the partial book-half.
    init_stop = Column(Float)                # original stop captured at fill
    be_moved = Column(Integer, default=0)    # live stop moved to breakeven?
    booked_qty = Column(Integer, default=0)  # shares booked in the partial (runner = qty - booked_qty)
    booked_pnl = Column(Float, default=0.0)  # realised ₹ from the partial book
    # Phase 2 learning: the confluence signals/score captured at entry (JSON). Paired with the
    # realised pnl/result_r at exit, these rows are the training data for re-weighting (NO per-tick ML).
    features = Column(Text)
    # Paper→live parity (docs/PAPER_LIVE_PARITY.md). gross_pnl = realised ₹ BEFORE costs; charges =
    # modelled round-trip brokerage+statutory costs (paper only; live books real charges at the broker);
    # `pnl` is NET of charges. margin_used = real broker INTRADAY margin blocked at entry (margin API).
    # exit_reason tags how it closed: stop | target | velocity | square_off | reversal | manual.
    gross_pnl = Column(Float)
    charges = Column(Float, default=0.0)
    margin_used = Column(Float)
    exit_reason = Column(String(16))

    def risk_per_share(self):
        if self.entry and self.stop:
            return abs(self.entry - self.stop)
        return None

    def public(self, last_price=None):
        unreal = None
        basis = self.fill_price if self.fill_price is not None else self.entry
        if self.status == 'open' and last_price and self.qty and basis is not None:
            unreal = round((last_price - basis) * self.qty * (1 if self.side == 'LONG' else -1), 2)
        # A LIVE close books FYERS's GROSS result with no charges (FYERS reports none per trade), so `pnl` on such a
        # row is NOT net. The pages show an ESTIMATE instead, labelled as one: charges_est / net_est (None otherwise).
        charges_est = net_est = None
        if self.status == 'closed' and self.mode == 'live' and not (self.charges or 0) and self.exit_price is not None:
            try:
                from . import charges as _ch
                g = self.gross_pnl if self.gross_pnl is not None else (self.pnl or 0)
                charges_est = round(_ch.row_charges(self, self.exit_price, _ch.config_rates()).get('total', 0.0), 2)
                net_est = round(g - charges_est, 2)
            except Exception:
                charges_est = net_est = None
        return {
            'id': self.id, 'created_at': self.created_at.isoformat() if self.created_at else None,
            'closed_at': self.closed_at.isoformat() if self.closed_at else None,
            'filled_at': self.filled_at.isoformat() if self.filled_at else None,
            'symbol': self.symbol, 'side': self.side, 'qty': self.qty,
            'entry': self.entry, 'stop': self.stop, 'init_stop': self.init_stop, 'target': self.target,
            'fill_price': self.fill_price, 'exit_price': self.exit_price,
            'status': self.status, 'order_type': self.order_type, 'mode': self.mode,
            'working': self.status == 'pending', 'source': self.source,
            'pnl': self.pnl, 'result_r': self.result_r, 'unrealized': unreal, 'note': self.note,
            'ltp': last_price,   # live price (open positions) so the UI can show it next to entry
            'booked_qty': self.booked_qty or 0,   # shares already closed (a part close): `qty` stays the full size
            'charges_est': charges_est, 'net_est': net_est,
            'gross_pnl': self.gross_pnl, 'charges': self.charges, 'exit_reason': self.exit_reason, 'closing': bool(self.exit_order_id),
        }


_PAST_IDS_MAX = 200     # a stop the broker keeps rejecting is re-placed every pass: the list must not grow without end


def _remember_order_id(target, value, _old, _initiator):
    """Keep every broker order id ever set on the row in `past_order_ids`. Bookkeeping for reports only: it must
    never be able to break the assignment it rides on (order handling), so any failure here is swallowed."""
    try:
        v = str(value or '')
        if len(v) > 1 and ',' not in v:                 # a real broker id, never the 'W' / '?' markers
            ids = [x for x in (target.past_order_ids or '').split(',') if x]   # (loads it if the row was expired)
            if v not in ids:
                ids.append(v)
                if len(ids) > _PAST_IDS_MAX:            # bounded: the first id (the entry) and the most recent ones
                    ids = ids[:1] + ids[-(_PAST_IDS_MAX - 1):]
                target.past_order_ids = ','.join(ids)
    except Exception:
        pass


from sqlalchemy import event as _sa_event   # noqa: E402
for _attr in (Order.broker_order_id, Order.stop_order_id, Order.target_order_id, Order.exit_order_id):
    _sa_event.listen(_attr, 'set', _remember_order_id)


class SmartPick(Base):
    """A daily smart-watchlist idea: one stock, with long and/or short plans + levels."""
    __tablename__ = 'smart_picks'
    id = Column(Integer, Identity(), primary_key=True)
    household_id = Column(Integer, ForeignKey('households.id'), index=True, nullable=False)
    user_id = Column(Integer, ForeignKey('users.id'), index=True)   # whose feed produced this pick
    day = Column(String(10), index=True)     # YYYY-MM-DD
    symbol = Column(String(40))
    name = Column(String(120))
    bias = Column(String(10))                # long | short | both | avoid
    focus = Column(Integer, default=0)       # top focus of the day
    long_plan = Column(DecimalSafeJSON)                 # {entry, sl, invalidation, targets:[], note}
    short_plan = Column(DecimalSafeJSON)
    note = Column(Text)
    source = Column(String(10), default='auto')   # auto (from scanner) | manual (admin-added)
    created_at = Column(DateTime, default=_now)

    def public(self):
        return {'id': self.id, 'day': self.day, 'symbol': self.symbol, 'name': self.name,
                'bias': self.bias, 'focus': bool(self.focus), 'source': self.source,
                'pinned': self.source == 'pinned',
                'long_plan': self.long_plan, 'short_plan': self.short_plan, 'note': self.note}


class BrokerConnection(Base):
    """Per-user broker credentials. capability = 'data' or 'orders'; secret is encrypted."""
    __tablename__ = 'broker_connections'
    __table_args__ = (UniqueConstraint('user_id', 'broker', 'capability',
                                       name='uq_user_broker_capability'),)
    id = Column(Integer, Identity(), primary_key=True)
    user_id = Column(Integer, ForeignKey('users.id'), nullable=False)
    broker = Column(String(32), default='fyers')      # fyers | zerodha | ...
    capability = Column(String(16), default='data')   # data | orders
    app_id = Column(String(128))
    secret_enc = Column(Text)                          # encrypted app secret
    token_enc = Column(Text)                           # encrypted access token (daily)
    refresh_enc = Column(Text)                          # encrypted refresh token (~15 days)
    pin_enc = Column(Text)                              # encrypted trading PIN (for auto-refresh)
    token_refreshed_at = Column(DateTime)              # when the access token was last minted
    redirect_uri = Column(String(512))
    status = Column(String(16), default='disconnected')
    updated_at = Column(DateTime, default=_now, onupdate=_now)
    user = relationship('User', back_populates='broker_connections')


class SupportMessage(Base):
    """A query/issue/feature-request raised by a user from inside the product.
    Stored durably here AND delivered to the owner's Telegram (best-effort)."""
    __tablename__ = 'support_messages'
    id = Column(Integer, Identity(), primary_key=True)
    user_id = Column(Integer, ForeignKey('users.id'), index=True)
    kind = Column(String(16), default='question')   # question | issue | feature
    message = Column(Text)
    delivered = Column(Integer, default=0)          # 1 if Telegram delivery succeeded
    created_at = Column(DateTime, default=_now, index=True)


# ============================================================================
# Simulation / Backtesting Models
# ============================================================================

class SimRun(Base):
    """A simulation/backtest run with specific configuration on historical data."""
    __tablename__ = 'sim_runs'
    id = Column(Integer, Identity(), primary_key=True)
    user_id = Column(Integer, ForeignKey('users.id'), nullable=False, index=True)
    name = Column(String(255), nullable=False)
    description = Column(Text)
    config = Column(Text, nullable=False)          # JSON config snapshot
    start_date = Column(String(10), nullable=False)  # "2024-11-15"
    start_time = Column(String(5), nullable=False)   # "09:15"
    end_date = Column(String(10), nullable=False)
    end_time = Column(String(5), nullable=False)
    bar_interval = Column(String(2), nullable=False)  # "1" or "5"
    status = Column(String(16), default='pending', index=True)  # pending, fetching_data, running, completed, failed
    progress_pct = Column(Integer, default=0)
    error_message = Column(Text)
    created_at = Column(DateTime, default=_now, index=True)
    started_at = Column(DateTime)
    completed_at = Column(DateTime)
    # Liveness: the executing process stamps this as it works (fetch per-symbol, replay per-progress).
    # A reconciler fails any non-terminal run whose heartbeat goes stale — i.e. the sim-worker pod that
    # claimed and was running it died mid-run (server/sim_worker, server/sim_controller.reconcile...).
    heartbeat_at = Column(DateTime)
    # Results summary
    total_opportunities = Column(Integer)
    total_trades = Column(Integer)
    total_pnl = Column(Float)
    win_rate = Column(Float)
    expectancy_r = Column(Float)
    total_r = Column(Float)
    max_drawdown_r = Column(Float)

    user = relationship('User')


class AccountDay(Base):
    """One trading account's capital for one day (server/capital.py) - the single figure everything is sized
    from. Taken once each morning and kept for the day, so it does not drift as margin is used:
      cash_sod       LIVE: FYERS "Limit at start of the day" (cash). PAPER: paper capital - paper swing cost.
      swing_value    the account's swing holdings at the last close (live: capped at what FYERS holds).
      total          cash_sod + swing_value: the account.
      swing_target   swing share % x total (0 while swing orders are off).
      swing_reserved cash kept for swing buys not yet made: max(0, swing_target - swing_value).
      intraday       cash_sod - swing_reserved: what intraday risk, position size and the loss limit use."""
    __tablename__ = 'account_day'
    id = Column(Integer, Identity(), primary_key=True)
    user_id = Column(Integer, ForeignKey('users.id'), index=True, nullable=False)
    day = Column(String(10), index=True)            # YYYY-MM-DD (IST)
    mode = Column(String(8))                        # live | paper
    source = Column(String(40))                     # where cash_sod came from
    cash_sod = Column(Float)
    swing_value = Column(Float)
    swing_cost = Column(Float)
    total = Column(Float)
    swing_share_pct = Column(Float)
    swing_target = Column(Float)
    swing_reserved = Column(Float)
    intraday = Column(Float)
    taken_at = Column(DateTime, default=_now)
    __table_args__ = (UniqueConstraint('user_id', 'day', 'mode', name='uq_account_day'),)


class FyersDayPnl(Base):
    """FYERS's own figures for one user's trading day (live): gross realised P&L (realised P&L report), the
    ACTUAL charges (charges report) and net. Fetched lazily by server/fyers_pnl.py, never by the engine. A past
    day is immutable once `final`; until then the row is provisional and is fetched again."""
    __tablename__ = 'fyers_day_pnl'
    id = Column(Integer, Identity(), primary_key=True)
    user_id = Column(Integer, ForeignKey('users.id'), index=True, nullable=False)
    day = Column(String(10), index=True)            # YYYY-MM-DD (IST)
    gross = Column(Float)
    charges = Column(Float)                         # None = FYERS's charges report has no entry for the day yet
    net = Column(Float)
    per_symbol = Column(DecimalSafeJSON, default=list)          # [{symbol, pnl, buy_qty, sell_qty, ...}]
    charges_breakdown = Column(DecimalSafeJSON, default=dict)   # brokerage, stt, gst, ... as FYERS reports them
    manual_trades = Column(DecimalSafeJSON, default=list)       # intraday fills whose order is not one of the app's
    swing_gross = Column(Float, default=0.0)        # part of `gross` from stocks traded only as DELIVERY that day
    report_charges = Column(Float)                  # the realised report's own charges figure (must equal `charges`)
    confirmed = Column(Integer, default=0)          # a zero day: on how many DIFFERENT days both reports were empty
    zero_seen = Column(String(10))                  # ... and the (IST) day of the last such run
    fo_gross = Column(Float, default=0.0)           # part of `gross` from rows outside the equity cash segment (F&O)
    other_gross = Column(Float, default=0.0)        # part of `gross` from stocks traded only in a product we don't know
    reverified = Column(Integer, default=0)         # the one automatic re-read a week later has been done
    notes = Column(Text)                            # anything the reader should know (e.g. trade history cut short)
    fetched_at = Column(DateTime, default=_now)
    final = Column(Integer, default=0)
    __table_args__ = (UniqueConstraint('user_id', 'day', name='uq_fyers_day_pnl'),)


class EngineLease(Base):
    """One row per background engine: who is allowed to run it right now (see order_engine._hold_lease)."""
    __tablename__ = 'engine_leases'
    name = Column(String(32), primary_key=True)
    holder = Column(String(128))
    expires_at = Column(DateTime)


class AutoVerdict(Base):
    """Why the order engine did or did not auto-trade a signal (P3 observability). One row per user, day,
    strategy and stock, rewritten when the answer changes - so "why was there no trade on X?" can be read
    off the radar instead of out of the logs."""
    __tablename__ = 'auto_verdicts'
    id = Column(Integer, Identity(), primary_key=True)
    user_id = Column(Integer, ForeignKey('users.id'), index=True, nullable=False)
    day = Column(String(10), index=True)            # YYYY-MM-DD (IST trading day)
    strategy = Column(String(8))                    # orb | smc
    symbol = Column(String(40))                     # bare symbol, e.g. JIOFIN
    side = Column(String(8))
    code = Column(String(24))                       # short machine-readable reason
    reason = Column(Text)                           # the sentence shown to the user
    updated_at = Column(DateTime, default=_now, onupdate=_now)
    __table_args__ = (UniqueConstraint('user_id', 'day', 'strategy', 'symbol', name='uq_auto_verdict'),)


class DecisionLog(Base):
    """One row per decision on a ticket or position, with the market/engine context of that moment - what the
    engine offered, what the owner did with it (confirm, skip, edit, a manual order, a FYERS trade the platform
    took over) and how it ended (fill, exit). PURE RECORDING: written by server/decision_log.py, read only by the
    export (GET /api/decision-log), the daily study and the lessons on the pages (first stops); no trading decision reads it.

    Deliberately NO foreign keys: a log row is written from its own short session, sometimes for an order the
    writer's transaction has only just committed - a constraint could only ever make a log write wait or fail."""
    __tablename__ = 'decision_log'
    id = Column(Integer, Identity(), primary_key=True)
    # `at` in Python; the column is named at_utc because AT is an Oracle keyword (AT TIME ZONE) and a table that
    # failed to create would stop every pod at start-up - not a risk worth taking for a name.
    at = Column('at_utc', DateTime, default=_now)   # when it happened (UTC)
    day = Column(String(10))                        # YYYY-MM-DD (IST trading day)
    user_id = Column(Integer, nullable=False)
    order_id = Column(Integer, index=True)          # orders.id, when the decision is about a row
    symbol = Column(String(40))                     # bare symbol, e.g. GLENMARK
    strategy = Column(String(8))                    # orb | smc | manual | fyers
    kind = Column(String(24))                       # ticket_shown, ticket_confirmed, ... (see decision_log.KINDS)
    mode = Column(String(8))                        # live | paper
    sim = Column(Integer, default=0)                # 1 = practice simulation
    data = Column(DecimalSafeJSON, default=dict)    # the kind's own fields + the context snapshot
    __table_args__ = (Index('ix_decision_log_user_day', 'user_id', 'day'),)


class FyersOrderPlan(Base):
    """The stop / target the owner set in this app for one of their UNFILLED entry orders placed in FYERS (which holds
    neither on such an order). Read once, when the filled order is adopted (order_engine._adopt_position)."""
    __tablename__ = 'fyers_order_plans'
    user_id = Column(Integer, ForeignKey('users.id'), primary_key=True)
    broker_order_id = Column(String(64), primary_key=True)      # (per user: two logins can share one FYERS account)
    stop = Column(Float)
    target = Column(Float)
    created_at = Column(DateTime, default=_now)


class SwingBars(Base):
    """Daily bars for one symbol, kept for the swing (multi-day) momentum list. `bars` is a JSON list of
    [day, open, high, low, close, volume] rows, oldest first (about a year)."""
    __tablename__ = 'swing_bars'
    symbol = Column(String(40), primary_key=True)
    updated_at = Column(DateTime, default=_now)
    bars = Column(Text)


class SwingState(Base):
    """Named JSON documents for the swing feature: 'latest' (today's ranked list) and 'portfolio' (the paper
    model portfolio that follows it)."""
    __tablename__ = 'swing_state'
    name = Column(String(40), primary_key=True)
    updated_at = Column(DateTime, default=_now)
    data = Column(Text)


class ModelView(Base):
    """The private model's evening reading of each stock (server/model_view.py), written by its own job, one JSON document
    per name ('latest'). Display only: no trading decision reads it."""
    __tablename__ = 'model_view'
    name = Column(String(40), primary_key=True)
    updated_at = Column(DateTime, default=_now)
    data = Column(Text)


class SwingOrder(Base):
    """One user's swing (multi-day, DELIVERY) order, generated from a model-portfolio rebalance
    (server/swing_orders.py). Deliberately NOT the intraday `orders` table: rows there are squared off at
    15:20, counted by the intraday loss guard / position limit and swept by the live broker sync.

    Lifecycle: awaiting (semi: waiting for the user's Confirm) -> queued (confirmed, or auto) -> placed
    (sent to the broker; live only) -> filled | rejected | cancelled | unconfirmed. Also skipped (the user
    said no) and expired (not confirmed / not placed by 15:00 on the fill day). The user's holdings are
    derived from the filled rows, per mode (paper holdings are never sold with real orders)."""
    __tablename__ = 'swing_orders'
    id = Column(Integer, Identity(), primary_key=True)
    user_id = Column(Integer, ForeignKey('users.id'), index=True, nullable=False)
    created_at = Column(DateTime, default=_now)
    day = Column(String(10), index=True)          # the model's decision day (YYYY-MM-DD, on its close)
    fill_day = Column(String(10))                 # the trading day it is meant to be filled (at the open)
    symbol = Column(String(40))                   # NSE:XXX-EQ
    side = Column(String(4))                      # BUY | SELL
    qty = Column(Integer, default=0)
    ref_price = Column(Float)                     # the decision day's close (sizing + funds estimate)
    status = Column(String(12), default='awaiting', index=True)
    mode = Column(String(8), default='paper')     # paper | live (the account mode when it was generated)
    broker_order_id = Column(String(64))
    sent_at = Column(DateTime)                    # live: when the order was sent (reply-lost grace clock)
    fill_price = Column(Float)
    filled_qty = Column(Integer)
    filled_at = Column(DateTime)
    cost = Column(Float)                          # paper: modelled 0.25% of the traded value
    note = Column(Text)
    error = Column(Text)
    # live: the FYERS orderTag of the CURRENT attempt. NULL = the first attempt's plain sw<id>; a same-day Re-place gets
    # its own (sw<id>r<n>) so a lost reply is never matched to the earlier, cancelled order (swing_orders._tag)
    tag = Column(String(32))
    __table_args__ = (UniqueConstraint('user_id', 'day', 'symbol', 'side', name='uq_swing_order_once'),)

    def public(self) -> dict:
        return {'id': self.id, 'day': self.day, 'fill_day': self.fill_day, 'symbol': self.symbol,
                'side': self.side, 'qty': self.qty, 'ref_price': self.ref_price, 'status': self.status,
                'mode': self.mode, 'broker_order_id': self.broker_order_id, 'fill_price': self.fill_price,
                'filled_qty': self.filled_qty, 'cost': self.cost, 'note': self.note, 'error': self.error,
                'created_at': self.created_at.isoformat() if self.created_at else None,
                'filled_at': self.filled_at.isoformat() if self.filled_at else None}


class SimHistoricalBar(Base):
    """Cached historical market data (shared across all sim runs)."""
    __tablename__ = 'sim_historical_bars'
    id = Column(Integer, Identity(), primary_key=True)
    symbol = Column(String(40), nullable=False, index=True)
    date = Column(String(10), nullable=False, index=True)
    bar_interval = Column(String(2), nullable=False, index=True)
    timestamp = Column(String(32), nullable=False)  # ISO format with timezone
    open = Column(Float, nullable=False)
    high = Column(Float, nullable=False)
    low = Column(Float, nullable=False)
    close = Column(Float, nullable=False)
    volume = Column(Integer, nullable=False)
    created_at = Column(DateTime, default=_now)


class SimSignalLog(Base):
    """Journal entries for each sim run (opportunities flagged)."""
    __tablename__ = 'sim_signal_logs'
    id = Column(Integer, Identity(), primary_key=True)
    sim_run_id = Column(Integer, ForeignKey('sim_runs.id', ondelete='CASCADE'), nullable=False, index=True)
    user_id = Column(Integer, ForeignKey('users.id'), nullable=False)
    day = Column(String(10), nullable=False)
    sim_time = Column(String(32), nullable=False)
    symbol = Column(String(40))
    side = Column(String(8))
    state = Column(String(24), index=True)
    score = Column(Integer, default=0)
    entry = Column(String(16))
    stop = Column(String(16))
    target = Column(String(16))
    net_rr = Column(String(16))
    rvol = Column(String(16))
    qty = Column(Integer)
    provisional = Column(Integer, default=0)
    note = Column(Text)
    timeline = Column(Text)  # JSON array

    sim_run = relationship('SimRun')
    user = relationship('User')


class SimOrder(Base):
    """Orders/trades for each sim run."""
    __tablename__ = 'sim_orders'
    id = Column(Integer, Identity(), primary_key=True)
    sim_run_id = Column(Integer, ForeignKey('sim_runs.id', ondelete='CASCADE'), nullable=False, index=True)
    user_id = Column(Integer, ForeignKey('users.id'), nullable=False)
    symbol = Column(String(40), nullable=False)
    side = Column(String(8), nullable=False)
    qty = Column(Integer, nullable=False)
    entry = Column(Float, nullable=False)
    stop = Column(Float, nullable=False)
    target = Column(Float)
    status = Column(String(16), default='open', index=True)
    source = Column(String(16), default='auto')
    created_at = Column(String(32), nullable=False)  # ISO timestamp (sim time)
    closed_at = Column(String(32))
    close_reason = Column(String(16))
    close_price = Column(Float)
    pnl = Column(Float)
    result_r = Column(Float)

    sim_run = relationship('SimRun')
    user = relationship('User')


class SimReplayEvent(Base):
    """Replay events for visualization (optional, for replay viewer)."""
    __tablename__ = 'sim_replay_events'
    id = Column(Integer, Identity(), primary_key=True)
    sim_run_id = Column(Integer, ForeignKey('sim_runs.id', ondelete='CASCADE'), nullable=False, index=True)
    sim_time = Column(String(32), nullable=False, index=True)
    event_type = Column(String(32), nullable=False)
    symbol = Column(String(40))
    data = Column(Text)  # JSON payload

    sim_run = relationship('SimRun')
