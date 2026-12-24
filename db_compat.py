"""
Database compatibility layer.
Supports both SQLite (local dev) and PostgreSQL (Railway production).
Auto-detects via DATABASE_URL environment variable.
"""
import os
import re
import logging
import threading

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

# Maps table name -> primary key column for INSERT OR REPLACE translation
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
    'channel_posts': None,
    'monthly_leaderboard_rewards': None,
    'order_share_notices': 'order_id',
    'vip_weekly_spins': 'user_id',
    'vip_order_activations': 'order_id',
    'vip_emperor_gifts': None,
    'known_users': 'user_id',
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
        if pk and pk in cols:
            non_pk = [c for c in cols if c != pk]
            if non_pk:
                set_clause = ', '.join(f'{c}=EXCLUDED.{c}' for c in non_pk)
                sql = re.sub(r'INSERT\s+OR\s+REPLACE\s+INTO', 'INSERT INTO', sql, count=1, flags=re.IGNORECASE)
                sql = sql.rstrip() + f' ON CONFLICT ({pk}) DO UPDATE SET {set_clause}'
            else:
                sql = re.sub(r'INSERT\s+OR\s+REPLACE\s+INTO', 'INSERT INTO', sql, count=1, flags=re.IGNORECASE)
                sql = sql.rstrip() + f' ON CONFLICT ({pk}) DO NOTHING'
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
_PG_POOL_FAILED = False
PG_POOL_MINCONN = 1
PG_POOL_MAXCONN = 6


def get_pg_pool():
    """Return a process-wide ThreadedConnectionPool, or None if pooling is unavailable."""
    global _PG_POOL, _PG_POOL_FAILED
    if not USE_POSTGRES or _PG_POOL_FAILED:
        return None
    if _PG_POOL is not None:
        return _PG_POOL
    with _PG_POOL_LOCK:
        if _PG_POOL is not None:
            return _PG_POOL
        if _PG_POOL_FAILED:
            return None
        try:
            from psycopg2.pool import ThreadedConnectionPool
            _PG_POOL = ThreadedConnectionPool(PG_POOL_MINCONN, PG_POOL_MAXCONN, DATABASE_URL)
            logging.info(
                "db_compat: PostgreSQL pool ready (minconn=%s, maxconn=%s)",
                PG_POOL_MINCONN,
                PG_POOL_MAXCONN,
            )
            return _PG_POOL
        except Exception as exc:
            _PG_POOL_FAILED = True
            logging.warning("db_compat: PostgreSQL pool init failed, using single connection: %s", exc)
            return None


def _pg_connection_broken(pg_conn):
    try:
        return pg_conn is None or bool(getattr(pg_conn, "closed", 0))
    except Exception:
        return True


def borrow_pg_connection():
    """
    Borrow a pooled PostgreSQL connection.
    Returns (wrapper, borrowed) where borrowed is True when the caller must return it.
    Returns (None, False) when pooling is unavailable.
    """
    pool = get_pg_pool()
    if pool is None:
        return None, False
    raw = None
    try:
        raw = pool.getconn()
        if _pg_connection_broken(raw):
            try:
                pool.putconn(raw, close=True)
            except Exception:
                try:
                    raw.close()
                except Exception:
                    pass
            raw = pool.getconn()
        raw.autocommit = False
        return PgConnectionWrapper(raw), True
    except Exception as exc:
        logging.warning("db_compat: pool borrow failed: %s", exc)
        if raw is not None:
            try:
                pool.putconn(raw, close=True)
            except Exception:
                pass
        return None, False


def return_pg_connection(wrapper, close=False):
    """Return a borrowed PostgreSQL connection to the pool."""
    if wrapper is None:
        return
    pool = get_pg_pool()
    raw = getattr(wrapper, "_conn", wrapper)
    if pool is None:
        if close:
            try:
                raw.close()
            except Exception:
                pass
        return
    try:
        pool.putconn(raw, close=bool(close or _pg_connection_broken(raw)))
    except Exception:
        try:
            raw.close()
        except Exception:
            pass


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
        import psycopg2
        logging.info("db_compat: using PostgreSQL backend")
        pg_conn = psycopg2.connect(DATABASE_URL)
        pg_conn.autocommit = False
        wrapper = PgConnectionWrapper(pg_conn)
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
    cur = connection.cursor()
    try:
        if _connection_uses_postgres(connection):
            cur.execute(
                "SELECT column_name FROM information_schema.columns WHERE table_name = ? ORDER BY ordinal_position",
                (table_name,)
            )
            return [r[0] for r in cur.fetchall()]
        cur.execute(f"PRAGMA table_info({table_name})")
        return [r[1] for r in cur.fetchall()]
    except Exception:
        try:
            connection.rollback()
        except Exception:
            pass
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
