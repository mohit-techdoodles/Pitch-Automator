import csv
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional, List, Dict, Any, Tuple

try:
    import psycopg2
    import psycopg2.extras
    from psycopg2.pool import ThreadedConnectionPool
    HAS_PSYCOPG2 = True
except ImportError:
    HAS_PSYCOPG2 = False


_POOL_LOCK = threading.Lock()
_PG_POOLS: Dict[str, Any] = {}
_INITIALIZED_DBS: set = set()


def utc_now() -> datetime:
    """Return current UTC datetime."""
    return datetime.now(timezone.utc)


def utc_now_iso() -> str:
    """Return current UTC datetime in ISO 8601 format."""
    return utc_now().isoformat()


def is_postgres(db_path: Optional[str]) -> bool:
    """Return True if db_path is a PostgreSQL / Neon connection URI."""
    if not db_path:
        return False
    return str(db_path).strip().lower().startswith(("postgres://", "postgresql://"))


def normalize_pg_dsn(dsn: str) -> str:
    """Normalize PostgreSQL URI and ensure SSL is enabled for cloud hosts."""
    clean = dsn.strip()
    if clean.startswith("postgres://"):
        clean = "postgresql://" + clean[len("postgres://"):]
    if "sslmode=" not in clean and "localhost" not in clean and "127.0.0.1" not in clean:
        sep = "&" if "?" in clean else "?"
        clean = f"{clean}{sep}sslmode=require"
    return clean


def mask_db_target(db_path: str) -> str:
    """Return a safe display label for the active database without exposing credentials."""
    if is_postgres(db_path):
        try:
            after_at = db_path.split("@", 1)[-1].split("?", 1)[0]
            return f"Neon PostgreSQL ({after_at})"
        except Exception:
            return "Neon PostgreSQL (Cloud Persistent)"
    return f"Local SQLite ({db_path})"


def _get_pg_pool(dsn: str):
    """Get or create a thread-safe PostgreSQL connection pool for the given DSN."""
    if not HAS_PSYCOPG2:
        raise RuntimeError(
            "psycopg2-binary is required for PostgreSQL/Neon support. Install with: pip install psycopg2-binary"
        )
    norm_dsn = normalize_pg_dsn(dsn)
    with _POOL_LOCK:
        pool = _PG_POOLS.get(norm_dsn)
        if pool is None or pool.closed:
            pool = ThreadedConnectionPool(minconn=1, maxconn=5, dsn=norm_dsn, connect_timeout=10)
            _PG_POOLS[norm_dsn] = pool
        return pool


def _acquire_pg_conn(dsn: str):
    """Acquire a healthy PostgreSQL connection, transparently recovering from Neon idle disconnects."""
    pool = _get_pg_pool(dsn)
    conn = pool.getconn()
    try:
        if conn.closed:
            raise psycopg2.InterfaceError("Connection already closed")
        with conn.cursor() as cur:
            cur.execute("SELECT 1")
        return pool, conn
    except Exception:
        try:
            pool.putconn(conn, close=True)
        except Exception:
            pass
        # Recreate a fresh pool if all sockets went stale after Neon scale-to-zero
        norm_dsn = normalize_pg_dsn(dsn)
        with _POOL_LOCK:
            try:
                old_pool = _PG_POOLS.pop(norm_dsn, None)
                if old_pool and not old_pool.closed:
                    old_pool.closeall()
            except Exception:
                pass
        pool = _get_pg_pool(dsn)
        conn = pool.getconn()
        return pool, conn


def get_db_connection(db_path: str) -> sqlite3.Connection:
    """Connect to SQLite database with row factory enabled (used for local SQLite mode)."""
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    return conn


@contextmanager
def db_session(db_path: str):
    """
    Unified database session context manager supporting both Neon PostgreSQL and SQLite.
    Yields (conn, cursor, pg_mode). Commits cleanly on exit or rolls back on exception.
    """
    if is_postgres(db_path):
        pool, conn = _acquire_pg_conn(db_path)
        cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
        try:
            yield conn, cur, True
            conn.commit()
        except Exception:
            try:
                conn.rollback()
            except Exception:
                pass
            raise
        finally:
            try:
                cur.close()
            except Exception:
                pass
            try:
                pool.putconn(conn, close=bool(conn.closed))
            except Exception:
                pass
    else:
        conn = get_db_connection(db_path)
        cur = conn.cursor()
        try:
            yield conn, cur, False
            conn.commit()
        except Exception:
            try:
                conn.rollback()
            except Exception:
                pass
            raise
        finally:
            try:
                cur.close()
            except Exception:
                pass
            conn.close()


def _ph(pg_mode: bool) -> str:
    """Return SQL parameter placeholder for active backend."""
    return "%s" if pg_mode else "?"


def test_database_connection(db_path: str) -> Tuple[bool, str]:
    """Verify database connectivity and ensure schema is initialized."""
    try:
        init_db(db_path, force=True)
        with db_session(db_path) as (_, cur, pg_mode):
            cur.execute("SELECT COUNT(*) AS cnt FROM leads")
            row = cur.fetchone()
            cnt = row["cnt"] if row else 0
        backend = "Neon PostgreSQL" if is_postgres(db_path) else "Local SQLite"
        return True, f"Connected to {backend} ({cnt} lead(s) stored)."
    except Exception as e:
        return False, f"Database connection failed: {str(e)}"


def init_db(db_path: str, force: bool = False) -> None:
    """Initialize required tables in Neon PostgreSQL or SQLite."""
    cache_key = normalize_pg_dsn(db_path) if is_postgres(db_path) else str(db_path)
    if not force and cache_key in _INITIALIZED_DBS:
        return

    with db_session(db_path) as (_, cur, pg_mode):
        id_col = "id SERIAL PRIMARY KEY" if pg_mode else "id INTEGER PRIMARY KEY AUTOINCREMENT"
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS leads (
                email TEXT PRIMARY KEY,
                company TEXT NOT NULL,
                country TEXT DEFAULT '',
                website TEXT DEFAULT '',
                current_step INTEGER DEFAULT 0,
                status TEXT DEFAULT 'PENDING',
                next_send_at TEXT,
                root_message_id TEXT,
                last_message_id TEXT,
                updated_at TEXT
            );
            """
        )
        cur.execute(
            f"""
            CREATE TABLE IF NOT EXISTS send_log (
                {id_col},
                email TEXT NOT NULL,
                step_number INTEGER NOT NULL,
                message_id TEXT NOT NULL,
                sent_date_utc TEXT NOT NULL,
                sent_at_utc TEXT NOT NULL
            );
            """
        )
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS sequence_templates (
                step INTEGER PRIMARY KEY,
                delay_days INTEGER DEFAULT 0,
                subject TEXT NOT NULL,
                body TEXT NOT NULL,
                updated_at TEXT
            );
            """
        )
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS app_settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL,
                updated_at TEXT
            );
            """
        )

    _INITIALIZED_DBS.add(cache_key)


def _extract_lead_field(row: Dict[str, Any], candidate_keys: List[str]) -> str:
    """
    Intelligently find field value using case-insensitive and substring matching.
    Filters out placeholder values like 'Not listed', 'Not found', '—', etc.
    """
    lower_map = {str(k).strip().lower(): str(v).strip() for k, v in row.items() if v is not None}
    invalid_placeholders = {"not listed", "not found", "not found on maps", "none", "null", "n/a", "—", "-", "nan"}

    # 1. Exact match pass
    for cand in candidate_keys:
        cand_l = cand.lower()
        if cand_l in lower_map and lower_map[cand_l]:
            val = lower_map[cand_l]
            if val.lower() not in invalid_placeholders:
                return val

    # 2. Substring match pass
    for cand in candidate_keys:
        cand_l = cand.lower()
        for k, val in lower_map.items():
            if cand_l in k and val:
                if val.lower() not in invalid_placeholders:
                    return val

    return ""


def import_leads_from_rows(db_path: str, rows: List[Dict[str, Any]]) -> Tuple[int, int]:
    """
    Insert leads from row dictionaries using conflict-ignore so existing states are preserved.
    Supports standard CSVs as well as Lead Scrapper hotel exports (Hotel Name, Direct Email, etc.).
    Returns: (inserted_count, ignored_count)
    """
    init_db(db_path)
    now_iso = utc_now_iso()

    email_aliases = ["direct email", "email", "mail", "e-mail", "contact email", "email address"]
    company_aliases = ["hotel name", "company", "business name", "place name", "organization", "hotel", "name"]
    website_aliases = ["official website", "website", "url", "web", "site", "domain"]
    country_aliases = ["country", "city", "street address", "location", "state", "address"]

    unique_rows: Dict[str, Tuple[str, str, str, str, str, str]] = {}
    intra_csv_duplicates = 0

    for r in rows:
        email = _extract_lead_field(r, email_aliases).lower()
        if not email or "@" not in email:
            continue

        if email in unique_rows:
            intra_csv_duplicates += 1
            continue

        company = _extract_lead_field(r, company_aliases) or "there"
        country = _extract_lead_field(r, country_aliases)
        website = _extract_lead_field(r, website_aliases)
        unique_rows[email] = (email, company, country, website, now_iso, now_iso)

    if not unique_rows:
        return 0, intra_csv_duplicates

    tuples = list(unique_rows.values())
    inserted = 0

    with db_session(db_path) as (_, cur, pg_mode):
        if pg_mode:
            values = [(e, c, co, w, 0, "PENDING", n1, n2) for (e, c, co, w, n1, n2) in tuples]
            inserted_rows = psycopg2.extras.execute_values(
                cur,
                """
                INSERT INTO leads (
                    email, company, country, website, current_step, status, next_send_at, updated_at
                ) VALUES %s
                ON CONFLICT(email) DO NOTHING
                RETURNING email
                """,
                values,
                fetch=True,
            )
            inserted = len(inserted_rows)
        else:
            for e, c, co, w, n1, n2 in tuples:
                cur.execute(
                    """
                    INSERT OR IGNORE INTO leads (
                        email, company, country, website, current_step, status, next_send_at, updated_at
                    ) VALUES (?, ?, ?, ?, 0, 'PENDING', ?, ?)
                    """,
                    (e, c, co, w, n1, n2),
                )
                if cur.rowcount > 0:
                    inserted += 1

    ignored = (len(tuples) - inserted) + intra_csv_duplicates
    return inserted, ignored


def import_csv_file(db_path: str, csv_filepath: str) -> Tuple[int, int]:
    """Import leads from a CSV file path."""
    if not Path(csv_filepath).exists():
        return 0, 0

    rows = []
    with open(csv_filepath, mode="r", encoding="utf-8-sig") as f:
        reader = csv.DictReader(f)
        for row in reader:
            clean_row = {k.strip().lower(): v.strip() for k, v in row.items() if k}
            rows.append(clean_row)

    return import_leads_from_rows(db_path, rows)


def get_lead_stats(db_path: str) -> Dict[str, int]:
    """Get count of leads per status."""
    init_db(db_path)
    stats = {
        "TOTAL": 0,
        "PENDING": 0,
        "IN_SEQUENCE": 0,
        "REPLIED": 0,
        "BOUNCED": 0,
        "UNSUBSCRIBED": 0,
        "COMPLETED": 0,
    }
    with db_session(db_path) as (_, cur, _):
        cur.execute(
            """
            SELECT status, COUNT(*) as cnt
            FROM leads
            GROUP BY status
            """
        )
        rows = cur.fetchall()
        total = 0
        for r in rows:
            st = r["status"]
            cnt = int(r["cnt"])
            stats[st] = cnt
            total += cnt
        stats["TOTAL"] = total
    return stats


def get_daily_sent_count(db_path: str, date_utc: Optional[str] = None) -> int:
    """Return count of emails sent for a given UTC date (defaults to today)."""
    init_db(db_path)
    if not date_utc:
        date_utc = utc_now().strftime("%Y-%m-%d")

    with db_session(db_path) as (_, cur, pg_mode):
        p = _ph(pg_mode)
        cur.execute(f"SELECT COUNT(*) AS cnt FROM send_log WHERE sent_date_utc = {p}", (date_utc,))
        row = cur.fetchone()
        return int(row["cnt"]) if row else 0


def get_leads(
    db_path: str,
    status: Optional[str] = None,
    search: Optional[str] = None,
    limit: int = 100,
    offset: int = 0,
) -> List[Dict[str, Any]]:
    """Retrieve filtered leads list."""
    init_db(db_path)
    with db_session(db_path) as (_, cur, pg_mode):
        p = _ph(pg_mode)
        like_op = "ILIKE" if pg_mode else "LIKE"
        query = "SELECT * FROM leads WHERE 1=1"
        params: List[Any] = []

        if status and status != "ALL":
            query += f" AND status = {p}"
            params.append(status)

        if search:
            query += f" AND (email {like_op} {p} OR company {like_op} {p} OR website {like_op} {p})"
            term = f"%{search}%"
            params.extend([term, term, term])

        query += f" ORDER BY updated_at DESC LIMIT {p} OFFSET {p}"
        params.extend([limit, offset])

        cur.execute(query, params)
        rows = cur.fetchall()
        return [dict(r) for r in rows]


def get_due_leads(
    db_path: str, max_step: int = 3, limit: Optional[int] = None, ignore_delay: bool = False
) -> List[Dict[str, Any]]:
    """
    Get leads that are due to receive their next pitch sequence:
    1. PENDING leads (ready for Step 1)
    2. IN_SEQUENCE leads (ready for Step 2 or 3)
    If ignore_delay is True, ignores next_send_at timestamp (useful for testing or immediate sends).
    """
    init_db(db_path)
    now_iso = utc_now_iso()

    with db_session(db_path) as (_, cur, pg_mode):
        p = _ph(pg_mode)
        if ignore_delay:
            query = f"""
                SELECT * FROM leads
                WHERE (
                    status = 'PENDING'
                    OR
                    (status = 'IN_SEQUENCE' AND current_step < {p})
                )
                ORDER BY current_step ASC, updated_at ASC
            """
            params: List[Any] = [max_step]
        else:
            query = f"""
                SELECT * FROM leads
                WHERE (
                    (status = 'PENDING' AND (next_send_at IS NULL OR next_send_at <= {p}))
                    OR
                    (status = 'IN_SEQUENCE' AND next_send_at <= {p} AND current_step < {p})
                )
                ORDER BY current_step DESC, next_send_at ASC
            """
            params = [now_iso, now_iso, max_step]

        if limit is not None and limit > 0:
            query += f" LIMIT {p}"
            params.append(limit)

        cur.execute(query, params)
        rows = cur.fetchall()
        return [dict(r) for r in rows]


def get_active_in_sequence_leads(db_path: str) -> List[Dict[str, Any]]:
    """Return leads currently in IN_SEQUENCE with a sent message ID for IMAP sync."""
    init_db(db_path)
    with db_session(db_path) as (_, cur, _):
        cur.execute(
            """
            SELECT email, company, last_message_id, root_message_id
            FROM leads
            WHERE status = 'IN_SEQUENCE' AND last_message_id IS NOT NULL
            """
        )
        return [dict(r) for r in cur.fetchall()]


def update_lead_status(db_path: str, email: str, new_status: str) -> None:
    """Update a lead's status (e.g. UNSUBSCRIBED, REPLIED, BOUNCED)."""
    init_db(db_path)
    now_iso = utc_now_iso()
    with db_session(db_path) as (_, cur, pg_mode):
        p = _ph(pg_mode)
        cur.execute(
            f"UPDATE leads SET status = {p}, updated_at = {p} WHERE email = {p}",
            (new_status, now_iso, email),
        )


def record_pitch_sent(
    db_path: str,
    email: str,
    step_number: int,
    message_id: str,
    sent_date_utc: str,
    sent_at_utc: str,
    root_message_id: str,
    next_send_at: Optional[str],
    new_status: str,
) -> None:
    """Atomically record a dispatched email in send_log and advance the lead's sequence state."""
    init_db(db_path)
    with db_session(db_path) as (_, cur, pg_mode):
        p = _ph(pg_mode)
        cur.execute(
            f"""
            INSERT INTO send_log (email, step_number, message_id, sent_date_utc, sent_at_utc)
            VALUES ({p}, {p}, {p}, {p}, {p})
            """,
            (email, step_number, message_id, sent_date_utc, sent_at_utc),
        )
        cur.execute(
            f"""
            UPDATE leads
            SET current_step = {p},
                status = {p},
                root_message_id = {p},
                last_message_id = {p},
                next_send_at = {p},
                updated_at = {p}
            WHERE email = {p}
            """,
            (step_number, new_status, root_message_id, message_id, next_send_at, sent_at_utc, email),
        )


def get_recent_send_logs(db_path: str, limit: int = 50) -> List[Dict[str, Any]]:
    """Retrieve recent entries from send_log."""
    init_db(db_path)
    with db_session(db_path) as (_, cur, pg_mode):
        p = _ph(pg_mode)
        cur.execute(
            f"""
            SELECT * FROM send_log
            ORDER BY id DESC
            LIMIT {p}
            """,
            (limit,),
        )
        return [dict(r) for r in cur.fetchall()]


def clear_database(db_path: str, clear_logs: bool = True) -> None:
    """Clear all leads and optionally send_log from database (preserves settings & templates)."""
    init_db(db_path)
    with db_session(db_path) as (_, cur, _):
        cur.execute("DELETE FROM leads")
        if clear_logs:
            cur.execute("DELETE FROM send_log")


def get_db_sequences(db_path: str) -> Dict[str, Any]:
    """Retrieve saved sequence templates from database."""
    init_db(db_path)
    with db_session(db_path) as (_, cur, _):
        cur.execute("SELECT step, delay_days, subject, body FROM sequence_templates ORDER BY step ASC")
        rows = cur.fetchall()
        if not rows:
            return {}
        result = {}
        for r in rows:
            s_key = str(r["step"])
            result[s_key] = {
                "step": int(r["step"]),
                "delay_days": int(r["delay_days"]),
                "subject": str(r["subject"]),
                "body": str(r["body"]),
            }
        return result


def save_db_sequences(db_path: str, sequences: Dict[str, Any]) -> None:
    """Persist sequence templates into database."""
    init_db(db_path)
    now_iso = utc_now_iso()
    with db_session(db_path) as (_, cur, pg_mode):
        p = _ph(pg_mode)
        for s_key, s_data in sequences.items():
            step_num = int(s_data.get("step", s_key))
            delay = int(s_data.get("delay_days", 0))
            subject = str(s_data.get("subject", ""))
            body = str(s_data.get("body", ""))
            cur.execute(
                f"""
                INSERT INTO sequence_templates (step, delay_days, subject, body, updated_at)
                VALUES ({p}, {p}, {p}, {p}, {p})
                ON CONFLICT(step) DO UPDATE SET
                    delay_days = excluded.delay_days,
                    subject = excluded.subject,
                    body = excluded.body,
                    updated_at = excluded.updated_at
                """,
                (step_num, delay, subject, body, now_iso),
            )


def get_db_settings(db_path: str) -> Dict[str, str]:
    """Retrieve saved app settings from database."""
    init_db(db_path)
    with db_session(db_path) as (_, cur, _):
        cur.execute("SELECT key, value FROM app_settings")
        rows = cur.fetchall()
        return {str(r["key"]): str(r["value"]) for r in rows}


def save_db_settings(db_path: str, settings: Dict[str, Any]) -> None:
    """Persist app settings into database."""
    init_db(db_path)
    now_iso = utc_now_iso()
    with db_session(db_path) as (_, cur, pg_mode):
        p = _ph(pg_mode)
        for k, v in settings.items():
            cur.execute(
                f"""
                INSERT INTO app_settings (key, value, updated_at)
                VALUES ({p}, {p}, {p})
                ON CONFLICT(key) DO UPDATE SET
                    value = excluded.value,
                    updated_at = excluded.updated_at
                """,
                (str(k), str(v), now_iso),
            )
