"""Database layer — SQLAlchemy. Three targets, chosen by env:
  - Oracle Autonomous DB (production on OKE): when DB_DSN is set, connect as a least-privilege app
    user over the ADB TLS (wallet-less) connect string. Portable SQLAlchemy types, so the SAME schema
    also runs on SQLite/Postgres.
  - Postgres (legacy single-VM): DATABASE_URL=postgresql+psycopg://...
  - SQLite (dev/tests): the default.
"""
from __future__ import annotations
import json
import os
import time
from decimal import Decimal
from pathlib import Path

from sqlalchemy import JSON, create_engine, inspect, text
from sqlalchemy.engine import URL
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import declarative_base, sessionmaker
from sqlalchemy.types import TypeDecorator

ROOT = Path(__file__).resolve().parent.parent


# --- Oracle native-JSON Decimal hardening -------------------------------------------------------
# Oracle 23ai's native JSON type hands numeric scalars back as decimal.Decimal (via python-oracledb).
# The rest of the app treats JSON config values (capital_inr, risk_pct, strategy params, …) as plain
# floats, so a stray Decimal both (a) breaks float arithmetic — e.g. radar.risk.position_size did
# `Decimal * float`, which 500'd the Telegram test and every live signal alert — and (b) is not
# JSON-serializable on the next write, which 500'd saving settings. SQLite (dev/tests) returns plain
# floats, so none of this showed up in the suite. We normalise Decimal -> float at the DB boundary so
# nothing downstream ever sees a Decimal.
def _decimals_to_float(obj):
    """Recursively replace decimal.Decimal with float anywhere in a JSON-like value."""
    if isinstance(obj, Decimal):
        return float(obj)
    if isinstance(obj, dict):
        return {k: _decimals_to_float(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_decimals_to_float(v) for v in obj]
    return obj


def _json_serializer(value):
    """json.dumps that tolerates Decimal — engine-wide backstop for any JSON written as a plain
    Column(JSON) (DecimalSafeJSON already coerces on its own)."""
    return json.dumps(_decimals_to_float(value))


class DecimalSafeJSON(TypeDecorator):
    """A JSON column immune to Oracle returning JSON numbers as decimal.Decimal: coerces Decimal ->
    float on both bind (write) and result (read), so consumers always get plain floats. impl stays
    JSON, so the stored column type — and therefore the schema — is unchanged."""
    impl = JSON
    cache_ok = True

    def process_bind_param(self, value, dialect):
        return _decimals_to_float(value)

    def process_result_value(self, value, dialect):
        return _decimals_to_float(value)


def oracle_connect_args(dsn: str) -> dict:
    """python-oracledb connect parameters. Without them a dead network path can hang a call for minutes:
    tcp_connect_timeout (seconds, driver default 20) bounds establishing a connection; expire_time (minutes)
    turns on TCP keepalive probes so a silently dropped connection is noticed."""
    return {'dsn': dsn,
            'tcp_connect_timeout': float(os.environ.get('DB_TCP_CONNECT_TIMEOUT_S') or 10),
            'expire_time': int(os.environ.get('DB_EXPIRE_TIME_MIN') or 1)}


def _oracle_on_connect(dbapi_conn, _record) -> None:
    """Every new Oracle connection gets a per-ROUND-TRIP limit (python-oracledb Connection.call_timeout, ms;
    DPI-1067 when hit). Generous on purpose - one round trip of a legitimate long query (a report, a
    migration) is well under it; it only cuts a call that is hung on a dead network path. The order-engine
    lease uses a much shorter limit of its own (order_engine._call_timeout). 0 disables."""
    try:
        dbapi_conn.call_timeout = int(os.environ.get('DB_CALL_TIMEOUT_MS') or 120000)
    except Exception:
        pass


def _oracle_on_checkout(dbapi_conn, _record, _proxy) -> None:
    """Every checkout starts at the normal per-round-trip limit, whatever an earlier user of the pooled
    connection set (backstop for order_engine._call_timeout, which restores it while still holding it)."""
    _oracle_on_connect(dbapi_conn, _record)


def _dead_connection_is_replaced(eng) -> None:
    """The pool pings a connection before handing it out and replaces a dead one - but only when the driver reports it
    as a database error. python-oracledb's ping on a connection the server dropped raises a bare OSError
    (BrokenPipeError, production 2026-12-21 11:33: five page loads failed), which the pool lets through. Answer
    "dead" instead, so the pool opens a fresh connection and the request goes on."""
    ping = eng.dialect.do_ping

    def do_ping(dbapi_connection):
        try:
            return ping(dbapi_connection)
        except OSError:
            return False
    eng.dialect.do_ping = do_ping


def _pool(name: str, default: int) -> int:
    """Connections this process may hold (the Helm chart sets it per Deployment). The Always Free database takes at most 30
    sessions in all; with every process at the default 5 + 5 a busy moment (web scaled out during a deploy) could ask for
    far more, and the database then refuses new ones. The chart's figures keep the whole app at 26 or fewer."""
    import os
    try:
        return max(0, int(os.environ.get(name) or default))
    except ValueError:
        return default


def _build_engine():
    dsn = os.environ.get('DB_DSN')  # Oracle ADB TLS connect string (set on OKE; see deploy/helm)
    if dsn:
        url = URL.create('oracle+oracledb',
                         username=os.environ.get('DB_USER', 'ROCKSTAR_APP'),
                         password=os.environ.get('DB_APP_PASSWORD', ''))
        eng = create_engine(url, connect_args=oracle_connect_args(dsn), pool_pre_ping=True,
                            pool_size=_pool('DB_POOL_SIZE', 5), max_overflow=_pool('DB_MAX_OVERFLOW', 5),
                            pool_recycle=1800, future=True,
                            json_serializer=_json_serializer)
        from sqlalchemy import event
        event.listen(eng, 'connect', _oracle_on_connect)
        event.listen(eng, 'checkout', _oracle_on_checkout)
        _dead_connection_is_replaced(eng)
        return eng
    db_url = os.environ.get('DATABASE_URL', f'sqlite:///{ROOT / "data" / "radar.db"}')
    connect_args = {'check_same_thread': False} if db_url.startswith('sqlite') else {}
    return create_engine(db_url, connect_args=connect_args, pool_pre_ping=True, future=True,
                         json_serializer=_json_serializer)


engine = _build_engine()
SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False, future=True)
Base = declarative_base()


# Lightweight additive migrations: columns added to models after a table already exists.
# (SQLAlchemy create_all never ALTERs existing tables.) table -> {column: SQL type}.
_ADDED_COLUMNS = {
    'households': {
        'owner_user_id': 'INTEGER',
    },
    'users': {
        "trading_mode": "VARCHAR(8) DEFAULT 'paper'",
        'auto_paper_trade': 'INTEGER DEFAULT 0',
        'telegram_chat_id': 'VARCHAR(64)',
        'sim_enabled': 'INTEGER DEFAULT 0',
        "sim_start": "VARCHAR(5) DEFAULT '09:15'",
        "sim_end": "VARCHAR(5) DEFAULT '15:30'",
    },
    'broker_connections': {
        'refresh_enc': 'TEXT',
        'pin_enc': 'TEXT',
        'token_refreshed_at': 'TIMESTAMP',   # SQLite + Postgres both accept TIMESTAMP
    },
    'smart_picks': {
        "source": "VARCHAR(10) DEFAULT 'auto'",
        'user_id': 'INTEGER',
    },
    'signal_logs': {
        'day': 'VARCHAR(10)',
        "strategy": "VARCHAR(8) DEFAULT 'ORB'",   # ORB | SMC — the journal 'via' column
    },
    'orders': {
        'broker_order_id': 'VARCHAR(64)',
        'stop_order_id': 'VARCHAR(64)',
        'target_order_id': 'VARCHAR(64)',
        'target_locked': 'INTEGER DEFAULT 0',
        'exit_order_id': 'VARCHAR(64)',
        'exit_sent_at': 'TIMESTAMP',
        'exit_attempt': 'INTEGER DEFAULT 0',
        'user_fills_absorbed': 'INTEGER',    # one book: user exit fills already reflected in the row (NULL = not counted)
        'fyers_merged': 'INTEGER DEFAULT 0', # one book: FYERS-placed shares were merged into this row
        'past_order_ids': 'TEXT',            # every broker order id ever attached to the row (reports)
        'booked_order_ids': 'TEXT',          # broker order ids whose fills are already booked on the row
        'price_flags': 'VARCHAR(16)',        # one book: how the row's entry / outside-exit prices were worked out
        'stop_sent_at': 'TIMESTAMP',
        'target_sent_at': 'TIMESTAMP',
        "order_type": "VARCHAR(8) DEFAULT 'limit'",
        'fill_price': 'FLOAT',
        'filled_at': 'TIMESTAMP',
        'sim': 'INTEGER DEFAULT 0',
        'init_stop': 'FLOAT',
        'be_moved': 'INTEGER DEFAULT 0',
        'booked_qty': 'INTEGER DEFAULT 0',
        'booked_pnl': 'FLOAT DEFAULT 0',
        'features': 'TEXT',
        # Paper→live parity (docs/PAPER_LIVE_PARITY.md)
        'gross_pnl': 'FLOAT',
        'charges': 'FLOAT DEFAULT 0',
        'margin_used': 'FLOAT',
        'exit_reason': 'VARCHAR(16)',
    },
    'alert_configs': {
        'smc_alerts_enabled': 'INTEGER DEFAULT 0',
        'smc_min_score': 'INTEGER DEFAULT 70',
    },
    'swing_orders': {
        'tag': 'VARCHAR(32)',          # the current attempt's FYERS orderTag (NULL = sw<id>)
    },
    'sim_runs': {
        'heartbeat_at': 'TIMESTAMP',   # liveness for the orphaned-run reconciler
    },
    'settings': {
        # Prerequisite checks (mandatory before strategy evaluation) — PR #36
        'prereq_min_rvol': 'FLOAT DEFAULT 1.0',
        'prereq_rvol_enabled': 'INTEGER DEFAULT 1',
        'prereq_min_liquidity_cr': 'FLOAT',
        'prereq_min_price': 'FLOAT',
        'prereq_max_price': 'FLOAT',
        'prereq_allowed_sectors': 'TEXT',
        'prereq_blocked_symbols': 'TEXT',
        # RVOL calculation settings — PR #36
        "rvol_anchor_timeframe": "VARCHAR(16) DEFAULT 'day'",
        'rvol_length': 'INTEGER DEFAULT 10',
        "rvol_calculation_mode": "VARCHAR(16) DEFAULT 'cumulative'",
        # EMA crossover strategy settings
        'ema_fast_length': 'INTEGER DEFAULT 5',
        'ema_slow_length': 'INTEGER DEFAULT 20',
        "ema_source": "VARCHAR(8) DEFAULT 'close'",
        'ema_offset': 'INTEGER DEFAULT 0',
    },
}


def _add_column_ddl(dialect: str, table: str, col: str, sqltype: str) -> str:
    """Portable 'add a column' DDL. Oracle has no TEXT (→ CLOB) and its syntax is `ADD (col type)`
    with no COLUMN keyword; SQLite/Postgres use `ADD COLUMN col type`."""
    if dialect == 'oracle':
        return f'ALTER TABLE {table} ADD ({col} {sqltype.replace("TEXT", "CLOB")})'
    return f'ALTER TABLE {table} ADD COLUMN {col} {sqltype}'


# Rolling deploys start several pods at once (web replicas + scanner + sim-worker), and they all run
# these same ALTERs. A DB may then reject concurrent DDL (Oracle: ORA-14411) or the column may already
# have been added by a sibling pod (ORA-01430) — neither is fatal, but either used to abort startup and
# crash-loop the pod. So each ALTER runs in its own transaction with a bounded retry.
_MIGRATION_ATTEMPTS = 6
_MIGRATION_BACKOFF_S = 1.0


def _execute_ddl(eng, ddl: str) -> None:
    """Run one DDL statement in its own transaction (seam kept small so the retry is unit-testable)."""
    with eng.begin() as conn:
        conn.execute(text(ddl))


def _column_exists(eng, table: str, col: str) -> bool:
    """Fresh reflection (new Inspector each call) so we see a column a sibling pod just added."""
    return col.lower() in {c['name'].lower() for c in inspect(eng).get_columns(table)}


def _add_column_with_retry(eng, dialect: str, table: str, col: str, sqltype: str, *,
                           attempts: int = _MIGRATION_ATTEMPTS, backoff: float = _MIGRATION_BACKOFF_S) -> None:
    """Add one column, tolerating the rolling-deploy DDL race. Returns once the column exists (whether we
    or a sibling added it); re-raises only if it is genuinely still missing after all attempts — so a
    real schema error still surfaces instead of being silently swallowed."""
    ddl = _add_column_ddl(dialect, table, col, sqltype)
    for attempt in range(attempts):
        if _column_exists(eng, table, col):
            return                                   # present (we or a sibling added it) — done
        try:
            _execute_ddl(eng, ddl)
            return                                   # we added it
        except SQLAlchemyError:
            # A concurrent DDL / duplicate-column error is expected under a rolling deploy. On the last
            # attempt, only re-raise if the column is STILL absent (i.e. a genuine failure, not a race).
            if attempt == attempts - 1:
                if _column_exists(eng, table, col):
                    return
                raise
            time.sleep(backoff)                      # let the concurrent DDL / sibling finish, then retry


def _apply_additive_migrations() -> None:
    dialect = engine.dialect.name
    existing_tables = {t.lower() for t in inspect(engine).get_table_names()}
    for table, cols in _ADDED_COLUMNS.items():
        if table.lower() not in existing_tables:
            continue  # create_all will build it fresh with all columns
        for col, sqltype in cols.items():
            _add_column_with_retry(engine, dialect, table, col, sqltype)


def init_db() -> None:
    (ROOT / 'data').mkdir(parents=True, exist_ok=True)
    from . import models  # noqa: F401 — register tables
    try:
        Base.metadata.create_all(engine)
    except Exception as e:
        # Several pods start together after a deploy; two can both decide a NEW table is missing and the
        # loser's CREATE fails ("name is already used", ORA-00955 / "already exists"). The table is there:
        # run once more, which now finds it and creates only what is still missing.
        if 'ORA-00955' in str(e) or 'already exists' in str(e).lower():
            Base.metadata.create_all(engine)
        else:
            raise
    _apply_additive_migrations()


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
