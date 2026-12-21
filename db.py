import csv
import re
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

EMAIL_PATTERN = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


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


def _pg_has_column(cur, table: str, column: str) -> bool:
    cur.execute(
        """
        SELECT 1 FROM information_schema.columns
        WHERE table_schema = 'public' AND table_name = %s AND column_name = %s
        """,
        (table, column),
    )
    return cur.fetchone() is not None


def _pg_drop_primary_key(cur, table: str) -> None:
    cur.execute(
        """
        SELECT conname FROM pg_constraint
        WHERE conrelid = %s::regclass AND contype = 'p'
        """,
        (table,),
    )
    row = cur.fetchone()
    if row:
        conname = row["conname"]
        cur.execute(f'ALTER TABLE {table} DROP CONSTRAINT "{conname}"')


def _sqlite_columns(cur, table: str) -> List[str]:
    cur.execute(f"PRAGMA table_info({table})")
    return [r["name"] for r in cur.fetchall()]


def _migrate_multi_campaign_schema(cur, pg_mode: bool) -> None:
    """Safely migrate legacy single-campaign tables to multi-campaign tables without data loss."""
    if pg_mode:
        if not _pg_has_column(cur, "leads", "campaign_id"):
            cur.execute("ALTER TABLE leads ADD COLUMN campaign_id INTEGER NOT NULL DEFAULT 1")
            _pg_drop_primary_key(cur, "leads")
            cur.execute("ALTER TABLE leads ADD PRIMARY KEY (campaign_id, email)")

        if not _pg_has_column(cur, "sequence_templates", "campaign_id"):
            cur.execute("ALTER TABLE sequence_templates ADD COLUMN campaign_id INTEGER NOT NULL DEFAULT 1")
            _pg_drop_primary_key(cur, "sequence_templates")
            cur.execute("ALTER TABLE sequence_templates ADD PRIMARY KEY (campaign_id, step)")

        if not _pg_has_column(cur, "send_log", "campaign_id"):
            cur.execute("ALTER TABLE send_log ADD COLUMN campaign_id INTEGER NOT NULL DEFAULT 1")
    else:
        lead_cols = _sqlite_columns(cur, "leads")
        if "campaign_id" not in lead_cols:
            cur.execute("ALTER TABLE leads RENAME TO leads_legacy_backup")
            cur.execute(
                """
                CREATE TABLE leads (
                    campaign_id INTEGER NOT NULL DEFAULT 1,
                    email TEXT NOT NULL,
                    company TEXT NOT NULL,
                    country TEXT DEFAULT '',
                    website TEXT DEFAULT '',
                    current_step INTEGER DEFAULT 0,
                    status TEXT DEFAULT 'PENDING',
                    next_send_at TEXT,
                    root_message_id TEXT,
                    last_message_id TEXT,
                    updated_at TEXT,
                    PRIMARY KEY (campaign_id, email)
                )
                """
            )
            cur.execute(
                """
                INSERT INTO leads (
                    campaign_id, email, company, country, website,
                    current_step, status, next_send_at, root_message_id, last_message_id, updated_at
                )
                SELECT 1, email, company, country, website,
                       current_step, status, next_send_at, root_message_id, last_message_id, updated_at
                FROM leads_legacy_backup
                """
            )
            cur.execute("DROP TABLE leads_legacy_backup")

        seq_cols = _sqlite_columns(cur, "sequence_templates")
        if "campaign_id" not in seq_cols:
            cur.execute("ALTER TABLE sequence_templates RENAME TO sequence_templates_legacy_backup")
            cur.execute(
                """
                CREATE TABLE sequence_templates (
                    campaign_id INTEGER NOT NULL DEFAULT 1,
                    step INTEGER NOT NULL,
                    delay_days INTEGER DEFAULT 0,
                    subject TEXT NOT NULL,
                    body TEXT NOT NULL,
                    updated_at TEXT,
                    PRIMARY KEY (campaign_id, step)
                )
                """
            )
            cur.execute(
                """
                INSERT INTO sequence_templates (campaign_id, step, delay_days, subject, body, updated_at)
                SELECT 1, step, delay_days, subject, body, updated_at
                FROM sequence_templates_legacy_backup
                """
            )
            cur.execute("DROP TABLE sequence_templates_legacy_backup")

        log_cols = _sqlite_columns(cur, "send_log")
        if "campaign_id" not in log_cols:
            cur.execute("ALTER TABLE send_log ADD COLUMN campaign_id INTEGER NOT NULL DEFAULT 1")


def _seed_default_campaigns(cur, pg_mode: bool) -> None:
    """Ensure Campaign 1 and Campaign 2 (Hospitals) exist when campaigns table is empty."""
    cur.execute("SELECT COUNT(*) AS cnt FROM campaigns")
    row = cur.fetchone()
    if row and int(row["cnt"]) > 0:
        return

    now_iso = utc_now_iso()
    p = _ph(pg_mode)
    cur.execute(
        f"INSERT INTO campaigns (id, name, description, created_at) VALUES ({p}, {p}, {p}, {p})",
        (1, "Campaign 1", "Primary outreach campaign", now_iso),
    )
    cur.execute(
        f"INSERT INTO campaigns (id, name, description, created_at) VALUES ({p}, {p}, {p}, {p})",
        (2, "Campaign 2 (Hospitals)", "Hospital & healthcare outreach campaign", now_iso),
    )
    if pg_mode:
        cur.execute(
            "SELECT setval(pg_get_serial_sequence('campaigns', 'id'), COALESCE((SELECT MAX(id) FROM campaigns), 1))"
        )


def test_database_connection(db_path: str) -> Tuple[bool, str]:
    """Verify database connectivity and ensure schema is initialized."""
    try:
        init_db(db_path, force=True)
        with db_session(db_path) as (_, cur, _):
            cur.execute("SELECT COUNT(*) AS cnt FROM leads")
            row = cur.fetchone()
            cnt = row["cnt"] if row else 0
        backend = "Neon PostgreSQL" if is_postgres(db_path) else "Local SQLite"
        return True, f"Connected to {backend} ({cnt} total lead(s) stored)."
    except Exception as e:
        return False, f"Database connection failed: {str(e)}"


def init_db(db_path: str, force: bool = False) -> None:
    """Initialize required tables in Neon PostgreSQL or SQLite and migrate legacy schemas."""
    cache_key = normalize_pg_dsn(db_path) if is_postgres(db_path) else str(db_path)
    if not force and cache_key in _INITIALIZED_DBS:
        return

    with db_session(db_path) as (_, cur, pg_mode):
        id_col = "id SERIAL PRIMARY KEY" if pg_mode else "id INTEGER PRIMARY KEY AUTOINCREMENT"
        cur.execute(
            f"""
            CREATE TABLE IF NOT EXISTS campaigns (
                {id_col},
                name TEXT NOT NULL,
                description TEXT DEFAULT '',
                created_at TEXT
            );
            """
        )
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS leads (
                campaign_id INTEGER NOT NULL DEFAULT 1,
                email TEXT NOT NULL,
                company TEXT NOT NULL,
                country TEXT DEFAULT '',
                website TEXT DEFAULT '',
                current_step INTEGER DEFAULT 0,
                status TEXT DEFAULT 'PENDING',
                next_send_at TEXT,
                root_message_id TEXT,
                last_message_id TEXT,
                updated_at TEXT,
                PRIMARY KEY (campaign_id, email)
            );
            """
        )
        cur.execute(
            f"""
            CREATE TABLE IF NOT EXISTS send_log (
                {id_col},
                campaign_id INTEGER NOT NULL DEFAULT 1,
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
                campaign_id INTEGER NOT NULL DEFAULT 1,
                step INTEGER NOT NULL,
                delay_days INTEGER DEFAULT 0,
                subject TEXT NOT NULL,
                body TEXT NOT NULL,
                updated_at TEXT,
                PRIMARY KEY (campaign_id, step)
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
        _migrate_multi_campaign_schema(cur, pg_mode)
        _seed_default_campaigns(cur, pg_mode)

    _INITIALIZED_DBS.add(cache_key)


# ==========================================
# CAMPAIGN MANAGEMENT
# ==========================================

def get_campaigns(db_path: str) -> List[Dict[str, Any]]:
    """Return all configured outreach campaigns ordered by ID."""
    init_db(db_path)
    with db_session(db_path) as (_, cur, _):
        cur.execute("SELECT id, name, description, created_at FROM campaigns ORDER BY id ASC")
        return [dict(r) for r in cur.fetchall()]


def create_campaign(db_path: str, name: str, description: str = "") -> int:
    """Create a new campaign and return its ID."""
    init_db(db_path)
    now_iso = utc_now_iso()
    clean_name = name.strip() or "New Campaign"
    with db_session(db_path) as (_, cur, pg_mode):
        p = _ph(pg_mode)
        if pg_mode:
            cur.execute(
                "SELECT setval(pg_get_serial_sequence('campaigns', 'id'), COALESCE((SELECT MAX(id) FROM campaigns), 1))"
            )
            cur.execute(
                f"INSERT INTO campaigns (name, description, created_at) VALUES ({p}, {p}, {p}) RETURNING id",
                (clean_name, description.strip(), now_iso),
            )
            new_id = int(cur.fetchone()["id"])
        else:
            cur.execute(
                f"INSERT INTO campaigns (name, description, created_at) VALUES ({p}, {p}, {p})",
                (clean_name, description.strip(), now_iso),
            )
            new_id = int(cur.lastrowid)
        return new_id


def rename_campaign(db_path: str, campaign_id: int, new_name: str, new_description: Optional[str] = None) -> None:
    """Update a campaign's display name (and optionally description)."""
    init_db(db_path)
    clean_name = new_name.strip()
    if not clean_name:
        return
    with db_session(db_path) as (_, cur, pg_mode):
        p = _ph(pg_mode)
        if new_description is not None:
            cur.execute(
                f"UPDATE campaigns SET name = {p}, description = {p} WHERE id = {p}",
                (clean_name, new_description.strip(), int(campaign_id)),
            )
        else:
            cur.execute(
                f"UPDATE campaigns SET name = {p} WHERE id = {p}",
                (clean_name, int(campaign_id)),
            )


def delete_campaign(db_path: str, campaign_id: int) -> None:
    """Delete a campaign and all its associated leads, templates, and logs."""
    init_db(db_path)
    cid = int(campaign_id)
    with db_session(db_path) as (_, cur, pg_mode):
        p = _ph(pg_mode)
        cur.execute(f"DELETE FROM leads WHERE campaign_id = {p}", (cid,))
        cur.execute(f"DELETE FROM sequence_templates WHERE campaign_id = {p}", (cid,))
        cur.execute(f"DELETE FROM send_log WHERE campaign_id = {p}", (cid,))
        cur.execute(f"DELETE FROM campaigns WHERE id = {p}", (cid,))


# ==========================================
# LEAD INGESTION & QUERIES
# ==========================================

def _extract_lead_field(row: Dict[str, Any], candidate_keys: List[str]) -> str:
    """
    Intelligently find field value using case-insensitive and substring matching.
    Filters out placeholder values like 'Not listed', 'Not found', 'Duplicate ...', etc.
    """
    lower_map = {str(k).strip().lower(): str(v).strip() for k, v in row.items() if v is not None}
    invalid_placeholders = {"not listed", "not found", "not found on maps", "none", "null", "n/a", "—", "-", "nan"}

    def _is_invalid(v: str) -> bool:
        vl = v.lower()
        return vl in invalid_placeholders or vl.startswith("duplicate")

    # 1. Exact match pass
    for cand in candidate_keys:
        cand_l = cand.lower()
        if cand_l in lower_map and lower_map[cand_l]:
            val = lower_map[cand_l]
            if not _is_invalid(val):
                return val

    # 2. Substring match pass
    for cand in candidate_keys:
        cand_l = cand.lower()
        for k, val in lower_map.items():
            if cand_l in k and val:
                if not _is_invalid(val):
                    return val

    return ""


def import_leads_from_rows(
    db_path: str, rows: List[Dict[str, Any]], campaign_id: int = 1
) -> Tuple[int, int]:
    """
    Insert leads into the specified campaign using conflict-ignore so existing states are preserved.
    Supports standard CSVs as well as Lead Scrapper hotel/hospital exports.
    Returns: (inserted_count, ignored_count)
    """
    init_db(db_path)
    now_iso = utc_now_iso()
    cid = int(campaign_id)

    email_aliases = ["direct email", "email", "mail", "e-mail", "contact email", "email address"]
    company_aliases = [
        "hospital name", "hotel name", "company", "business name",
        "clinic name", "place name", "organization", "hospital", "hotel", "name",
    ]
    website_aliases = ["official website", "website", "url", "web", "site", "domain"]
    country_aliases = ["country", "city", "street address", "location", "state", "address"]

    unique_rows: Dict[str, Tuple[int, str, str, str, str, str, str]] = {}
    intra_csv_duplicates = 0

    for r in rows:
        email = _extract_lead_field(r, email_aliases).lower()
        if not email or not EMAIL_PATTERN.match(email):
            continue

        if email in unique_rows:
            intra_csv_duplicates += 1
            continue

        company = _extract_lead_field(r, company_aliases) or "there"
        country = _extract_lead_field(r, country_aliases)
        website = _extract_lead_field(r, website_aliases)
        unique_rows[email] = (cid, email, company, country, website, now_iso, now_iso)

    if not unique_rows:
        return 0, intra_csv_duplicates

    tuples = list(unique_rows.values())
    inserted = 0

    with db_session(db_path) as (_, cur, pg_mode):
        if pg_mode:
            values = [(c_id, e, c, co, w, 0, "PENDING", n1, n2) for (c_id, e, c, co, w, n1, n2) in tuples]
            inserted_rows = psycopg2.extras.execute_values(
                cur,
                """
                INSERT INTO leads (
                    campaign_id, email, company, country, website,
                    current_step, status, next_send_at, updated_at
                ) VALUES %s
                ON CONFLICT(campaign_id, email) DO NOTHING
                RETURNING email
                """,
                values,
                fetch=True,
            )
            inserted = len(inserted_rows)
        else:
            for c_id, e, c, co, w, n1, n2 in tuples:
                cur.execute(
                    """
                    INSERT OR IGNORE INTO leads (
                        campaign_id, email, company, country, website,
                        current_step, status, next_send_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, 0, 'PENDING', ?, ?)
                    """,
                    (c_id, e, c, co, w, n1, n2),
                )
                if cur.rowcount > 0:
                    inserted += 1

    ignored = (len(tuples) - inserted) + intra_csv_duplicates
    return inserted, ignored


def import_csv_file(db_path: str, csv_filepath: str, campaign_id: int = 1) -> Tuple[int, int]:
    """Import leads from a CSV file path into a campaign."""
    if not Path(csv_filepath).exists():
        return 0, 0

    rows = []
    with open(csv_filepath, mode="r", encoding="utf-8-sig") as f:
        reader = csv.DictReader(f)
        for row in reader:
            clean_row = {k.strip().lower(): v.strip() for k, v in row.items() if k}
            rows.append(clean_row)

    return import_leads_from_rows(db_path, rows, campaign_id=campaign_id)


def get_lead_stats(db_path: str, campaign_id: int = 1) -> Dict[str, int]:
    """Get count of leads per status for a campaign."""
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
    with db_session(db_path) as (_, cur, pg_mode):
        p = _ph(pg_mode)
        cur.execute(
            f"""
            SELECT status, COUNT(*) as cnt
            FROM leads
            WHERE campaign_id = {p}
            GROUP BY status
            """,
            (int(campaign_id),),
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


def get_daily_sent_count(
    db_path: str, date_utc: Optional[str] = None, campaign_id: Optional[int] = None
) -> int:
    """
    Return count of emails sent for a given UTC date (defaults to today).
    If campaign_id is None, returns global count across ALL campaigns (shared mailbox limit).
    """
    init_db(db_path)
    if not date_utc:
        date_utc = utc_now().strftime("%Y-%m-%d")

    with db_session(db_path) as (_, cur, pg_mode):
        p = _ph(pg_mode)
        if campaign_id is not None:
            cur.execute(
                f"SELECT COUNT(*) AS cnt FROM send_log WHERE sent_date_utc = {p} AND campaign_id = {p}",
                (date_utc, int(campaign_id)),
            )
        else:
            cur.execute(f"SELECT COUNT(*) AS cnt FROM send_log WHERE sent_date_utc = {p}", (date_utc,))
        row = cur.fetchone()
        return int(row["cnt"]) if row else 0


def get_leads(
    db_path: str,
    status: Optional[str] = None,
    search: Optional[str] = None,
    limit: int = 100,
    offset: int = 0,
    campaign_id: int = 1,
) -> List[Dict[str, Any]]:
    """Retrieve filtered leads list for a campaign."""
    init_db(db_path)
    with db_session(db_path) as (_, cur, pg_mode):
        p = _ph(pg_mode)
        like_op = "ILIKE" if pg_mode else "LIKE"
        query = f"SELECT * FROM leads WHERE campaign_id = {p}"
        params: List[Any] = [int(campaign_id)]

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
        return [dict(r) for r in cur.fetchall()]


def get_due_leads(
    db_path: str,
    max_step: int = 3,
    limit: Optional[int] = None,
    ignore_delay: bool = False,
    campaign_id: int = 1,
    step_filter: Optional[int] = None,
) -> List[Dict[str, Any]]:
    """
    Get leads in a campaign that are due to receive their next pitch sequence.
    - step_filter=1: only PENDING leads ready for Step 1.
    - step_filter=2 (or N>=2): only IN_SEQUENCE leads at current_step == step_filter - 1.
    - step_filter=None: all due leads across steps.
    If ignore_delay is True, ignores next_send_at timestamp.
    """
    init_db(db_path)
    now_iso = utc_now_iso()
    cid = int(campaign_id)

    with db_session(db_path) as (_, cur, pg_mode):
        p = _ph(pg_mode)
        params: List[Any] = [cid]

        if step_filter is not None:
            target_step = int(step_filter)
            if target_step <= 1:
                if ignore_delay:
                    cond = "status = 'PENDING'"
                else:
                    cond = f"(status = 'PENDING' AND (next_send_at IS NULL OR next_send_at <= {p}))"
                    params.append(now_iso)
            else:
                prev_step = target_step - 1
                if ignore_delay:
                    cond = f"(status = 'IN_SEQUENCE' AND current_step = {p})"
                    params.append(prev_step)
                else:
                    cond = f"(status = 'IN_SEQUENCE' AND current_step = {p} AND next_send_at <= {p})"
                    params.extend([prev_step, now_iso])
            order_clause = "ORDER BY updated_at ASC"
        else:
            if ignore_delay:
                cond = f"(status = 'PENDING' OR (status = 'IN_SEQUENCE' AND current_step < {p}))"
                params.append(max_step)
                order_clause = "ORDER BY current_step ASC, updated_at ASC"
            else:
                cond = (
                    f"((status = 'PENDING' AND (next_send_at IS NULL OR next_send_at <= {p})) "
                    f"OR (status = 'IN_SEQUENCE' AND next_send_at <= {p} AND current_step < {p}))"
                )
                params.extend([now_iso, now_iso, max_step])
                order_clause = "ORDER BY current_step DESC, next_send_at ASC"

        query = f"SELECT * FROM leads WHERE campaign_id = {p} AND {cond} {order_clause}"
        if limit is not None and limit > 0:
            query += f" LIMIT {p}"
            params.append(limit)

        cur.execute(query, params)
        return [dict(r) for r in cur.fetchall()]


def get_active_in_sequence_leads(
    db_path: str, campaign_id: Optional[int] = None
) -> List[Dict[str, Any]]:
    """Return leads currently in IN_SEQUENCE with a sent message ID for IMAP sync."""
    init_db(db_path)
    with db_session(db_path) as (_, cur, pg_mode):
        p = _ph(pg_mode)
        if campaign_id is not None:
            cur.execute(
                f"""
                SELECT campaign_id, email, company, last_message_id, root_message_id
                FROM leads
                WHERE campaign_id = {p} AND status = 'IN_SEQUENCE' AND last_message_id IS NOT NULL
                """,
                (int(campaign_id),),
            )
        else:
            cur.execute(
                """
                SELECT campaign_id, email, company, last_message_id, root_message_id
                FROM leads
                WHERE status = 'IN_SEQUENCE' AND last_message_id IS NOT NULL
                """
            )
        return [dict(r) for r in cur.fetchall()]


def update_lead_status(
    db_path: str, email: str, new_status: str, campaign_id: Optional[int] = None
) -> None:
    """Update a lead's status (scoped to campaign_id if provided, otherwise matching email)."""
    init_db(db_path)
    now_iso = utc_now_iso()
    with db_session(db_path) as (_, cur, pg_mode):
        p = _ph(pg_mode)
        if campaign_id is not None:
            cur.execute(
                f"UPDATE leads SET status = {p}, updated_at = {p} WHERE campaign_id = {p} AND email = {p}",
                (new_status, now_iso, int(campaign_id), email),
            )
        else:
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
    campaign_id: int = 1,
) -> None:
    """Atomically record a dispatched email in send_log and advance the lead's sequence state."""
    init_db(db_path)
    cid = int(campaign_id)
    with db_session(db_path) as (_, cur, pg_mode):
        p = _ph(pg_mode)
        cur.execute(
            f"""
            INSERT INTO send_log (campaign_id, email, step_number, message_id, sent_date_utc, sent_at_utc)
            VALUES ({p}, {p}, {p}, {p}, {p}, {p})
            """,
            (cid, email, step_number, message_id, sent_date_utc, sent_at_utc),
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
            WHERE campaign_id = {p} AND email = {p}
            """,
            (step_number, new_status, root_message_id, message_id, next_send_at, sent_at_utc, cid, email),
        )


def get_recent_send_logs(
    db_path: str, limit: int = 50, campaign_id: Optional[int] = None
) -> List[Dict[str, Any]]:
    """Retrieve recent entries from send_log, optionally filtered by campaign_id."""
    init_db(db_path)
    with db_session(db_path) as (_, cur, pg_mode):
        p = _ph(pg_mode)
        if campaign_id is not None:
            cur.execute(
                f"""
                SELECT l.id, l.campaign_id, COALESCE(c.name, 'Campaign ' || l.campaign_id) AS campaign_name,
                       l.email, l.step_number, l.message_id, l.sent_date_utc, l.sent_at_utc
                FROM send_log l
                LEFT JOIN campaigns c ON c.id = l.campaign_id
                WHERE l.campaign_id = {p}
                ORDER BY l.id DESC
                LIMIT {p}
                """,
                (int(campaign_id), limit),
            )
        else:
            cur.execute(
                f"""
                SELECT l.id, l.campaign_id, COALESCE(c.name, 'Campaign ' || l.campaign_id) AS campaign_name,
                       l.email, l.step_number, l.message_id, l.sent_date_utc, l.sent_at_utc
                FROM send_log l
                LEFT JOIN campaigns c ON c.id = l.campaign_id
                ORDER BY l.id DESC
                LIMIT {p}
                """,
                (limit,),
            )
        return [dict(r) for r in cur.fetchall()]


def clear_database(
    db_path: str, clear_logs: bool = True, campaign_id: Optional[int] = None
) -> None:
    """Clear leads (and optionally send_log) for a specific campaign or all campaigns."""
    init_db(db_path)
    with db_session(db_path) as (_, cur, pg_mode):
        p = _ph(pg_mode)
        if campaign_id is not None:
            cid = int(campaign_id)
            cur.execute(f"DELETE FROM leads WHERE campaign_id = {p}", (cid,))
            if clear_logs:
                cur.execute(f"DELETE FROM send_log WHERE campaign_id = {p}", (cid,))
        else:
            cur.execute("DELETE FROM leads")
            if clear_logs:
                cur.execute("DELETE FROM send_log")


# ==========================================
# SEQUENCE TEMPLATES & SETTINGS
# ==========================================

def get_db_sequences(db_path: str, campaign_id: int = 1) -> Dict[str, Any]:
    """Retrieve saved sequence templates for a campaign from database."""
    init_db(db_path)
    with db_session(db_path) as (_, cur, pg_mode):
        p = _ph(pg_mode)
        cur.execute(
            f"""
            SELECT step, delay_days, subject, body
            FROM sequence_templates
            WHERE campaign_id = {p}
            ORDER BY step ASC
            """,
            (int(campaign_id),),
        )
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


def save_db_sequences(
    db_path: str, sequences: Dict[str, Any], campaign_id: int = 1
) -> None:
    """Persist sequence templates for a campaign into database."""
    init_db(db_path)
    now_iso = utc_now_iso()
    cid = int(campaign_id)
    with db_session(db_path) as (_, cur, pg_mode):
        p = _ph(pg_mode)
        for s_key, s_data in sequences.items():
            step_num = int(s_data.get("step", s_key))
            delay = int(s_data.get("delay_days", 0))
            subject = str(s_data.get("subject", ""))
            body = str(s_data.get("body", ""))
            cur.execute(
                f"""
                INSERT INTO sequence_templates (campaign_id, step, delay_days, subject, body, updated_at)
                VALUES ({p}, {p}, {p}, {p}, {p}, {p})
                ON CONFLICT(campaign_id, step) DO UPDATE SET
                    delay_days = excluded.delay_days,
                    subject = excluded.subject,
                    body = excluded.body,
                    updated_at = excluded.updated_at
                """,
                (cid, step_num, delay, subject, body, now_iso),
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
