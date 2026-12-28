"""
Database compatibility layer.
Supports both SQLite (local dev) and PostgreSQL (Railway production).
Auto-detects via DATABASE_URL environment variable.
"""
import os
import re
import logging
import threading
import time

DATABASE_URL = os.environ.get("DATABASE_URL", "").strip()
USE_POSTGRES = bool(DATABASE_URL)

# Telegram ID columns that overflow PostgreSQL INTEGER (32-bit).
TELEGRAM_ID_COLUMN_NAMES = (
    "user_id",
    "referrer_id",
    "referred_id",
    "admin_id",
    "chat_id",
    "from_user_id",
    "resolved_by",
)
_SAFE_SQL_IDENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_AMOUNT_COLUMN_RE = re.compile(r"^(?:[A-Za-z_][A-Za-z0-9_]*\.)?amount$", re.IGNORECASE)

# Maps table name -> primary key column(s) for INSERT OR REPLACE translation.
# Composite keys are tuples so PostgreSQL can emit ON CONFLICT (c1, c2) DO UPDATE.
_INSERT_OR_REPLACE_PKS = {
    'settings': 'key',
    'price_overrides': 'pack_name',
    'points_price_overrides': 'item_id',
    'banned_users': 'user_id',
    'promo_codes': 'code',
    'pack_usd_costs': 'pack_name',
    'cart_reminders': 'user_id',
    'checkin_streaks': 'user_id',
    'referral_rewards': 'referred_id',
    'order_growth_rewards': 'order_id',
    'order_delay_notices': 'order_id',
    'refund_awaiting': 'user_id',
    'refund_requests': 'order_id',
    'review_reminders': 'order_id',
    'review_pending': 'user_id',
    'referral_balances': 'user_id',
    'referral_earnings': 'order_id',
    'referral_withdraw_awaiting': 'user_id',
    'order_gifts': 'order_id',
    'user_vip': 'user_id',
    'prime_renewal_reminders': 'order_id',
    'channel_posts': ('kind', 'ref_id'),
    'monthly_leaderboard_rewards': ('month_key', 'user_id'),
    'order_share_notices': 'order_id',
    'vip_weekly_spins': 'user_id',
    'vip_order_activations': 'order_id',
    'vip_emperor_gifts': ('user_id', 'month_key'),
    'known_users': 'user_id',
    'referral_order_holds': 'order_id',
    'vip_renewal_reminders': ('user_id', 'expires_at'),
    'premium_renewal_reminders': 'order_id',
    'dormant_winback_reminders': 'user_id',
    'crypto_wallets': 'code',
    'user_languages': 'user_id',
    'gift_balances': 'user_id',
    'gift_redeem_attempts': 'user_id',
    'gift_certificates': 'code',
    'gift_order_holds': 'order_id',
}

# Maps table name -> PK column for INSERT OR IGNORE -> ON CONFLICT DO NOTHING.
# None means composite / unknown PK — fall back to bare "ON CONFLICT DO NOTHING".
_INSERT_OR_IGNORE_PKS = {
    'settings': 'key',
    'price_overrides': 'pack_name',
    'points_price_overrides': 'item_id',
    'banned_users': 'user_id',
    'promo_codes': 'code',
    'used_promo_codes': None,
    'user_achievements': None,
    'user_points': 'user_id',
    'user_profile': 'user_id',
    'wheel_data': 'user_id',
    'admins': 'id',
    'hidden_points_items': 'item_id',
    'custom_points_items': 'id',
    'referrals': 'referred_id',
    'fake_pay_log': 'user_id',
    'pack_usd_costs': 'pack_name',
    'cart_reminders': 'user_id',
    'checkin_streaks': 'user_id',
    'referral_rewards': 'referred_id',
    'order_growth_rewards': 'order_id',
    'order_delay_notices': 'order_id',
    'refund_awaiting': 'user_id',
    'refund_requests': 'order_id',
    'review_reminders': 'order_id',
    'review_pending': 'user_id',
    'referral_balances': 'user_id',
    'referral_earnings': 'order_id',
    'referral_withdrawals': 'id',
    'referral_withdraw_awaiting': 'user_id',
    'order_gifts': 'order_id',
    'saved_player_ids': None,
    'price_alerts': None,
    'user_vip': 'user_id',
    'prime_renewal_reminders': 'order_id',
    'channel_posts': None,
    'monthly_leaderboard_rewards': None,
    'order_share_notices': 'order_id',
    'vip_weekly_spins': 'user_id',
    'vip_order_activations': 'order_id',
    'vip_emperor_gifts': None,
    'known_users': 'user_id',
    'referral_order_holds': 'order_id',
    'vip_renewal_reminders': None,
    'premium_renewal_reminders': 'order_id',
    'dormant_winback_reminders': 'user_id',
    'crypto_wallets': 'code',
    'user_languages': 'user_id',
    'gift_balances': 'user_id',
    'gift_redeem_attempts': 'user_id',
    'gift_certificates': 'code',
    'gift_order_holds': 'order_id',
}


def _adapt_sql(sql):
    """
    Translate SQLite SQL to PostgreSQL-compatible SQL.
    Only called when USE_POSTGRES is True.
    Returns None for PRAGMA statements (should be skipped).
    """
    s = sql.strip()

    # Skip PRAGMA entirely
    if s.upper().startswith("PRAGMA"):
        return None

    # Escape existing % first (so LIKE 'discount%' becomes 'discount%%'),
    # THEN replace ? with %s. Order matters — must be these two lines together.
    sql = sql.replace("%", "%%")
    sql = sql.replace("?", "%s")

    # `user` is a reserved word in PostgreSQL. Quote it wherever it appears as a
    # standalone column name (not part of user_id / username / current_user etc).
    sql = re.sub(r'(?<!["\w])user(?!["\w])', '"user"', sql, flags=re.IGNORECASE)

    # `amount` is TEXT in orders. COALESCE(amount, 0) / COALESCE(o.amount, 0)
    # fails in PostgreSQL ("COALESCE types text and integer cannot be matched").
    # CAST('' AS INTEGER) also fails. Rewrite to a safe numeric cast.
    sql = re.sub(
        r"CAST\s*\(\s*COALESCE\s*\(\s*((?:[A-Za-z_][\w]*\.)?amount)\s*,\s*0\s*\)\s*AS\s+INTEGER\s*\)",
        r"COALESCE(NULLIF(TRIM(CAST(\1 AS TEXT)), '')::bigint, 0)",
        sql,
        flags=re.IGNORECASE,
    )
    sql = re.sub(
        r"COALESCE\s*\(\s*CAST\s*\(\s*((?:[A-Za-z_][\w]*\.)?amount)\s+AS\s+INTEGER\s*\)\s*,\s*0\s*\)",
        r"COALESCE(NULLIF(TRIM(CAST(\1 AS TEXT)), '')::bigint, 0)",
        sql,
        flags=re.IGNORECASE,
    )
    sql = re.sub(
        r"CAST\s*\(\s*((?:[A-Za-z_][\w]*\.)?amount)\s+AS\s+INTEGER\s*\)",
        r"COALESCE(NULLIF(TRIM(CAST(\1 AS TEXT)), '')::bigint, 0)",
        sql,
        flags=re.IGNORECASE,
    )
    sql = re.sub(
        r"COALESCE\s*\(\s*((?:[A-Za-z_][\w]*\.)?amount)\s*,\s*0\s*\)",
        r"COALESCE(NULLIF(TRIM(CAST(\1 AS TEXT)), '')::bigint, 0)",
        sql,
        flags=re.IGNORECASE,
    )

    # ── INSERT OR IGNORE -> INSERT ... ON CONFLICT DO NOTHING ──
    m = re.match(r'INSERT\s+OR\s+IGNORE\s+INTO\s+["\']?(\w+)["\']?', sql, re.IGNORECASE)
    if m:
        table = m.group(1)
        pk = _INSERT_OR_IGNORE_PKS.get(table, "__unknown__")
        sql = re.sub(
            r'INSERT\s+OR\s+IGNORE\s+INTO',
            'INSERT INTO',
            sql, count=1, flags=re.IGNORECASE
        )
        sql = sql.rstrip().rstrip(";")
        if pk == "__unknown__" or pk is None:
            sql = sql + " ON CONFLICT DO NOTHING"
        else:
            sql = sql + f" ON CONFLICT ({pk}) DO NOTHING"
        return sql

    # ── INSERT OR REPLACE -> INSERT ... ON CONFLICT ... DO UPDATE ──
    m = re.match(r'INSERT\s+OR\s+REPLACE\s+INTO\s+(\w+)\s*\(([^)]+)\)\s*VALUES', sql, re.IGNORECASE)
    if m:
        table = m.group(1)
        cols = [c.strip() for c in m.group(2).split(',')]
        pk = _INSERT_OR_REPLACE_PKS.get(table)
        if isinstance(pk, (tuple, list)):
            pk_cols = [str(c) for c in pk if c]
        elif pk:
            pk_cols = [str(pk)]
        else:
            pk_cols = []
        if pk_cols and all(c in cols for c in pk_cols):
            non_pk = [c for c in cols if c not in pk_cols]
            conflict_target = ", ".join(pk_cols)
            if non_pk:
                set_clause = ', '.join(f'{c}=EXCLUDED.{c}' for c in non_pk)
                sql = re.sub(r'INSERT\s+OR\s+REPLACE\s+INTO', 'INSERT INTO', sql, count=1, flags=re.IGNORECASE)
                sql = sql.rstrip() + f' ON CONFLICT ({conflict_target}) DO UPDATE SET {set_clause}'
            else:
                sql = re.sub(r'INSERT\s+OR\s+REPLACE\s+INTO', 'INSERT INTO', sql, count=1, flags=re.IGNORECASE)
                sql = sql.rstrip() + f' ON CONFLICT ({conflict_target}) DO NOTHING'
        else:
            sql = re.sub(r'INSERT\s+OR\s+REPLACE\s+INTO', 'INSERT INTO', sql, count=1, flags=re.IGNORECASE)
            sql = sql.rstrip() + ' ON CONFLICT DO NOTHING'

    # AUTOINCREMENT -> SERIAL (in CREATE TABLE)
    sql = re.sub(
        r'INTEGER\s+PRIMARY\s+KEY\s+AUTOINCREMENT',
        'SERIAL PRIMARY KEY',
        sql, flags=re.IGNORECASE
    )

    # rowid -> ctid (PG system column, gives insertion order approximately)
    sql = re.sub(r'\browid\b', 'ctid', sql, flags=re.IGNORECASE)

    return sql

_HAS_ID_COLUMN_CACHE = {}


class PgCursorWrapper:
    """Wraps psycopg2 cursor to provide SQLite-compatible interface."""

    def __init__(self, real_cursor):
        self._cur = real_cursor
        self.lastrowid = None

    def _has_id_column(self, table):
        if table in _HAS_ID_COLUMN_CACHE:
            return _HAS_ID_COLUMN_CACHE[table]
        try:
            self._cur.execute(
                "SELECT 1 FROM information_schema.columns "
                "WHERE table_name=%s AND column_name='id' LIMIT 1",
                (table,)
            )
            has = self._cur.fetchone() is not None
        except Exception:
            has = False
        _HAS_ID_COLUMN_CACHE[table] = has
        return has

    def execute(self, sql, params=()):
        s_raw = sql.strip()

        # ── PRAGMA emulation for PG ──
        if s_raw.upper().startswith("PRAGMA"):
            m = re.match(
                r'PRAGMA\s+table_info\s*\(\s*["\']?(\w+)["\']?\s*\)',
                s_raw, re.IGNORECASE
            )
            if m:
                tbl = m.group(1)
                try:
                    self._cur.execute(
                        """
                        SELECT
                            (c.ordinal_position - 1)::int AS cid,
                            c.column_name AS name,
                            c.data_type AS type,
                            CASE WHEN c.is_nullable = 'NO' THEN 1 ELSE 0 END AS notnull,
                            c.column_default AS dflt_value,
                            CASE WHEN pk.column_name IS NOT NULL THEN 1 ELSE 0 END AS pk
                        FROM information_schema.columns c
                        LEFT JOIN (
                            SELECT kcu.column_name
                            FROM information_schema.table_constraints tc
                            JOIN information_schema.key_column_usage kcu
                              ON tc.constraint_name = kcu.constraint_name
                             AND tc.table_schema = kcu.table_schema
                            WHERE tc.table_name = %s
                              AND tc.constraint_type = 'PRIMARY KEY'
                        ) pk ON pk.column_name = c.column_name
                        WHERE c.table_name = %s
                        ORDER BY c.ordinal_position
                        """,
                        (tbl, tbl)
                    )
                except Exception:
                    self._cur.execute("SELECT 1 WHERE FALSE")
                return self._cur
            self._cur.execute("SELECT 1 WHERE FALSE")
            return self._cur

        adapted = _adapt_sql(sql)
        if adapted is None:
            self._cur.execute("SELECT 1 WHERE FALSE")
            return self._cur

        # For INSERTs without RETURNING, add RETURNING id only if table has id column
        a_upper = adapted.strip().upper()
        if a_upper.startswith("INSERT") and "RETURNING" not in a_upper:
            m = re.match(r'INSERT\s+INTO\s+["\']?(\w+)', adapted, re.IGNORECASE)
            if m and self._has_id_column(m.group(1)):
                adapted = adapted.rstrip(";").rstrip() + " RETURNING id"

        self._cur.execute(adapted, params)

        if "RETURNING ID" in adapted.upper():
            try:
                row = self._cur.fetchone()
                if row:
                    self.lastrowid = row[0]
            except Exception:
                pass

        return self._cur

    def fetchall(self):
        return self._cur.fetchall()

    def fetchone(self):
        return self._cur.fetchone()

    @property
    def rowcount(self):
        return self._cur.rowcount

    def __getattr__(self, name):
        return getattr(self._cur, name)

    def close(self):
        return self._cur.close()


class PgConnectionWrapper:
    """Wraps psycopg2 connection to provide SQLite-compatible interface."""

    def __init__(self, pg_conn):
        self._conn = pg_conn

    def cursor(self):
        return PgCursorWrapper(self._conn.cursor())

    def execute(self, sql, params=()):
        adapted = _adapt_sql(sql)
        if adapted is None:
            return self._conn.cursor()
        cur = self._conn.cursor()
        cur.execute(adapted, params)
        return cur

    def commit(self):
        return self._conn.commit()

    def rollback(self):
        return self._conn.rollback()

    def close(self):
        return self._conn.close()

    def __getattr__(self, name):
        return getattr(self._conn, name)


_PG_POOL = None
_PG_POOL_LOCK = threading.Lock()
_PG_POOL_COND = threading.Condition(_PG_POOL_LOCK)
_PG_POOL_FAILED = False
_PG_POOL_FAILED_AT = 0.0
_PG_CONN_LAST_USED = {}
_PG_CONN_LAST_USED_LOCK = threading.Lock()


def _env_int(name, default, minimum=1, maximum=None):
    try:
        value = int(os.environ.get(name, default))
    except (TypeError, ValueError):
        value = int(default)
    value = max(minimum, value)
    if maximum is not None:
        value = min(maximum, value)
    return value


def _env_float(name, default, minimum=0.0):
    try:
        value = float(os.environ.get(name, default))
    except (TypeError, ValueError):
        value = float(default)
    return max(minimum, value)


# Keep the pool small for Render free-tier memory and Neon connection limits.
# A modest bump over the previous max of 6 absorbs Mini App request bursts;
# waiters block briefly instead of stampeding onto the idle shared connection.
PG_POOL_MINCONN = _env_int("PG_POOL_MINCONN", 1, minimum=1, maximum=8)
PG_POOL_MAXCONN = _env_int("PG_POOL_MAXCONN", 8, minimum=PG_POOL_MINCONN, maximum=16)
PG_POOL_BORROW_TIMEOUT_SEC = _env_float("PG_POOL_BORROW_TIMEOUT_SEC", 4.0, minimum=0.1)
PG_POOL_PING_IDLE_SEC = _env_float("PG_POOL_PING_IDLE_SEC", 20.0, minimum=1.0)
PG_POOL_INIT_RETRY_SEC = _env_float("PG_POOL_INIT_RETRY_SEC", 30.0, minimum=1.0)


def pg_connect_kwargs():
    """Client-side TCP keepalives so Neon/network drops are detected promptly."""
    return {
        "keepalives": 1,
        "keepalives_idle": 30,
        "keepalives_interval": 10,
        "keepalives_count": 3,
        "connect_timeout": 10,
    }


def connect_postgres():
    """Open a new PostgreSQL connection using DATABASE_URL."""
    import psycopg2
    pg_conn = psycopg2.connect(DATABASE_URL, **pg_connect_kwargs())
    pg_conn.autocommit = False
    return pg_conn


def get_pg_pool():
    """Return a process-wide ThreadedConnectionPool, or None if pooling is unavailable."""
    global _PG_POOL, _PG_POOL_FAILED, _PG_POOL_FAILED_AT
    if not USE_POSTGRES:
        return None
    if _PG_POOL is not None:
        return _PG_POOL
    if _PG_POOL_FAILED and (time.monotonic() - _PG_POOL_FAILED_AT) < PG_POOL_INIT_RETRY_SEC:
        return None
    with _PG_POOL_LOCK:
        if _PG_POOL is not None:
            return _PG_POOL
        if _PG_POOL_FAILED and (time.monotonic() - _PG_POOL_FAILED_AT) < PG_POOL_INIT_RETRY_SEC:
            return None
        try:
            from psycopg2.pool import ThreadedConnectionPool
            _PG_POOL = ThreadedConnectionPool(
                PG_POOL_MINCONN,
                PG_POOL_MAXCONN,
                DATABASE_URL,
                **pg_connect_kwargs(),
            )
            _PG_POOL_FAILED = False
            logging.info(
                "db_compat: PostgreSQL pool ready (minconn=%s, maxconn=%s, borrow_timeout=%.1fs)",
                PG_POOL_MINCONN,
                PG_POOL_MAXCONN,
                PG_POOL_BORROW_TIMEOUT_SEC,
            )
            return _PG_POOL
        except Exception as exc:
            _PG_POOL_FAILED = True
            _PG_POOL_FAILED_AT = time.monotonic()
            logging.warning("db_compat: PostgreSQL pool init failed, using single connection: %s", exc)
            return None


def _pg_connection_broken(pg_conn):
    try:
        return pg_conn is None or bool(getattr(pg_conn, "closed", 0))
    except Exception:
        return True


def _mark_pg_conn_used(pg_conn):
    if pg_conn is None:
        return
    with _PG_CONN_LAST_USED_LOCK:
        _PG_CONN_LAST_USED[id(pg_conn)] = time.monotonic()


def _forget_pg_conn(pg_conn):
    if pg_conn is None:
        return
    with _PG_CONN_LAST_USED_LOCK:
        _PG_CONN_LAST_USED.pop(id(pg_conn), None)


def _pg_conn_needs_ping(pg_conn):
    with _PG_CONN_LAST_USED_LOCK:
        last_used = _PG_CONN_LAST_USED.get(id(pg_conn))
    if last_used is None:
        return True
    return (time.monotonic() - last_used) >= PG_POOL_PING_IDLE_SEC


def ping_pg_connection(pg_conn):
    """Return True when a live PostgreSQL connection answers SELECT 1."""
    if _pg_connection_broken(pg_conn):
        return False
    prev_autocommit = None
    cur = None
    try:
        prev_autocommit = bool(getattr(pg_conn, "autocommit", False))
        pg_conn.autocommit = True
        cur = pg_conn.cursor()
        cur.execute("SELECT 1")
        cur.fetchone()
        _mark_pg_conn_used(pg_conn)
        return True
    except Exception:
        return False
    finally:
        if cur is not None:
            try:
                cur.close()
            except Exception:
                pass
        if prev_autocommit is not None:
            try:
                pg_conn.autocommit = prev_autocommit
            except Exception:
                pass


def _pg_connection_usable(pg_conn, ping=False):
    if _pg_connection_broken(pg_conn):
        return False
    if ping or _pg_conn_needs_ping(pg_conn):
        return ping_pg_connection(pg_conn)
    return True


def revive_pg_wrapper(wrapper, ping=True):
    """
    Reconnect a PgConnectionWrapper in place when its socket is closed or stale.
    In-place revival keeps schema helpers that hold the original wrapper usable.
    """
    if wrapper is None:
        return None
    raw = getattr(wrapper, "_conn", wrapper)
    if _pg_connection_usable(raw, ping=ping):
        return wrapper
    try:
        raw.close()
    except Exception:
        pass
    _forget_pg_conn(raw)
    new_raw = connect_postgres()
    if hasattr(wrapper, "_conn"):
        wrapper._conn = new_raw
        _mark_pg_conn_used(new_raw)
        return wrapper
    return PgConnectionWrapper(new_raw)


def _discard_pooled_connection(pool, raw):
    if raw is None:
        return
    _forget_pg_conn(raw)
    try:
        pool.putconn(raw, close=True)
    except Exception:
        try:
            raw.close()
        except Exception:
            pass


def _pool_getconn_wait(pool, timeout):
    """Borrow from psycopg2's non-blocking pool, waiting briefly when exhausted."""
    deadline = time.monotonic() + max(0.0, float(timeout))
    while True:
        try:
            return pool.getconn()
        except Exception as exc:
            msg = str(exc).lower()
            exhausted = type(exc).__name__ == "PoolError" or "exhausted" in msg
            if not exhausted:
                raise
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise
            with _PG_POOL_COND:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise
                _PG_POOL_COND.wait(timeout=min(0.1, remaining))


def borrow_pg_connection(timeout=None):
    """
    Borrow a pooled PostgreSQL connection.
    Returns (wrapper, borrowed) where borrowed is True when the caller must return it.
    Returns (None, False) when pooling is unavailable or the wait timed out.
    """
    pool = get_pg_pool()
    if pool is None:
        return None, False
    wait_for = PG_POOL_BORROW_TIMEOUT_SEC if timeout is None else float(timeout)
    deadline = time.monotonic() + max(0.0, wait_for)
    raw = None
    discarded = 0
    try:
        while True:
            remaining = deadline - time.monotonic()
            raw = _pool_getconn_wait(pool, max(0.0, remaining))
            if _pg_connection_usable(raw, ping=False):
                raw.autocommit = False
                _mark_pg_conn_used(raw)
                return PgConnectionWrapper(raw), True
            _discard_pooled_connection(pool, raw)
            raw = None
            discarded += 1
            if discarded >= max(2, PG_POOL_MAXCONN):
                raise RuntimeError("no healthy PostgreSQL connections in pool")
    except Exception as exc:
        logging.warning("db_compat: pool borrow failed: %s", exc)
        if raw is not None:
            _discard_pooled_connection(pool, raw)
        return None, False


def return_pg_connection(wrapper, close=False):
    """Return a borrowed PostgreSQL connection to the pool."""
    if wrapper is None:
        return
    pool = get_pg_pool()
    raw = getattr(wrapper, "_conn", wrapper)
    discard = bool(close or _pg_connection_broken(raw))
    if pool is None:
        if discard:
            try:
                raw.close()
            except Exception:
                pass
            _forget_pg_conn(raw)
        return
    try:
        if discard:
            _forget_pg_conn(raw)
        else:
            _mark_pg_conn_used(raw)
        pool.putconn(raw, close=discard)
    except Exception:
        try:
            raw.close()
        except Exception:
            pass
        _forget_pg_conn(raw)
    finally:
        with _PG_POOL_COND:
            _PG_POOL_COND.notify()


def is_pg_disconnect_error(exc):
    """True when a PostgreSQL error likely means the connection should be discarded."""
    name = type(exc).__name__
    if name in ("OperationalError", "InterfaceError"):
        return True
    msg = str(exc).lower()
    needles = (
        "connection already closed",
        "connection not open",
        "server closed the connection",
        "terminating connection",
        "could not connect",
        "connection timed out",
        "ssl connection has been closed",
        "broken pipe",
    )
    return any(n in msg for n in needles)


def get_connection():
    """
    Create database connection based on environment.
    Returns (connection, db_type) where db_type is 'sqlite' or 'postgres'.
    """
    if USE_POSTGRES:
        logging.info("db_compat: using PostgreSQL backend")
        pg_conn = connect_postgres()
        wrapper = PgConnectionWrapper(pg_conn)
        _mark_pg_conn_used(pg_conn)
        return wrapper, 'postgres'
    else:
        import sqlite3
        _data_dir = os.environ.get("DATA_DIR", "")
        if _data_dir:
            os.makedirs(_data_dir, exist_ok=True)
            DB_PATH = os.path.join(_data_dir, "bot.db")
        else:
            DB_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "bot.db")
        logging.info(f"db_compat: using SQLite backend ({DB_PATH})")
        sqlite_conn = sqlite3.connect(DB_PATH, check_same_thread=False)
        sqlite_conn.execute("PRAGMA journal_mode=WAL")
        sqlite_conn.execute("PRAGMA synchronous=FULL")
        sqlite_conn.commit()
        return sqlite_conn, 'sqlite'


def sql_amount_int(column="amount"):
    """Portable integer expression for orders.amount (TEXT, NULL, or empty)."""
    col = str(column or "amount").strip()
    if not _AMOUNT_COLUMN_RE.fullmatch(col):
        raise ValueError(f"unsupported amount column: {column}")
    return f"CAST(COALESCE(NULLIF(TRIM(CAST({col} AS TEXT)), ''), '0') AS INTEGER)"


def _connection_uses_postgres(connection):
    """True when this process or connection is talking to PostgreSQL."""
    if isinstance(connection, PgConnectionWrapper):
        return True
    try:
        import sqlite3
        if isinstance(connection, sqlite3.Connection):
            return False
    except Exception:
        pass
    module_name = type(connection).__module__ if connection is not None else ""
    if module_name.startswith("sqlite3"):
        return False
    if USE_POSTGRES:
        return True
    return False


def upgrade_telegram_id_columns_to_bigint(connection):
    """
    Idempotent PostgreSQL migration: widen 32-bit Telegram ID columns to BIGINT.
    Safe to run on every boot. SQLite INTEGER already stores 64-bit values.
    Returns a list of (table, column) pairs that were altered.
    """
    altered = []
    if connection is None:
        return altered
    try:
        import sqlite3
        if isinstance(connection, sqlite3.Connection):
            return altered
    except Exception:
        pass
    if not _connection_uses_postgres(connection):
        return altered

    placeholders = ",".join("?" for _ in TELEGRAM_ID_COLUMN_NAMES)
    scan_sql = f"""
        SELECT table_name, column_name
        FROM information_schema.columns
        WHERE table_schema = current_schema()
          AND data_type = 'integer'
          AND (
            column_name IN ({placeholders})
            OR (table_name = 'admins' AND column_name = 'id')
          )
        ORDER BY table_name, ordinal_position
    """
    cur = connection.cursor()
    try:
        cur.execute(scan_sql, TELEGRAM_ID_COLUMN_NAMES)
        rows = list(cur.fetchall() or [])
    except Exception as exc:
        logging.warning("telegram id BIGINT scan failed: %s", exc)
        try:
            connection.rollback()
        except Exception:
            pass
        return altered

    for row in rows:
        table = str(row[0] or "")
        column = str(row[1] or "")
        if not _SAFE_SQL_IDENT.fullmatch(table) or not _SAFE_SQL_IDENT.fullmatch(column):
            continue
        if column not in TELEGRAM_ID_COLUMN_NAMES and not (table == "admins" and column == "id"):
            continue
        alter_sql = f'ALTER TABLE "{table}" ALTER COLUMN "{column}" TYPE BIGINT'
        try:
            cur.execute(alter_sql)
            connection.commit()
            altered.append((table, column))
            logging.info("Upgraded %s.%s from INTEGER to BIGINT", table, column)
        except Exception as exc:
            logging.warning("telegram id BIGINT upgrade skipped for %s.%s: %s", table, column, exc)
            try:
                connection.rollback()
            except Exception:
                pass
    return altered


def get_table_columns(connection, table_name):
    """
    Get list of column names for a table.
    Works with both SQLite (PRAGMA) and PostgreSQL (information_schema).
    Uses '?' placeholders so PgCursorWrapper can adapt them to '%s'.
    """
    def _read(conn_obj):
        cur = conn_obj.cursor()
        if _connection_uses_postgres(conn_obj):
            cur.execute(
                "SELECT column_name FROM information_schema.columns WHERE table_name = ? ORDER BY ordinal_position",
                (table_name,)
            )
            return [r[0] for r in cur.fetchall()]
        cur.execute(f"PRAGMA table_info({table_name})")
        return [r[1] for r in cur.fetchall()]

    try:
        if isinstance(connection, PgConnectionWrapper):
            revive_pg_wrapper(connection, ping=False)
        return _read(connection)
    except Exception as exc:
        try:
            connection.rollback()
        except Exception:
            pass
        if isinstance(connection, PgConnectionWrapper) and is_pg_disconnect_error(exc):
            revive_pg_wrapper(connection, ping=False)
            return _read(connection)
        raise


def table_exists(connection, table_name):
    """Check if a table exists."""
    cur = connection.cursor()
    try:
        if _connection_uses_postgres(connection):
            cur.execute(
                "SELECT EXISTS (SELECT FROM information_schema.tables WHERE table_name = ?)",
                (table_name,)
            )
            row = cur.fetchone()
            return bool(row[0]) if row else False
        cur.execute("SELECT name FROM sqlite_master WHERE type='table' AND name=?", (table_name,))
        return cur.fetchone() is not None
    except Exception:
        try:
            connection.rollback()
        except Exception:
            pass
        raise
