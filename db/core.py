# -*- coding: utf-8 -*-
"""
Unified storage for collected ads.

Uses PostgreSQL when DATABASE_URL is set (production), otherwise falls back to
a local SQLite file. Both share the same query surface so callers don't care.
"""
from __future__ import annotations

import json
import logging
import os
import sqlite3
import threading
import time
from datetime import date, datetime, timedelta, timezone
from typing import Any, Optional

import niches as niche_defs
import scoring
from store_filter import BIG_MARKETPLACES, JUNK_LIKE_PATTERNS, is_big_marketplace, is_non_arabic, junk_reason

logger = logging.getLogger("meta_ads_db")

DATABASE_URL = os.environ.get("DATABASE_URL", "").strip()

# A storefront probe that failed (LightFunnels cooldown, CDN block) is retried
# after this many minutes instead of the store's full interval.
LF_RETRY_MINUTES = float(os.environ.get("SALES_PROBE_RETRY_MINUTES", "30") or 30)
# Stores that ask for an SMS code at checkout (smart OTP) pass some attempts and
# fail others, so they are retried on a long delay instead of being blocked.
LF_OTP_RETRY_HOURS = float(os.environ.get("SALES_PROBE_OTP_RETRY_HOURS", "4") or 4)

# Path override keeps tests (and side-by-side runs) off the production file.
_SQLITE_PATH = (os.environ.get("META_ADS_SQLITE")
                or os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), "meta_ads.sqlite"))


SLOW_QUERY_MS = float(os.environ.get("SLOW_QUERY_MS", "300"))

# Job sources of a single scan the user started by hand (scrape bar, Telegram,
# a competitor's "scan now", the foreign market): they run first and pause a
# running whole-market scan. Bulk runs ("scan all", the schedule) do not.
PRIORITY_SOURCES = frozenset({"manual", "manual_target", "new_competitor",
                              "manual_global", "manual_global_all"})
# Queue priority (higher runs first; a running job of a lower level is paused
# for a higher one when it can resume — see background.PREEMPTIBLE_MODES):
#   3 a single scan the user asked for     2 scheduled competitor scans, checks
#   1 the whole-market scan                0 page expansion
PRIORITY_MANUAL, PRIORITY_SCHEDULED, PRIORITY_MARKET, PRIORITY_EXPAND = 3, 2, 1, 0
_MODE_PRIORITY = {"month_days": PRIORITY_MARKET, "page_expand": PRIORITY_EXPAND}


def job_priority(source: str, mode: str) -> int:
    if not mode:
        return PRIORITY_MANUAL if source in PRIORITY_SOURCES else PRIORITY_SCHEDULED
    return _MODE_PRIORITY.get(mode, PRIORITY_SCHEDULED)


def _mode_filter(only_modes=None, skip_modes=None) -> tuple[str, list]:
    """SQL fragment (with ? / %s placeholders filled by the caller) limiting
    jobs to some modes or leaving some out. '' = a plain scan."""
    sql, params = "", []
    if only_modes:
        sql += " AND COALESCE(mode, '') IN ({})".format(", ".join(["{p}"] * len(only_modes)))
        params += list(only_modes)
    if skip_modes:
        sql += " AND COALESCE(mode, '') NOT IN ({})".format(", ".join(["{p}"] * len(skip_modes)))
        params += list(skip_modes)
    return sql, params
_CACHE_LOCK = threading.Lock()


def _log_if_slow(sql: str, t0: float) -> None:
    """Log queries slower than SLOW_QUERY_MS (0 = off), to find what is heavy."""
    ms = (time.perf_counter() - t0) * 1000
    if SLOW_QUERY_MS and ms >= SLOW_QUERY_MS:
        logger.warning("slow query %.0f ms: %s", ms, " ".join(sql.split())[:400])


def _invalidates_cache(fn):
    """Database method that changes what the cached counters count: drop the
    cache before (so nothing stale is served) and after (so a read that raced
    with the write is not kept)."""
    import functools

    @functools.wraps(fn)
    def wrapper(self, *args, **kwargs):
        self.invalidate_cache()
        try:
            return fn(self, *args, **kwargs)
        finally:
            self.invalidate_cache()
    return wrapper


def _changes_ads(fn):
    """Database method that rewrites many ads at once (status check, purge,
    backfill…): drops the counter cache and marks the whole product summary
    for a rebuild."""
    import functools

    inner = _invalidates_cache(fn)

    @functools.wraps(fn)
    def wrapper(self, *args, **kwargs):
        try:
            return inner(self, *args, **kwargs)
        finally:
            self.mark_groups_stale()
    return wrapper


class _PgPool:
    """Reuses PostgreSQL connections across queries and threads.

    Never blocks and never refuses: when every pooled connection is busy a new
    one is opened (as before), and at most ``max_idle`` are kept for reuse.
    A connection idle for a while is pinged first, so one the server dropped
    is replaced instead of failing the next query."""

    PING_AFTER_S = 30.0

    def __init__(self, url: str, max_idle: int = int(os.environ.get("DB_POOL_SIZE", "10"))):
        self.url = url
        self.max_idle = max(0, max_idle)
        self._idle: list = []          # [(raw_conn, last_used_monotonic)]
        self._lock = threading.Lock()

    def _new(self):
        import psycopg2
        conn = psycopg2.connect(self.url)
        conn.autocommit = True
        return conn

    def get(self) -> "_PooledConn":
        while True:
            with self._lock:
                item = self._idle.pop() if self._idle else None
            if item is None:
                return _PooledConn(self, self._new())
            raw, last = item
            if raw.closed:
                continue
            if time.monotonic() - last > self.PING_AFTER_S:
                try:
                    with raw.cursor() as c:
                        c.execute("SELECT 1")
                except Exception:  # noqa: BLE001 — dropped by the server
                    try:
                        raw.close()
                    except Exception:
                        pass
                    continue
            return _PooledConn(self, raw)

    def put(self, raw) -> None:
        import psycopg2.extensions as ext
        reusable = (not raw.closed and raw.autocommit
                    and raw.info.transaction_status == ext.TRANSACTION_STATUS_IDLE)
        if reusable:
            with self._lock:
                if len(self._idle) < self.max_idle:
                    self._idle.append((raw, time.monotonic()))
                    return
        try:
            raw.close()
        except Exception:
            pass


class _PooledConn:
    """Wraps a pooled psycopg2 connection: ``close()`` returns it to the pool."""

    __slots__ = ("_pool", "_raw")

    def __init__(self, pool: _PgPool, raw):
        self._pool = pool
        self._raw = raw

    def close(self) -> None:
        raw, self._raw = self._raw, None
        if raw is not None:
            self._pool.put(raw)

    def __getattr__(self, name):
        if self._raw is None:
            raise AttributeError(f"connection already returned to the pool ({name})")
        return getattr(self._raw, name)

    def __setattr__(self, name, value):
        if name in _PooledConn.__slots__:
            object.__setattr__(self, name, value)
        else:
            setattr(self._raw, name, value)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _json_list(raw) -> list:
    try:
        v = json.loads(raw or "[]")
    except (TypeError, ValueError):
        return []
    return v if isinstance(v, list) else []


def _json_or_empty(raw) -> dict:
    """ad_events.detail as a dict ({} when empty or not JSON)."""
    if isinstance(raw, dict):
        return raw
    try:
        val = json.loads(raw or "{}")
        return val if isinstance(val, dict) else {}
    except (TypeError, ValueError):
        return {}


# Algeria is UTC+1 all year (no daylight saving), so a fixed offset is exact
# and needs no tz database in the container.
ALGERIA_TZ = timezone(timedelta(hours=1))


def algeria_today() -> date:
    return datetime.now(ALGERIA_TZ).date()


def _to_algeria_date(value: str) -> Optional[date]:
    """Parse 'YYYY-MM-DD', an ISO timestamp or an epoch (s/ms) into a date."""
    v = str(value or "").strip()
    if not v:
        return None
    try:
        if v.replace(".", "", 1).isdigit():
            sec = float(v)
            if sec > 1e11:  # milliseconds
                sec /= 1000.0
            return datetime.fromtimestamp(sec, tz=timezone.utc).date()
        if len(v) == 10:
            return datetime.strptime(v, "%Y-%m-%d").date()
        dt = datetime.fromisoformat(v)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(ALGERIA_TZ).date()
    except Exception:
        return None



def _apply_comeback(row: dict, event: dict) -> None:
    """Keep the latest real comeback on ``row`` (comeback_at / comeback_days).

    A real comeback is a relaunch (new ad after all were stopped) or a resumed
    ad, after a pause long enough to be a restock; backfilled history and plain
    launches are ignored."""
    import lifecycle
    d = _json_or_empty(event.get("detail"))
    if d.get("backfilled") or (event.get("event") == "launched" and not d.get("relaunch_of")):
        return
    try:
        downtime = int(d.get("downtime_days") or 0)
    except (TypeError, ValueError):
        return
    if downtime < lifecycle.COMEBACK_MIN_DOWNTIME:
        return
    at = str(event.get("event_at") or "")
    if at > str(row.get("comeback_at") or ""):
        row["comeback_at"], row["comeback_days"] = at, downtime

class Database:
    def __init__(self, db_url: Optional[str] = None):
        self.db_url = (db_url or DATABASE_URL).strip()
        self.is_postgres = self.db_url.startswith(("postgres://", "postgresql://"))
        if self.db_url.startswith("postgres://"):
            self.db_url = self.db_url.replace("postgres://", "postgresql://", 1)
        self._niches_cache: list[dict] = []
        self._blocked_domains: list[str] = []
        self._result_cache: dict = {}
        self._init_schema()

    # ── connection helpers ────────────────────────────────────────────────
    def _ph(self) -> str:
        return "%s" if self.is_postgres else "?"

    def _table_exists(self, name: str) -> bool:
        if self.is_postgres:
            row = self._query_one("SELECT to_regclass(%s) AS t", (f"public.{name}",))
        else:
            row = self._query_one("SELECT name FROM sqlite_master WHERE type='table' AND name=?", (name,))
        return bool(row)

    def _connect(self):
        """A database connection; callers always ``close()`` it when done.

        PostgreSQL connections come from a small pool: ``close()`` hands them
        back instead of tearing them down, so a page load no longer pays a new
        TCP + auth handshake for each of its queries."""
        if self.is_postgres:
            return self._pg_pool().get()
        conn = sqlite3.connect(_SQLITE_PATH)
        conn.row_factory = sqlite3.Row
        return conn

    def _pg_pool(self) -> "_PgPool":
        pool = getattr(self, "_pool", None)
        if pool is None or pool.url != self.db_url:
            pool = self._pool = _PgPool(self.db_url)
        return pool

    def _init_schema(self) -> None:
        try:
            if self.is_postgres:
                self._query_one("SELECT 1")
        except Exception as exc:  # pragma: no cover
            logger.error("PostgreSQL connection failed (%s); falling back to SQLite.", exc)
            self.is_postgres = False

        conn = self._connect()
        cur = conn.cursor()
        sql = """
        CREATE TABLE IF NOT EXISTS meta_ads (
            ad_id TEXT PRIMARY KEY,
            page_name TEXT,
            page_id TEXT,
            start_date TEXT,
            is_active INTEGER,
            link_url TEXT,
            store_domain TEXT,
            platform TEXT,
            body TEXT,
            cta_text TEXT,
            collation_count INTEGER,
            publisher_platforms TEXT,
            query TEXT,
            country TEXT,
            collected_at TEXT,
            first_seen TEXT
        )
        """
        cur.execute(sql)
        cur.execute("CREATE INDEX IF NOT EXISTS idx_meta_ads_store ON meta_ads (store_domain)")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_meta_ads_query ON meta_ads (query)")

        idcol = "SERIAL PRIMARY KEY" if self.is_postgres else "INTEGER PRIMARY KEY AUTOINCREMENT"
        cur.execute(f"""
        CREATE TABLE IF NOT EXISTS jobs (
            id {idcol},
            query TEXT,
            url TEXT,
            country TEXT,
            exact_phrase INTEGER DEFAULT 0,
            stores_only INTEGER DEFAULT 0,
            sweep INTEGER DEFAULT 0,
            sort_mode TEXT DEFAULT 'total_impressions',
            status TEXT DEFAULT 'pending',
            source TEXT DEFAULT 'manual',
            worker_id TEXT,
            created_at TEXT,
            started_at TEXT,
            finished_at TEXT,
            result_count INTEGER DEFAULT 0,
            error TEXT,
            date_scope TEXT DEFAULT 'impressions'
        )
        """)
        cur.execute(f"""
        CREATE TABLE IF NOT EXISTS targets (
            id {idcol},
            type TEXT DEFAULT 'keyword',
            target_value TEXT,
            label TEXT,
            country TEXT DEFAULT 'DZ',
            enabled INTEGER DEFAULT 1,
            interval_hours REAL DEFAULT 12.0,
            last_scraped_at TEXT,
            created_at TEXT
        )
        """)
        cur.execute(f"""
        CREATE TABLE IF NOT EXISTS keywords (
            id {idcol},
            query TEXT,
            enabled INTEGER DEFAULT 1,
            created_at TEXT
        )
        """)
        cur.execute(f"""
        CREATE TABLE IF NOT EXISTS users (
            id {idcol},
            email TEXT UNIQUE NOT NULL,
            password_hash TEXT NOT NULL,
            role TEXT DEFAULT 'user',
            is_active INTEGER DEFAULT 1,
            created_at TEXT,
            last_login_at TEXT
        )
        """)
        cur.execute("""
        CREATE TABLE IF NOT EXISTS settings (
            key TEXT PRIMARY KEY,
            value TEXT
        )
        """)

        # ── Page tracking (browser-extension integration) ──────────────────
        cur.execute("""
        CREATE TABLE IF NOT EXISTS tracked_pages (
            page_id TEXT PRIMARY KEY,
            page_name TEXT,
            page_url TEXT,
            page_likes INTEGER DEFAULT 0,
            platform TEXT DEFAULT '',
            country TEXT DEFAULT 'DZ',
            source TEXT DEFAULT 'extension',
            enabled INTEGER DEFAULT 1,
            first_tracked_at TEXT,
            last_snapshot_at TEXT,
            active_ads_count INTEGER DEFAULT 0,
            total_ads_count INTEGER DEFAULT 0,
            snapshots_count INTEGER DEFAULT 0
        )
        """)
        cur.execute(f"""
        CREATE TABLE IF NOT EXISTS page_snapshots (
            id {idcol},
            page_id TEXT,
            captured_at TEXT,
            active_ads_count INTEGER DEFAULT 0,
            total_ads_count INTEGER DEFAULT 0,
            ad_ids TEXT,
            source TEXT DEFAULT 'extension'
        )
        """)
        cur.execute("CREATE INDEX IF NOT EXISTS idx_snapshots_page ON page_snapshots (page_id)")

        # ── Per-user ownership: who saved which ad / tracks which page ─────
        # Ads and pages stay global (one scrape serves everyone); these link
        # tables decide what each user sees.
        cur.execute("""
        CREATE TABLE IF NOT EXISTS user_ads (
            user_id INTEGER NOT NULL,
            ad_id TEXT NOT NULL,
            saved_at TEXT,
            PRIMARY KEY (user_id, ad_id)
        )
        """)
        cur.execute("""
        CREATE TABLE IF NOT EXISTS user_pages (
            user_id INTEGER NOT NULL,
            page_id TEXT NOT NULL,
            tracked_at TEXT,
            PRIMARY KEY (user_id, page_id)
        )
        """)
        cur.execute("CREATE INDEX IF NOT EXISTS idx_user_pages_page ON user_pages (page_id)")
        # Competitors each user tracks (any target type). The target row is
        # shared so a competitor followed by several users is scraped once;
        # label / enabled / interval are the user's own settings.
        cur.execute("""
        CREATE TABLE IF NOT EXISTS user_targets (
            user_id INTEGER NOT NULL,
            target_id INTEGER NOT NULL,
            label TEXT DEFAULT '',
            enabled INTEGER DEFAULT 1,
            interval_hours REAL DEFAULT 12.0,
            source TEXT DEFAULT 'dashboard',
            created_at TEXT,
            PRIMARY KEY (user_id, target_id)
        )
        """)
        cur.execute("CREATE INDEX IF NOT EXISTS idx_user_targets_target ON user_targets (target_id)")
        # Server-side login sessions: the cookie only carries a random id whose
        # SHA-256 is stored here, so a session can be revoked (logout, logout
        # everywhere, user disabled) and stops working everywhere at once.
        cur.execute("""
        CREATE TABLE IF NOT EXISTS user_sessions (
            sid_hash TEXT PRIMARY KEY,
            user_id INTEGER NOT NULL,
            created_at TEXT,
            last_seen_at TEXT,
            expires_at TEXT,
            revoked_at TEXT,
            ip TEXT,
            user_agent TEXT
        )
        """)
        cur.execute("CREATE INDEX IF NOT EXISTS idx_user_sessions_user ON user_sessions (user_id)")
        # Login / registration attempts, for brute-force throttling.
        cur.execute(f"""
        CREATE TABLE IF NOT EXISTS auth_attempts (
            id {idcol},
            kind TEXT,
            email TEXT,
            ip TEXT,
            success INTEGER DEFAULT 0,
            created_at TEXT
        )
        """)
        cur.execute("CREATE INDEX IF NOT EXISTS idx_auth_attempts_time ON auth_attempts (created_at)")
        # Audit log of security-relevant events (who did what, from where).
        cur.execute(f"""
        CREATE TABLE IF NOT EXISTS security_events (
            id {idcol},
            created_at TEXT,
            event TEXT,
            user_id INTEGER,
            email TEXT,
            ip TEXT,
            detail TEXT
        )
        """)
        # Browser-extension tokens: only a SHA-256 is stored, one row per
        # extension login, individually revocable.
        cur.execute(f"""
        CREATE TABLE IF NOT EXISTS api_tokens (
            id {idcol},
            user_id INTEGER NOT NULL,
            token_hash TEXT UNIQUE NOT NULL,
            created_at TEXT,
            last_used_at TEXT,
            revoked_at TEXT
        )
        """)
        # How many ads a page / a store domain runs in total on Meta (not only
        # the ones our searches happened to collect). Column names are
        # prefixed so this table can be joined to meta_ads unambiguously.
        cur.execute("""
        CREATE TABLE IF NOT EXISTS entity_stats (
            ent_kind TEXT NOT NULL,
            ent_key TEXT NOT NULL,
            ent_ads INTEGER,
            ent_checked_at TEXT,
            ent_status TEXT DEFAULT 'ok',
            PRIMARY KEY (ent_kind, ent_key)
        )
        """)
        # Page expansion: pages whose every active ad was fetched once, with
        # the Meta total at that time (re-fetched only when it grows).
        cur.execute("""
        CREATE TABLE IF NOT EXISTS page_expand (
            page_id TEXT PRIMARY KEY,
            expanded_at TEXT,
            meta_ads INTEGER,
            found INTEGER,
            status TEXT DEFAULT 'ok'
        )
        """)
        # Ad lifecycle timeline: launched / stopped / resumed events. Kept apart
        # from meta_ads so history survives repeated status flips.
        cur.execute(f"""
        CREATE TABLE IF NOT EXISTS ad_events (
            id {idcol},
            ad_id TEXT,
            market TEXT DEFAULT 'dz',
            page_id TEXT,
            store_domain TEXT,
            product_key TEXT,
            query TEXT,
            page_name TEXT,
            body TEXT,
            link_url TEXT,
            event TEXT,
            event_at TEXT,
            detail TEXT,
            created_at TEXT
        )
        """)
        cur.execute("CREATE INDEX IF NOT EXISTS idx_ad_events_ad ON ad_events (ad_id)")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_ad_events_time ON ad_events (event_at)")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_ad_events_market ON ad_events (market, event_at)")
        conn.commit()

        # Idempotent migrations for the jobs table (progress + stop control + incremental + date filters).
        for col, ddl in [
            ("progress", "INTEGER DEFAULT 0"),
            ("progress_note", "TEXT DEFAULT ''"),
            ("stop_requested", "INTEGER DEFAULT 0"),
            ("url", "TEXT DEFAULT ''"),
            ("sweep", "INTEGER DEFAULT 0"),
            ("target_id", "INTEGER"),
            ("incremental", "INTEGER DEFAULT 0"),
            ("start_date_min", "TEXT"),
            ("start_date_max", "TEXT"),
            ("date_scope", "TEXT DEFAULT 'impressions'"),
            # 'month_days' = whole-market scrape split by launch day x language
            ("mode", "TEXT DEFAULT ''"),
            ("languages", "TEXT DEFAULT ''"),
            # Resume support: JSON {"pass": n, "cursor": "..."} of the next
            # unfetched page, retry bookkeeping and a liveness heartbeat.
            ("checkpoint", "TEXT"),
            ("attempts", "INTEGER DEFAULT 0"),
            ("retry_at", "TEXT"),
            ("heartbeat_at", "TEXT"),
            # 'dz' or 'global' (foreign market, manual scans only).
            ("market", "TEXT DEFAULT 'dz'"),
            # Completeness check: Meta's own estimate at the start of the scan,
            # ads Meta actually returned (before our filters, cumulative over
            # resumed runs) and whether Meta said "no more pages" (NULL = n/a).
            ("reported_count", "INTEGER"),
            ("scanned_count", "INTEGER DEFAULT 0"),
            ("completed", "INTEGER"),
            # Whole-market scans: slices planned and slices that reached
            # Meta's end (NULL for single searches).
            ("slices_total", "INTEGER"),
            ("slices_ok", "INTEGER"),
            # Pause / priority: a scan the user starts by hand (keyword, page,
            # store, foreign market) has priority 1 and pauses a running
            # whole-market scan, which resumes from its checkpoint afterwards.
            # pause_requested: '' | 'manual' | 'auto' (set while running);
            # paused_reason: why the job is waiting ('manual' = status
            # 'paused' until resumed, 'auto' = pending behind priority jobs).
            ("priority", "INTEGER DEFAULT 0"),
            ("pause_requested", "TEXT DEFAULT ''"),
            ("paused_reason", "TEXT DEFAULT ''"),
            # started_at restarts on every resume; this one is the first start.
            ("first_started_at", "TEXT"),
            # Final numbers of a check (JSON), shown in the jobs section.
            ("summary", "TEXT"),
        ]:
            try:
                if self.is_postgres:
                    cur.execute(f"ALTER TABLE jobs ADD COLUMN IF NOT EXISTS {col} {ddl}")
                else:
                    cols = [r[1] for r in cur.execute("PRAGMA table_info(jobs)").fetchall()]
                    if col not in cols:
                        cur.execute(f"ALTER TABLE jobs ADD COLUMN {col} {ddl}")
            except Exception:
                pass
        # Migrations for meta_ads (lifecycle & preview fields) and keywords (type).
        for table, col, ddl in [
            ("meta_ads", "first_seen", "TEXT"),
            ("meta_ads", "last_seen_active", "TEXT"),
            ("meta_ads", "days_active", "INTEGER DEFAULT 1"),
            ("meta_ads", "target_id", "INTEGER"),
            ("meta_ads", "preview_image_url", "TEXT"),
            ("meta_ads", "video_url", "TEXT"),
            ("meta_ads", "video_sd_url", "TEXT"),
            ("meta_ads", "collation_id", "TEXT"),
            ("meta_ads", "stopped_at", "TEXT"),
            ("meta_ads", "status_checked_at", "TEXT"),
            ("meta_ads", "product_key", "TEXT"),
            ("meta_ads", "primary_niche", "TEXT"),
            ("meta_ads", "niche_checked_at", "TEXT"),
            # When the AI niche classifier handled this ad (NULL = not yet).
            ("meta_ads", "niche_ai_at", "TEXT"),
            # Persisted product strength (see scoring.py). NULL until computed.
            ("meta_ads", "hunter_score", "INTEGER"),
            # 'dz' (default Arabic bank) or 'global' (foreign market side tab).
            ("meta_ads", "market", "TEXT DEFAULT 'dz'"),
            # Where the ad was first found (ad_source.py) and by which job.
            ("meta_ads", "found_via", "TEXT"),
            ("meta_ads", "found_job_id", "INTEGER"),
            # Same video/image file = same creative (lifecycle.creative_key).
            ("meta_ads", "creative_key", "TEXT"),
            ("keywords", "type", "TEXT DEFAULT 'keyword'"),
            ("keywords", "label", "TEXT DEFAULT ''"),
            ("targets", "country", "TEXT DEFAULT 'DZ'"),
            ("targets", "interval_hours", "REAL DEFAULT 12.0"),
            ("targets", "last_scraped_at", "TEXT"),
            ("targets", "market", "TEXT DEFAULT 'dz'"),
            # Foreign keyword targets: 1 = exact phrase, 0 = broad (all words, any order).
            ("targets", "exact_phrase", "INTEGER DEFAULT 1"),
            ("users", "api_token", "TEXT"),
        ]:
            try:
                if self.is_postgres:
                    cur.execute(f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS {col} {ddl}")
                else:
                    cols = [r[1] for r in cur.execute(f"PRAGMA table_info({table})").fetchall()]
                    if col not in cols:
                        cur.execute(f"ALTER TABLE {table} ADD COLUMN {col} {ddl}")
            except Exception:
                pass
        # Product grouping: one key per "same advertiser + same product".
        try:
            cur.execute("CREATE INDEX IF NOT EXISTS idx_meta_ads_product ON meta_ads (product_key)")
            cur.execute("CREATE INDEX IF NOT EXISTS idx_meta_ads_market ON meta_ads (market, store_domain)")
            conn.commit()
            self._backfill_product_keys(cur, conn)
        except Exception as exc:
            logger.warning("product_key backfill notice: %s", exc)
            if self.is_postgres:
                conn.rollback()

        # Precomputed product summary for the default grouped view (see
        # get_ad_groups). Derived data only: it can be dropped at any time.
        cur.execute("""
        CREATE TABLE IF NOT EXISTS product_groups (
            product_key TEXT PRIMARY KEY,
            ads_count INTEGER,
            active INTEGER,
            first_launch TEXT,
            last_launch TEXT,
            texts INTEGER,
            max_days INTEGER,
            last_collected TEXT,
            page_id TEXT,
            hunter INTEGER
        )
        """)
        # Lifecycle state of foreign-market products (the summary above is the
        # Algerian bank only). Derived data, refreshed when the tab is read.
        cur.execute("""
        CREATE TABLE IF NOT EXISTS global_product_states (
            product_key TEXT PRIMARY KEY,
            state TEXT,
            state_since TEXT,
            state_reason TEXT
        )
        """)
        # Is a foreign product already sold in Algeria? (dz_match.py) The AI
        # names it and gives search phrases once; the Algerian bank is then
        # searched with them and the counts refreshed every day.
        cur.execute("""
        CREATE TABLE IF NOT EXISTS global_dz_match (
            product_key TEXT PRIMARY KEY,
            name TEXT,
            terms TEXT,
            dz_stores INTEGER,
            dz_ads INTEGER,
            dz_active INTEGER,
            dz_examples TEXT,
            tries INTEGER DEFAULT 0,
            named_at TEXT,
            counted_at TEXT
        )
        """)
        # Telegram alerts already sent for a foreign product reaching a state.
        cur.execute("""
        CREATE TABLE IF NOT EXISTS global_alerts (
            product_key TEXT,
            state TEXT,
            sent_at TEXT,
            PRIMARY KEY (product_key, state)
        )
        """)
        # Lifecycle state per product (lifecycle.py), filled after each summary write.
        for col, ddl in self._STATE_DDL:
            try:
                if self.is_postgres:
                    cur.execute(f"ALTER TABLE product_groups ADD COLUMN IF NOT EXISTS {col} {ddl}")
                else:
                    cols = [r[1] for r in cur.execute("PRAGMA table_info(product_groups)").fetchall()]
                    if col not in cols:
                        cur.execute(f"ALTER TABLE product_groups ADD COLUMN {col} {ddl}")
            except Exception:
                if self.is_postgres:
                    conn.rollback()
        for col in ("last_collected", "last_launch", "max_days", "ads_count", "hunter", "state"):
            cur.execute(f"CREATE INDEX IF NOT EXISTS idx_product_groups_{col} ON product_groups ({col})")
        conn.commit()

        # Ad <-> keyword tags: one ad can be discovered by many keywords. This
        # keeps every keyword that matched an ad, so re-scraping the same ad
        # with another keyword never overwrites the earlier tag.
        cur.execute("""
        CREATE TABLE IF NOT EXISTS ad_keywords (
            ad_id TEXT NOT NULL,
            keyword TEXT NOT NULL,
            target_id INTEGER,
            first_seen TEXT,
            last_seen TEXT,
            PRIMARY KEY (ad_id, keyword)
        )
        """)
        cur.execute("CREATE INDEX IF NOT EXISTS idx_ad_keywords_keyword ON ad_keywords (keyword)")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_ad_keywords_ad ON ad_keywords (ad_id)")
        try:
            if self.is_postgres:
                cur.execute("INSERT INTO ad_keywords (ad_id, keyword, first_seen, last_seen) "
                            "SELECT ad_id, query, first_seen, collected_at FROM meta_ads "
                            "WHERE query IS NOT NULL AND query <> '' "
                            "ON CONFLICT (ad_id, keyword) DO NOTHING")
            else:
                cur.execute("INSERT OR IGNORE INTO ad_keywords (ad_id, keyword, first_seen, last_seen) "
                            "SELECT ad_id, query, first_seen, collected_at FROM meta_ads "
                            "WHERE query IS NOT NULL AND query <> ''")
        except Exception as exc:  # noqa: BLE001
            logger.warning("ad_keywords backfill notice: %s", exc)

        # ── Niche taxonomy + per-ad classification (multi-label) ──────────
        cur.execute(f"""
        CREATE TABLE IF NOT EXISTS niches (
            id {idcol},
            slug TEXT UNIQUE,
            name_ar TEXT,
            name_fr TEXT,
            description TEXT,
            keywords TEXT,
            negatives TEXT,
            enabled INTEGER DEFAULT 1,
            taxonomy_version INTEGER DEFAULT 1,
            created_at TEXT,
            updated_at TEXT
        )
        """)
        cur.execute("""
        CREATE TABLE IF NOT EXISTS ad_niches (
            ad_id TEXT NOT NULL,
            niche_id INTEGER NOT NULL,
            score REAL DEFAULT 0,
            confidence INTEGER DEFAULT 0,
            method TEXT DEFAULT 'rules',
            updated_at TEXT,
            PRIMARY KEY (ad_id, niche_id, method)
        )
        """)
        cur.execute("CREATE INDEX IF NOT EXISTS idx_ad_niches_niche ON ad_niches (niche_id)")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_ad_niches_ad ON ad_niches (ad_id)")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_meta_ads_niche ON meta_ads (primary_niche)")
        # Winning products: a product (same advertiser + same product page =
        # product_key) a user saved to follow, with personal notes. Its ads,
        # status and launch/stop history come from meta_ads / ad_events.
        cur.execute(f"""
        CREATE TABLE IF NOT EXISTS winning_products (
            id {idcol},
            user_id INTEGER NOT NULL,
            product_key TEXT NOT NULL,
            ad_id TEXT,
            page_id TEXT,
            page_name TEXT,
            store_domain TEXT,
            link_url TEXT,
            body TEXT,
            notes TEXT DEFAULT '',
            stage TEXT DEFAULT 'watching',
            created_at TEXT,
            updated_at TEXT,
            UNIQUE (user_id, product_key)
        )
        """)
        cur.execute("CREATE INDEX IF NOT EXISTS idx_winning_pkey ON winning_products (product_key)")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_ad_events_pkey ON ad_events (product_key)")
        # AI competitor reports: one store's ads summarised into a dossier and
        # analysed by the configured LLM. Kept with their date for later reading.
        cur.execute(f"""
        CREATE TABLE IF NOT EXISTS ai_reports (
            id {idcol},
            user_id INTEGER,
            store_domain TEXT,
            platform TEXT,
            status TEXT DEFAULT 'running',
            provider TEXT,
            model TEXT,
            lang TEXT,
            note TEXT DEFAULT '',
            ads_count INTEGER DEFAULT 0,
            unique_texts INTEGER DEFAULT 0,
            tokens_est INTEGER DEFAULT 0,
            prompt_tokens INTEGER,
            completion_tokens INTEGER,
            cost REAL,
            dossier TEXT,
            report TEXT,
            error TEXT,
            created_at TEXT,
            finished_at TEXT
        )
        """)
        cur.execute("CREATE INDEX IF NOT EXISTS idx_ai_reports_user ON ai_reports (user_id, created_at)")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_ai_reports_domain ON ai_reports (store_domain)")
        # User categories (nested: parent_id) for competitors and winning
        # products; one item can be in many categories.
        cur.execute(f"""
        CREATE TABLE IF NOT EXISTS categories (
            id {idcol},
            user_id INTEGER NOT NULL,
            name TEXT NOT NULL,
            color TEXT DEFAULT '',
            parent_id INTEGER,
            sort INTEGER DEFAULT 0,
            created_at TEXT
        )
        """)
        cur.execute("CREATE INDEX IF NOT EXISTS idx_categories_user ON categories (user_id)")
        cur.execute("""
        CREATE TABLE IF NOT EXISTS category_items (
            category_id INTEGER NOT NULL,
            kind TEXT NOT NULL,
            item_id INTEGER NOT NULL,
            created_at TEXT,
            PRIMARY KEY (category_id, kind, item_id)
        )
        """)
        cur.execute("CREATE INDEX IF NOT EXISTS idx_category_items_item ON category_items (kind, item_id)")
        # Phase 7: simple per-user alert rules (toggles) for Saved & Alerts view.
        cur.execute("""
        CREATE TABLE IF NOT EXISTS user_alert_rules (
            user_id INTEGER PRIMARY KEY,
            rule_saved_scaling INTEGER DEFAULT 1,
            rule_store_new_product INTEGER DEFAULT 1,
            rule_niche_winner INTEGER DEFAULT 0,
            niche_slug TEXT DEFAULT '',
            send_telegram INTEGER DEFAULT 1,
            updated_at TEXT
        )
        """)
        # Product selling prices (DZD), read from the product page by the admin's
        # own browser (Chrome extension) or typed by hand. Never by the server.
        cur.execute("""
        CREATE TABLE IF NOT EXISTS product_prices (
            product_key TEXT PRIMARY KEY,
            host TEXT,
            price INTEGER,
            source TEXT,
            how TEXT,
            status TEXT,
            checked_at TEXT
        )
        """)
        cur.execute("CREATE INDEX IF NOT EXISTS idx_product_prices_price ON product_prices (price)")
        # What a product is (product_profile.py): type, behavior, season. AI-made once.
        cur.execute("""
        CREATE TABLE IF NOT EXISTS product_profiles (
            product_key TEXT PRIMARY KEY,
            ptype TEXT,
            problem TEXT,
            behavior TEXT,
            season TEXT,
            ad_price INTEGER,
            model TEXT,
            tries INTEGER DEFAULT 0,
            profiled_at TEXT
        )
        """)
        cur.execute("CREATE INDEX IF NOT EXISTS idx_product_profiles_type ON product_profiles (ptype, behavior)")
        # Store pixels: tracking IDs (Facebook / TikTok pixel, Google tags) read
        # from each store's product page. Stores sharing one are one network.
        cur.execute("""
        CREATE TABLE IF NOT EXISTS store_pixels (
            domain TEXT NOT NULL,
            kind TEXT NOT NULL,
            pixel_id TEXT NOT NULL,
            first_seen TEXT,
            last_seen TEXT,
            PRIMARY KEY (domain, kind, pixel_id)
        )
        """)
        cur.execute("CREATE INDEX IF NOT EXISTS idx_store_pixels_pixel ON store_pixels (kind, pixel_id)")
        cur.execute("""
        CREATE TABLE IF NOT EXISTS pixel_scans (
            domain TEXT PRIMARY KEY,
            status TEXT,
            checked_at TEXT,
            url TEXT,
            detail TEXT,
            platform TEXT DEFAULT ''
        )
        """)
        # Databases made before the platform column: add it (same as above).
        try:
            if self.is_postgres:
                cur.execute("ALTER TABLE pixel_scans ADD COLUMN IF NOT EXISTS platform TEXT DEFAULT ''")
            else:
                cols = [r[1] for r in cur.execute("PRAGMA table_info(pixel_scans)").fetchall()]
                if "platform" not in cols:
                    cur.execute("ALTER TABLE pixel_scans ADD COLUMN platform TEXT DEFAULT ''")
        except Exception:
            pass
        # LightFunnels sales tracker: one row per tracked storefront and one row
        # per probe (order number read from the store's thank-you page).
        cur.execute(f"""
        CREATE TABLE IF NOT EXISTS lf_stores (
            id {idcol},
            store_host TEXT UNIQUE NOT NULL,
            product_url TEXT,
            label TEXT DEFAULT '',
            account_id TEXT,
            account_uid TEXT,
            account_name TEXT,
            funnel_id TEXT,
            currency TEXT DEFAULT '',
            enabled INTEGER DEFAULT 1,
            interval_hours REAL DEFAULT 12.0,
            created_by INTEGER,
            created_at TEXT,
            last_probed_at TEXT,
            last_probe_status TEXT,
            last_error TEXT,
            last_order_number INTEGER,
            last_checked_at TEXT
        )
        """)
        cur.execute("CREATE INDEX IF NOT EXISTS idx_lf_stores_enabled ON lf_stores (enabled)")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_lf_stores_owner ON lf_stores (created_by)")
        cur.execute(f"""
        CREATE TABLE IF NOT EXISTS lf_probes (
            id {idcol},
            store_id INTEGER NOT NULL,
            store_host TEXT,
            account_id TEXT,
            funnel_id TEXT,
            order_name TEXT,
            order_number INTEGER,
            order_id TEXT,
            currency TEXT,
            total REAL,
            state TEXT,
            city TEXT,
            phone TEXT,
            ip TEXT,
            kind TEXT DEFAULT 'probe',
            error TEXT,
            probed_at TEXT
        )
        """)
        cur.execute("CREATE INDEX IF NOT EXISTS idx_lf_probes_store ON lf_probes (store_id, probed_at)")
        # kind: 'report' (strategy report) or 'audit' (per-product decision table);
        # audit: the audit rows as JSON.
        for col, ddl in (("kind", "TEXT DEFAULT 'report'"), ("audit", "TEXT")):
            try:
                if self.is_postgres:
                    cur.execute(f"ALTER TABLE ai_reports ADD COLUMN IF NOT EXISTS {col} {ddl}")
                else:
                    cols = [r[1] for r in cur.execute("PRAGMA table_info(ai_reports)").fetchall()]
                    if col not in cols:
                        cur.execute(f"ALTER TABLE ai_reports ADD COLUMN {col} {ddl}")
            except Exception:
                pass
        # Seed/refresh the taxonomy from code (idempotent by slug).
        try:
            p = "%s" if self.is_postgres else "?"
            now_seed = _now()
            for n in niche_defs.NICHES:
                kw_json = json.dumps([{"k": k, "w": w} for k, w in n["keywords"]], ensure_ascii=False)
                neg_json = json.dumps(n.get("negatives", []), ensure_ascii=False)
                cur.execute(f"SELECT id FROM niches WHERE slug = {p}", (n["slug"],))
                if cur.fetchone():
                    cur.execute(
                        f"UPDATE niches SET name_ar={p}, name_fr={p}, keywords={p}, negatives={p}, "
                        f"enabled=1, taxonomy_version=1, updated_at={p} WHERE slug={p}",
                        (n["name_ar"], n["name_fr"], kw_json, neg_json, now_seed, n["slug"]))
                else:
                    cur.execute(
                        f"INSERT INTO niches (slug, name_ar, name_fr, keywords, negatives, "
                        f"enabled, taxonomy_version, created_at, updated_at) "
                        f"VALUES ({p},{p},{p},{p},{p},1,1,{p},{p})",
                        (n["slug"], n["name_ar"], n["name_fr"], kw_json, neg_json,
                         now_seed, now_seed))
        except Exception as exc:  # noqa: BLE001
            logger.warning("niche seed notice: %s", exc)

        # Seed the admin user from environment variables only (never hardcode a
        # password in the repository). Without ADMIN_PASSWORD no admin is seeded.
        try:
            from werkzeug.security import generate_password_hash
            admin_email = (os.environ.get("ADMIN_EMAIL") or "").strip().lower()
            admin_password = (os.environ.get("ADMIN_PASSWORD") or "").strip()
            p = "%s" if self.is_postgres else "?"
            cur.execute(f"SELECT id FROM users WHERE email = {p}", (admin_email,))
            existing_admin = cur.fetchone()
            if admin_email and not existing_admin and admin_password:
                hashed = generate_password_hash(admin_password)
                now_str = datetime.now(timezone.utc).isoformat()
                cur.execute(
                    f"INSERT INTO users (email, password_hash, role, is_active, created_at) VALUES ({p},{p},'admin',1,{p})",
                    (admin_email, hashed, now_str)
                )
            elif admin_email and existing_admin:
                cur.execute(f"UPDATE users SET role='admin', is_active=1 WHERE email={p}", (admin_email,))
        except Exception as admin_err:
            logger.warning("Admin auto-seed notice: %s", admin_err)

        try:
            self._backfill_ad_events(cur, conn)
        except Exception as ev_err:  # noqa: BLE001
            logger.warning("ad_events backfill notice: %s", ev_err)

        try:
            self._backfill_found_via(cur, conn)
        except Exception as fv_err:  # noqa: BLE001
            logger.warning("found_via backfill notice: %s", fv_err)

        conn.commit()
        conn.close()
        try:
            self._load_niches()
        except Exception as exc:  # noqa: BLE001
            logger.warning("niche cache notice: %s", exc)
        try:
            self._load_blocked_domains()
            purged = self.purge_blocked_ads()
            if purged:
                logger.info("purged %s big-marketplace ads", purged)
            purged = self.purge_junk_ads()
            if purged:
                logger.info("purged %s drama-app / foreign-site ads", purged)
            purged = self.purge_non_arabic_ads()
            if purged:
                logger.info("purged %s non-Arabic ads", purged)
        except Exception as exc:  # noqa: BLE001
            logger.warning("blocked-domain purge notice: %s", exc)
        if os.environ.get("DB_SPEED_INDEXES", "1").strip().lower() not in ("0", "false", "no"):
            if self.is_postgres:
                threading.Thread(target=self.ensure_speed_indexes, name="db-indexes", daemon=True).start()
            else:  # SQLite (local/tests): instant, and no concurrent writer
                self.ensure_speed_indexes()

    # Indexes behind the ads listing: sort columns (so "newest / longest /
    # hunter … LIMIT 60" reads 60 index entries instead of sorting 100k rows)
    # and the selective filters (page, target, launch date).
    _SPEED_INDEXES = (
        ("idx_meta_ads_collected", "meta_ads (collected_at)"),
        ("idx_meta_ads_start", "meta_ads (start_date)"),
        ("idx_meta_ads_days", "meta_ads (days_active)"),
        ("idx_meta_ads_hunter", "meta_ads (hunter_score)"),
        ("idx_meta_ads_page", "meta_ads (page_id)"),
        ("idx_meta_ads_target", "meta_ads (target_id)"),
    )
    # PostgreSQL only: trigram indexes make the text search (LIKE '%…%')
    # use an index instead of reading every ad body.
    _TRGM_INDEXES = (
        ("idx_meta_ads_body_trgm", "meta_ads USING gin (body gin_trgm_ops)"),
        ("idx_meta_ads_pname_trgm", "meta_ads USING gin (page_name gin_trgm_ops)"),
        ("idx_meta_ads_domain_trgm", "meta_ads USING gin (store_domain gin_trgm_ops)"),
    )

    def ensure_speed_indexes(self) -> None:
        """Create the listing indexes if missing. Runs in a background thread
        at startup; on PostgreSQL the build is CONCURRENTLY, so scraping and
        the dashboard keep working while a big table is indexed."""
        t0 = time.perf_counter()
        made = []
        if not self.is_postgres:
            for name, target in self._SPEED_INDEXES:
                try:
                    self._execute(f"CREATE INDEX IF NOT EXISTS {name} ON {target}")
                except Exception as exc:  # noqa: BLE001
                    logger.warning("index %s notice: %s", name, exc)
            return
        wanted = list(self._SPEED_INDEXES)
        try:
            self._execute("CREATE EXTENSION IF NOT EXISTS pg_trgm")
            wanted += list(self._TRGM_INDEXES)
        except Exception as exc:  # noqa: BLE001
            logger.warning("pg_trgm unavailable, text search stays unindexed: %s", exc)
        for name, target in wanted:
            try:
                row = self._query_one(
                    "SELECT i.indisvalid AS ok FROM pg_class c JOIN pg_index i ON i.indexrelid = c.oid "
                    "WHERE c.relname = %s", (name,))
                if row and row.get("ok"):
                    continue
                if row:  # left invalid by an interrupted concurrent build
                    self._execute(f"DROP INDEX CONCURRENTLY IF EXISTS {name}")
                self._execute(f"CREATE INDEX CONCURRENTLY IF NOT EXISTS {name} ON {target}")
                made.append(name)
            except Exception as exc:  # noqa: BLE001
                logger.warning("index %s notice: %s", name, exc)
        if made:
            try:
                self._execute("ANALYZE meta_ads")
            except Exception:  # noqa: BLE001
                pass
            logger.info("speed indexes built in %.1fs: %s", time.perf_counter() - t0, ", ".join(made))

    def _backfill_product_keys(self, cur, conn, batch: int = 2000) -> None:
        """Compute product_key for ads stored before grouping existed."""
        from store_filter import product_key
        p = self._ph()
        total = 0
        while True:
            cur.execute(f"SELECT ad_id, page_id, link_url, body, store_domain FROM meta_ads "
                        f"WHERE product_key IS NULL OR product_key = '' LIMIT {int(batch)}")
            rows = cur.fetchall()
            if not rows:
                break
            updates = [(product_key(r[1], r[2], r[3], r[4]), r[0]) for r in rows]
            cur.executemany(f"UPDATE meta_ads SET product_key={p} WHERE ad_id={p}", updates)
            conn.commit()
            total += len(rows)
        if total:
            logger.info("product_key backfilled for %s ads", total)

    # ── ad lifecycle events (launched / stopped / resumed) ────────────────
    _EVENT_COLS = ("ad_id", "market", "page_id", "store_domain", "product_key", "query",
                   "page_name", "body", "link_url", "event", "event_at", "detail", "created_at")

    def _event_values(self, ad_id: str, event: str, event_at: str, detail: dict,
                      row: dict) -> tuple:
        market = "global" if str((row or {}).get("market") or "dz").lower() == "global" else "dz"
        body = str((row or {}).get("body") or "")
        return (
            str(ad_id), market,
            str((row or {}).get("page_id") or ""),
            str((row or {}).get("store_domain") or ""),
            str((row or {}).get("product_key") or ""),
            str((row or {}).get("query") or ""),
            str((row or {}).get("page_name") or ""),
            body[:2000],
            str((row or {}).get("link_url") or ""),
            event, event_at or _now(),
            json.dumps(detail or {}, ensure_ascii=False), _now(),
        )

    def _log_ad_events(self, events: list[tuple]) -> None:
        if not events:
            return
        p = self._ph()
        cols = ", ".join(self._EVENT_COLS)
        ph = ", ".join([p] * len(self._EVENT_COLS))
        conn = self._connect()
        try:
            cur = conn.cursor()
            cur.executemany(f"INSERT INTO ad_events ({cols}) VALUES ({ph})", events)
            conn.commit()
        except Exception as exc:  # noqa: BLE001
            logger.warning("ad_events insert failed: %s", exc)
        finally:
            conn.close()

    def _backfill_ad_events(self, cur, conn) -> None:
        """One-time history seed from the current meta_ads columns."""
        p = self._ph()
        detail = json.dumps({"backfilled": True}, ensure_ascii=False)
        now = _now()
        cols = ", ".join(self._EVENT_COLS)
        select_common = (
            "m.ad_id, COALESCE(m.market, 'dz'), m.page_id, m.store_domain, m.product_key, "
            "m.query, m.page_name, m.body, m.link_url")
        cur.execute(
            f"INSERT INTO ad_events ({cols}) "
            f"SELECT {select_common}, 'launched', "
            f"COALESCE(m.first_seen, m.start_date, m.collected_at), {p}, {p} "
            f"FROM meta_ads m WHERE NOT EXISTS ("
            f"SELECT 1 FROM ad_events e WHERE e.ad_id=m.ad_id AND e.event='launched')",
            (detail, now))
        launched = cur.rowcount or 0
        cur.execute(
            f"INSERT INTO ad_events ({cols}) "
            f"SELECT {select_common}, 'stopped', "
            f"COALESCE(m.stopped_at, m.last_seen_active), {p}, {p} "
            f"FROM meta_ads m WHERE m.is_active = 0 "
            f"AND (m.stopped_at IS NOT NULL OR m.last_seen_active IS NOT NULL) "
            f"AND NOT EXISTS (SELECT 1 FROM ad_events e "
            f"WHERE e.ad_id=m.ad_id AND e.event='stopped')",
            (detail, now))
        stopped = cur.rowcount or 0
        conn.commit()
        if launched or stopped:
            logger.info("ad_events backfilled: %s launched, %s stopped", launched, stopped)

    def _backfill_found_via(self, cur, conn) -> None:
        """Ads stored before ``found_via`` existed: the keyword tag written in
        the same save as the ad (same timestamp) tells which scan found it.
        No tag at that moment = found by a status check (it saves untagged)."""
        cur.execute("CREATE INDEX IF NOT EXISTS idx_meta_ads_found_via ON meta_ads (found_via)")
        cur.execute(
            "UPDATE meta_ads SET found_via = COALESCE(("
            "SELECT CASE "
            "WHEN k.keyword LIKE 'كل إعلانات السوق%' THEN 'market' "
            "WHEN k.keyword LIKE '%توسيع الصفحات%' THEN 'expand' "
            "WHEN k.keyword IN ('chrome_extension', 'sync_history') OR k.keyword LIKE 'page:%' THEN 'extension' "
            "WHEN k.target_id IS NOT NULL THEN 'target' "
            "ELSE 'search' END "
            "FROM ad_keywords k WHERE k.ad_id = meta_ads.ad_id "
            "AND k.first_seen <= meta_ads.first_seen "
            "ORDER BY k.first_seen, k.keyword LIMIT 1), "
            "'check') "
            "WHERE found_via IS NULL")
        n = cur.rowcount or 0
        conn.commit()
        if n:
            logger.info("found_via backfilled for %s ads", n)

    def backfill_creative_keys(self, batch: int = 2000) -> int:
        """Ads saved before ``creative_key`` existed, a batch at a time (each
        batch its own short transaction, so saves are never held up). Same
        rule as lifecycle.creative_key. Returns the number of ads filled."""
        import lifecycle
        p = self._ph()
        total = 0
        while True:
            rows = self._query(f"SELECT ad_id, video_url, preview_image_url FROM meta_ads "
                               f"WHERE creative_key IS NULL LIMIT {int(batch)}")
            if not rows:
                break
            vals = [(lifecycle.creative_key(r.get("video_url"), r.get("preview_image_url")),
                     r["ad_id"]) for r in rows]
            conn = self._connect()
            try:
                conn.cursor().executemany(
                    f"UPDATE meta_ads SET creative_key = {p} WHERE ad_id = {p} "
                    f"AND creative_key IS NULL", vals)
                conn.commit()
            finally:
                conn.close()
            total += len(rows)
            if len(rows) < batch:
                break
        return total

    def _target_event_scope(self, target: dict) -> tuple[str, list]:
        p = self._ph()
        typ = str(target.get("type") or "keyword").strip().lower()
        val = str(target.get("target_value") or "").strip()
        mkt = str(target.get("market") or "dz").lower()
        mcond = "e.market = 'global'" if mkt == "global" else "(e.market IS NULL OR e.market = 'dz')"
        if typ == "domain" or (typ == "page" and not val.isdigit()):
            dom = val.lower()
            if dom.startswith("www."):
                dom = dom[4:]
            return f"({mcond}) AND (LOWER(e.store_domain) = {p} OR e.query = {p})", [dom, val]
        if typ == "page":
            return f"({mcond}) AND e.page_id = {p}", [val]
        # keyword / custom_url events carry the scrape query.
        return f"({mcond}) AND e.query = {p}", [val]

    @staticmethod
    def _period_days(start, end) -> Optional[int]:
        s = _to_algeria_date(str(start or ""))
        e = _to_algeria_date(str(end or ""))
        if not s or not e:
            return None
        return max(1, (e - s).days + 1)

    def _build_ad_activity(self, events: list[dict]) -> list[dict]:
        """Group the event stream into one summary per ad, with running periods.

        Each period is a closed/open run: ``start`` -> ``end`` + ``days``. A
        stopped ad can have several periods (stop -> resume -> stop...)."""
        grouped: dict[str, list] = {}
        for e in events:
            grouped.setdefault(str(e.get("ad_id") or ""), []).append(e)
        out: list[dict] = []
        for ad_id, evs in grouped.items():
            if not ad_id:
                continue
            evs.sort(key=lambda x: (x.get("event_at") or "", x.get("id") or 0))
            last = evs[-1]
            current_active = last.get("current_active")
            current_active = bool(current_active) if current_active is not None else None
            periods: list[dict] = []
            open_p = None
            relaunch_of = ""
            for e in evs:
                ev = e.get("event")
                d = e.get("detail") or {}
                if ev == "launched":
                    open_p = {
                        "start": d.get("start_date") or str(e.get("event_at") or "")[:10],
                        "detected_at": e.get("event_at") or "",
                        "kind": "launch",
                        "relaunch_of": d.get("relaunch_of") or "",
                        "previous_stopped_at": d.get("previous_stopped_at") or "",
                        "downtime_days": d.get("downtime_days"),
                    }
                    if d.get("relaunch_of"):
                        relaunch_of = str(d["relaunch_of"])
                elif ev == "resumed":
                    open_p = {
                        "start": e.get("event_at") or "",
                        "detected_at": e.get("event_at") or "",
                        "kind": "resume",
                        "previous_stopped_at": d.get("previous_stopped_at") or "",
                        "downtime_days": d.get("downtime_days"),
                    }
                elif ev == "stopped":
                    start = open_p.get("start") if open_p else ""
                    days = self._period_days(start, e.get("event_at"))
                    if days is None:
                        days = d.get("days_active")
                    period = {
                        "start": start, "end": e.get("event_at") or "",
                        "days": days, "open": False,
                        "stop_detected_at": e.get("created_at") or "",
                        "kind": open_p.get("kind", "unknown") if open_p else "unknown",
                        "relaunch_of": open_p.get("relaunch_of", "") if open_p else "",
                    }
                    periods.append(period)
                    e["period_start"] = period["start"]
                    e["period_end"] = period["end"]
                    e["period_days"] = days
                    e["stop_detected_at"] = period["stop_detected_at"]
                    open_p = None
            if open_p:
                if current_active:
                    end = algeria_today().isoformat()
                    is_open = True
                else:
                    end = last.get("meta_stopped_at") or last.get("meta_last_seen_active") \
                        or open_p.get("detected_at")
                    is_open = False
                periods.append({
                    "start": open_p.get("start") or "", "end": end,
                    "days": self._period_days(open_p.get("start"), end),
                    "open": is_open, "stop_detected_at": "",
                    "kind": open_p.get("kind", "unknown"),
                    "relaunch_of": open_p.get("relaunch_of", ""),
                })
            closed = [x for x in periods if not x.get("open")]
            out.append({
                "ad_id": ad_id,
                "page_name": last.get("page_name") or "",
                "body": last.get("body") or "",
                "link_url": last.get("link_url") or "",
                "store_domain": last.get("store_domain") or "",
                "product_key": last.get("product_key") or "",
                "current_active": current_active,
                "meta_start_date": last.get("meta_start_date") or "",
                "first_event_at": evs[0].get("event_at") or "",
                "last_event_at": last.get("event_at") or "",
                "periods": periods,
                "cycles": len(periods),
                "total_running_days": sum(int(x.get("days") or 0) for x in periods),
                "last_stop_at": closed[-1]["end"] if closed else "",
                "last_stop_detected_at": closed[-1].get("stop_detected_at") if closed else "",
                "relaunch_of": relaunch_of,
                "relaunched_by": [],
                "events_count": len(evs),
            })
        by_old: dict[str, list] = {}
        for s in out:
            if s.get("relaunch_of"):
                by_old.setdefault(str(s["relaunch_of"]), []).append(s["ad_id"])
        for s in out:
            s["relaunched_by"] = by_old.get(s["ad_id"], [])
        out.sort(key=lambda s: s.get("last_event_at") or "", reverse=True)
        return out

    def target_activity(self, target: dict, limit: int = 200) -> dict:
        """Rich timeline for one competitor: launches, stops, resumes + scans."""
        p = self._ph()
        ev_scope, ev_params = self._target_event_scope(target)
        fetch = max(int(limit), 3000)
        events = self._query(
            f"SELECT e.*, m.is_active AS current_active, m.start_date AS meta_start_date, "
            f"m.days_active AS current_days, m.stopped_at AS meta_stopped_at, "
            f"m.last_seen_active AS meta_last_seen_active, m.preview_image_url "
            f"FROM ad_events e LEFT JOIN meta_ads m ON m.ad_id = e.ad_id "
            f"WHERE {ev_scope} ORDER BY e.event_at DESC, e.id DESC LIMIT {int(fetch)}",
            tuple(ev_params))
        for r in events:
            try:
                r["detail"] = json.loads(r.get("detail") or "{}")
            except Exception:
                r["detail"] = {}
        ads = self._build_ad_activity(events)
        timeline = events[:int(limit)]
        ad_scope, ad_params = self._target_ad_scope(target)
        srow = self._query_one(
            f"SELECT COUNT(*) AS total, "
            f"SUM(CASE WHEN is_active = 1 THEN 1 ELSE 0 END) AS active "
            f"FROM meta_ads WHERE {ad_scope}", tuple(ad_params)) or {}
        cutoff = (datetime.now(timezone.utc) - timedelta(days=7)).isoformat()
        counts = {r["event"]: int(r["c"] or 0) for r in self._query(
            f"SELECT e.event, COUNT(*) AS c FROM ad_events e WHERE {ev_scope} "
            f"AND e.event_at >= {p} GROUP BY e.event", tuple(ev_params) + (cutoff,))}
        scans = []
        if str(target.get("type") or "") == "page":
            scans = self._query(
                f"SELECT captured_at, active_ads_count, total_ads_count FROM page_snapshots "
                f"WHERE page_id={p} ORDER BY id DESC LIMIT 100",
                (str(target.get("target_value") or ""),))
        total = int(srow.get("total") or 0)
        active = int(srow.get("active") or 0)
        return {
            "target": target,
            "summary": {
                "total_ads": total,
                "active_ads": active,
                "stopped_ads": max(0, total - active),
                "launched_7d": counts.get("launched", 0),
                "stopped_7d": counts.get("stopped", 0),
                "resumed_7d": counts.get("resumed", 0),
            },
            "ads": ads[:500],
            "events": timeline,
            "scans": scans,
        }

    # ── low-level helpers ─────────────────────────────────────────────────
    def _execute(self, sql: str, params: tuple = ()) -> None:
        t0 = time.perf_counter()
        conn = self._connect()
        try:
            cur = conn.cursor()
            cur.execute(sql, params)
            conn.commit()
        finally:
            conn.close()
            _log_if_slow(sql, t0)

    def _query(self, sql: str, params: tuple = ()) -> list[dict]:
        t0 = time.perf_counter()
        conn = self._connect()
        try:
            cur = conn.cursor()
            cur.execute(sql, params)
            rows = cur.fetchall()
            if self.is_postgres:
                cols = [c[0] for c in cur.description]
                return [dict(zip(cols, r)) for r in rows]
            return [dict(r) for r in rows]
        finally:
            conn.close()
            _log_if_slow(sql, t0)

    # ── short-lived result cache (counters only) ──────────────────────────
    # Totals and filter-bar counters scan the whole ads table. They are asked
    # for on every page change and by several timers, but nobody needs them to
    # the second: they are reused for CACHE_TTL seconds and dropped at once
    # when ads are deleted or a user's scope / a filter setting changes.
    CACHE_TTL = float(os.environ.get("DB_CACHE_TTL", "30"))

    def _cached(self, key: tuple, compute):
        if self.CACHE_TTL <= 0:
            return compute()
        now = time.monotonic()
        with _CACHE_LOCK:
            hit = self._result_cache.get(key)
            if hit and now - hit[0] < self.CACHE_TTL:
                return hit[1]
        val = compute()
        with _CACHE_LOCK:
            if len(self._result_cache) > 2000:
                self._result_cache.clear()
            self._result_cache[key] = (now, val)
        return val

    def invalidate_cache(self) -> None:
        with _CACHE_LOCK:
            self._result_cache.clear()

    def _query_one(self, sql: str, params: tuple = ()) -> Optional[dict]:
        rows = self._query(sql, params)
        return rows[0] if rows else None

    # ── per-user scoping ──────────────────────────────────────────────────
    def _user_scope_sql(self, prefix: str = "") -> str:
        """WHERE fragment for the ads a user sees (params: _user_scope_params):
        ads they saved, every ad of the pages they track, and the ads
        collected for their store / keyword / custom-link competitors.

        ``prefix`` qualifies the ad columns (e.g. ``"m."``) when the fragment is
        used in a join that also exposes an ``ad_id`` column."""
        p = self._ph()
        mine = (f"SELECT t.target_value FROM targets t JOIN user_targets ut ON ut.target_id = t.id "
                f"WHERE ut.user_id = {p}")
        return (f"({prefix}ad_id IN (SELECT ad_id FROM user_ads WHERE user_id = {p}) "
                f"OR {prefix}page_id IN (SELECT page_id FROM user_pages WHERE user_id = {p}) "
                f"OR {prefix}store_domain IN ({mine} AND t.type = 'domain') "
                f"OR {prefix}query IN ({mine} AND t.type IN ('keyword', 'custom_url', 'domain')))")

    @staticmethod
    def _user_scope_params(user_id: int) -> list:
        return [int(user_id)] * 4

    @_invalidates_cache
    def link_user_ad(self, user_id: int, ad_id: str) -> None:
        aid = str(ad_id or "").strip()
        if not user_id or not aid:
            return
        p = self._ph()
        conflict = "ON CONFLICT (user_id, ad_id) DO NOTHING"
        self._execute(f"INSERT INTO user_ads (user_id, ad_id, saved_at) VALUES ({p},{p},{p}) {conflict}",
                      (int(user_id), aid, _now()))

    @_invalidates_cache
    def link_user_page(self, user_id: int, page_id: str) -> None:
        pid = str(page_id or "").strip()
        if not user_id or not pid:
            return
        p = self._ph()
        conflict = "ON CONFLICT (user_id, page_id) DO NOTHING"
        self._execute(f"INSERT INTO user_pages (user_id, page_id, tracked_at) VALUES ({p},{p},{p}) {conflict}",
                      (int(user_id), pid, _now()))

    @_invalidates_cache
    def unlink_user_page(self, user_id: int, page_id: str) -> int:
        """Remove one user's tracking of a page. Returns how many users still track it."""
        pid = str(page_id or "").strip()
        p = self._ph()
        self._execute(f"DELETE FROM user_pages WHERE user_id={p} AND page_id={p}", (int(user_id), pid))
        return self.count_page_trackers(pid)

    def count_page_trackers(self, page_id: str) -> int:
        row = self._query_one(f"SELECT COUNT(*) AS c FROM user_pages WHERE page_id={self._ph()}",
                              (str(page_id or "").strip(),))
        return int(row["c"]) if row and row.get("c") else 0

    def list_user_page_ids(self, user_id: int) -> list[str]:
        rows = self._query(f"SELECT page_id FROM user_pages WHERE user_id={self._ph()}", (int(user_id),))
        return [str(r["page_id"]) for r in rows]

    # ── public API ────────────────────────────────────────────────────────
    def _calc_days_active(self, start_date_str: str, first_seen_str: str,
                          is_active: bool = True, last_seen_active: str = "") -> int:
        """Days the ad has been running, launch day = day 1, in Algeria time.

        A running ad counts up to today; a stopped one up to the last day it
        was seen active. Stored values are refreshed daily
        (:meth:`refresh_days_active`) so they never freeze at scrape time.
        """
        start = _to_algeria_date(start_date_str) or _to_algeria_date(first_seen_str)
        if not start:
            return 1
        end = algeria_today()
        if not is_active:
            end = _to_algeria_date(last_seen_active) or end
        return max(1, (end - start).days + 1)

    # ── daily status check (is the ad still running?) ─────────────────────
    def status_check_pages(self) -> list[str]:
        """Pages that still have ads marked active, in a stable order."""
        rows = self._query("SELECT DISTINCT page_id FROM meta_ads "
                           "WHERE is_active = 1 AND page_id IS NOT NULL AND page_id != '' "
                           "AND (market IS NULL OR market = 'dz') ORDER BY page_id")
        return [str(r["page_id"]) for r in rows]

    def top_active_pages(self, n: int = 2) -> list[str]:
        rows = self._query("SELECT page_id, COUNT(*) AS c FROM meta_ads WHERE is_active = 1 "
                           "AND page_id IS NOT NULL AND (market IS NULL OR market = 'dz') "
                           f"AND page_id != '' GROUP BY page_id ORDER BY c DESC LIMIT {int(n)}")
        return [str(r["page_id"]) for r in rows]

    def active_ads_of_pages(self, page_ids: list[str]) -> list[dict]:
        if not page_ids:
            return []
        p = self._ph()
        return self._query(
            f"SELECT ad_id, page_id, collation_id, product_key, last_seen_active, "
            f"preview_image_url, video_url, video_sd_url FROM meta_ads "
            f"WHERE is_active = 1 AND (market IS NULL OR market = 'dz') "
            f"AND page_id IN ({', '.join([p] * len(page_ids))})", tuple(page_ids))

    def refresh_ad_media(self, fresh: dict[str, dict]) -> int:
        """fresh = {ad_id: {preview_image_url, video_url, video_sd_url}} taken
        from Meta's current answer. Facebook media links are signed and expire
        after a few days; the check sees every running ad, so it writes the
        new links back. An empty or non-web value keeps the stored one.
        Returns how many ads got at least one new link."""
        cols = ("preview_image_url", "video_url", "video_sd_url")
        p = self._ph()
        rows = []
        for aid, media in (fresh or {}).items():
            vals = []
            for c in cols:
                v = str((media or {}).get(c) or "").strip()
                vals.append(v if v.lower().startswith(("http://", "https://")) else "")
            if any(vals):
                rows.append((str(aid), vals))
        if not rows:
            return 0
        sets = ", ".join(f"{c} = COALESCE(NULLIF({p}, ''), {c})" for c in cols)
        # Only rows where a non-empty new link differs from the stored one.
        changed = " OR ".join(f"({p} <> '' AND COALESCE({c}, '') <> {p})" for c in cols)
        sql = f"UPDATE meta_ads SET {sets} WHERE ad_id = {p} AND ({changed})"
        n = 0
        conn = self._connect()
        try:
            cur = conn.cursor()
            for aid, (img, vid, sd) in rows:
                cur.execute(sql, (img, vid, sd, aid, img, img, vid, vid, sd, sd))
                n += max(0, cur.rowcount or 0)
            conn.commit()
        finally:
            conn.close()
        return n

    @_changes_ads
    def apply_status_check(self, confirmed: dict[str, str], stopped: list[str]) -> None:
        """confirmed = {ad_id: collation_id or ''} seen running now; stopped =
        ad_ids gone from Meta. A stopped ad keeps last_seen_active (its last
        confirmed day), so days_active stops counting there."""
        p = self._ph()
        now = _now()
        conn = self._connect()
        try:
            cur = conn.cursor()
            if confirmed:
                cur.executemany(
                    f"UPDATE meta_ads SET is_active = 1, stopped_at = NULL, last_seen_active = {p}, "
                    f"status_checked_at = {p}, collation_id = COALESCE(NULLIF({p}, ''), collation_id) "
                    f"WHERE ad_id = {p}",
                    [(now, now, cid or "", aid) for aid, cid in confirmed.items()])
            if stopped:
                cur.executemany(
                    f"UPDATE meta_ads SET is_active = 0, status_checked_at = {p}, "
                    f"stopped_at = COALESCE(last_seen_active, {p}) WHERE ad_id = {p}",
                    [(now, now, aid) for aid in stopped])
            conn.commit()
        finally:
            conn.close()
        events: list[tuple] = []
        for aid in stopped:
            row = self._query_one(
                f"SELECT ad_id, page_name, page_id, store_domain, product_key, query, body, "
                f"link_url, market, start_date, first_seen, last_seen_active, stopped_at "
                f"FROM meta_ads WHERE ad_id = {p}", (aid,))
            if row:
                d = self._calc_days_active(row.get("start_date") or "", row.get("first_seen") or "",
                                           False, row.get("last_seen_active") or "")
                self._execute(f"UPDATE meta_ads SET days_active = {p} WHERE ad_id = {p}", (d, aid))
                events.append(self._event_values(
                    aid, "stopped", row.get("stopped_at") or now,
                    {"days_active": d,
                     "last_seen_active": row.get("last_seen_active") or "",
                     "start_date": row.get("start_date") or ""},
                    dict(row)))
        self._log_ad_events(events)

    # ── on-demand target re-scan reconciliation ───────────────────────────
    def _target_ad_scope(self, target: dict) -> tuple[str, list]:
        """SQL condition matching the ads a competitor target owns."""
        p = self._ph()
        typ = str(target.get("type") or "keyword").strip().lower()
        val = str(target.get("target_value") or "").strip()
        mkt = str(target.get("market") or "dz").lower()
        mcond = "market = 'global'" if mkt == "global" else "(market IS NULL OR market = 'dz')"
        if typ == "domain":
            dom = val.lower()
            if dom.startswith("www."):
                dom = dom[4:]
            return f"({mcond}) AND (LOWER(store_domain) = {p} OR query = {p})", [dom, val]
        if typ == "page":
            return f"({mcond}) AND (page_id = {p} OR query = {p})", [val, val]
        if typ == "custom_url":
            return f"({mcond}) AND query = {p}", [val]
        return (f"({mcond}) AND (query = {p} OR ad_id IN "
                f"(SELECT ad_id FROM ad_keywords WHERE keyword = {p}))", [val, val])

    @_changes_ads
    def reconcile_target_ads(self, target: dict, seen_ids: list[str],
                             seen_collations: Optional[list[str]] = None,
                             seen_product_keys: Optional[list[str]] = None) -> dict:
        """Mark this target's active ads that the fresh scan did not return as
        stopped, exactly like the daily status check does.

        A previously active ad is kept alive when the scan returned its id, a
        copy of its collation group, or another ad of the same product."""
        clause, params = self._target_ad_scope(target)
        rows = self._query(
            f"SELECT ad_id, collation_id, product_key FROM meta_ads "
            f"WHERE is_active = 1 AND ({clause})", tuple(params))
        ids = {str(x) for x in (seen_ids or [])}
        colls = {str(x) for x in (seen_collations or []) if x}
        pkeys = {str(x) for x in (seen_product_keys or []) if x}
        confirmed: dict[str, str] = {}
        stopped: list[str] = []
        for r in rows:
            aid = str(r["ad_id"])
            cid = str(r.get("collation_id") or "")
            pk = str(r.get("product_key") or "")
            if aid in ids or (cid and cid in colls) or (pk and pk in pkeys):
                confirmed[aid] = ""
            else:
                stopped.append(aid)
        if confirmed or stopped:
            self.apply_status_check(confirmed, stopped)
        return {"checked": len(rows), "confirmed": len(confirmed), "stopped": len(stopped)}

    @_changes_ads
    def refresh_days_active(self) -> int:
        """Recompute days_active for every ad (run once a day). Returns rows changed."""
        p = self._ph()
        rows = self._query("SELECT ad_id, start_date, first_seen, is_active, last_seen_active, "
                           "days_active FROM meta_ads")
        updates = []
        for r in rows:
            d = self._calc_days_active(r.get("start_date") or "", r.get("first_seen") or "",
                                       bool(r.get("is_active")), r.get("last_seen_active") or "")
            if d != r.get("days_active"):
                updates.append((d, r["ad_id"]))
        if updates:
            conn = self._connect()
            try:
                cur = conn.cursor()
                cur.executemany(f"UPDATE meta_ads SET days_active={p} WHERE ad_id={p}", updates)
                conn.commit()
            finally:
                conn.close()
        return len(updates)

    def save_ad(self, ad: dict[str, Any], query: str = "", country: str = "DZ",
                target_id: Optional[int] = None, market: str = "dz",
                found_via: str = "", found_job_id: Optional[int] = None) -> bool:
        """Upsert an ad with lifecycle tracking. Returns True if the ad is NEW.

        ``found_via`` / ``found_job_id`` (see ad_source.py) are written on the
        first save only: they say which scan brought the ad in."""
        p = self._ph()
        ad_id = str(ad.get("ad_id") or "")
        if not ad_id:
            return False
        market = "global" if str(market or "").strip().lower() == "global" else "dz"

        existing = self._query_one(
            f"SELECT first_seen, start_date, product_key, is_active, stopped_at, last_seen_active, "
            f"days_active FROM meta_ads WHERE ad_id={p}", (ad_id,))
        is_new = existing is None
        old_pkey = str((existing or {}).get("product_key") or "")
        now = _now()
        first_seen = existing["first_seen"] if existing and existing.get("first_seen") else now
        start_date = str(ad.get("start_date") or (existing.get("start_date") if existing else "") or "")
        incoming_active = bool(ad.get("is_active", True))
        # A stopped ad ran until Meta's stop date, not until today: count its
        # days up to that date (or the last day we saw it running).
        stop_date = str(ad.get("stop_date") or "")[:10]
        if incoming_active:
            last_seen = now
        else:
            last_seen = (stop_date or (existing or {}).get("last_seen_active") or now)
        days_active = self._calc_days_active(start_date, first_seen, incoming_active, last_seen)

        # Links are rendered in the dashboard: only plain web URLs are kept
        # (no javascript:/data: tricks coming from ads or the extension).
        def _web_url(v) -> str:
            v = str(v or "").strip()
            return v if v.lower().startswith(("http://", "https://")) else ""
        ad = dict(ad)
        ad["link_url"] = _web_url(ad.get("link_url"))
        ad["market"] = market
        preview_img = _web_url(ad.get("preview_image_url"))
        # Big marketplaces are never stored (they are also purged on startup).
        if self.is_blocked_domain(ad.get("store_domain") or "") or self.is_unwanted_ad(ad):
            return False
        from store_filter import product_key
        pkey = product_key(str(ad.get("page_id") or ""), ad.get("link_url") or "",
                           ad.get("body") or "", ad.get("store_domain") or "")
        cols = ("ad_id", "page_name", "page_id", "start_date", "is_active", "link_url",
                "store_domain", "platform", "body", "cta_text", "collation_count",
                "publisher_platforms", "query", "country", "collected_at", "first_seen",
                "last_seen_active", "days_active", "target_id", "preview_image_url",
                "video_url", "video_sd_url", "product_key", "collation_id", "market",
                "found_via", "found_job_id", "creative_key")
        import lifecycle
        import ad_source
        if not ad_source.valid(found_via):
            found_via = ad_source.EXTENSION if ad_source.for_extension_tag(query) else ad_source.UNKNOWN
        values = (
            ad_id,
            ad.get("page_name") or "",
            str(ad.get("page_id") or ""),
            start_date,
            1 if incoming_active else 0,
            ad.get("link_url") or "",
            ad.get("store_domain") or "",
            ad.get("platform") or "",
            ad.get("body") or "",
            ad.get("cta_text") or "",
            int(ad.get("collation_count") or 1),
            json.dumps(ad.get("publisher_platforms") or [], ensure_ascii=False),
            query,
            country,
            now,
            first_seen,
            last_seen,  # last_seen_active
            days_active,
            target_id,
            preview_img,
            _web_url(ad.get("video_url")),
            _web_url(ad.get("video_sd_url")),
            pkey,
            str(ad.get("collation_id") or ""),
            market,
            found_via,
            int(found_job_id) if found_job_id else None,
            lifecycle.creative_key(_web_url(ad.get("video_url")), preview_img),
        )
        placeholders = ", ".join([p] * len(cols))
        col_list = ", ".join(cols)
        conn = self._connect()
        try:
            cur = conn.cursor()
            # first_seen is preserved on updates
            if self.is_postgres:
                updates = ", ".join(f"{c} = EXCLUDED.{c}" for c in cols if c not in ("ad_id", "first_seen", "video_sd_url", "found_via", "found_job_id"))
                updates = updates.replace("collation_id = EXCLUDED.collation_id",
                                          "collation_id = COALESCE(NULLIF(EXCLUDED.collation_id, ''), meta_ads.collation_id)")
                updates += ", video_sd_url = COALESCE(NULLIF(EXCLUDED.video_sd_url, ''), meta_ads.video_sd_url)"
                updates += ", stopped_at = CASE WHEN EXCLUDED.is_active = 1 THEN NULL ELSE meta_ads.stopped_at END"
                sql = (f"INSERT INTO meta_ads ({col_list}) VALUES ({placeholders}) "
                       f"ON CONFLICT (ad_id) DO UPDATE SET {updates}")
            else:
                updates = ", ".join(f"{c} = excluded.{c}" for c in cols if c not in ("ad_id", "first_seen", "video_sd_url", "found_via", "found_job_id"))
                updates = updates.replace("collation_id = excluded.collation_id",
                                          "collation_id = COALESCE(NULLIF(excluded.collation_id, ''), meta_ads.collation_id)")
                updates += ", video_sd_url = COALESCE(NULLIF(excluded.video_sd_url, ''), meta_ads.video_sd_url)"
                updates += ", stopped_at = CASE WHEN excluded.is_active = 1 THEN NULL ELSE meta_ads.stopped_at END"
                sql = (f"INSERT INTO meta_ads ({col_list}) VALUES ({placeholders}) "
                       f"ON CONFLICT(ad_id) DO UPDATE SET {updates}")
            cur.execute(sql, values)
            if not incoming_active:
                # Meta's own stop date wins; else keep a known one, else the last day seen.
                cur.execute(f"UPDATE meta_ads SET stopped_at = COALESCE({p}, stopped_at, {p}) WHERE ad_id = {p}",
                            (stop_date or None, last_seen, ad_id))
            # Tag the ad with the keyword that found it (many per ad, kept).
            kw = (query or "").strip()
            if kw:
                if self.is_postgres:
                    cur.execute(
                        f"INSERT INTO ad_keywords (ad_id, keyword, target_id, first_seen, last_seen) "
                        f"VALUES ({p},{p},{p},{p},{p}) "
                        f"ON CONFLICT (ad_id, keyword) DO UPDATE SET "
                        f"last_seen = EXCLUDED.last_seen, "
                        f"target_id = COALESCE(EXCLUDED.target_id, ad_keywords.target_id)",
                        (ad_id, kw, target_id, now, now))
                else:
                    cur.execute(
                        f"INSERT OR IGNORE INTO ad_keywords (ad_id, keyword, target_id, first_seen, last_seen) "
                        f"VALUES ({p},{p},{p},{p},{p})", (ad_id, kw, target_id, now, now))
                    cur.execute(
                        f"UPDATE ad_keywords SET last_seen = {p}, "
                        f"target_id = COALESCE({p}, target_id) "
                        f"WHERE ad_id = {p} AND keyword = {p}",
                        (now, target_id, ad_id, kw))
            # Niche classification (multi-label, rules-based) for new ads.
            try:
                self._save_niche_rows(cur, ad_id, self._classify_results(ad), now)
            except Exception as niche_err:  # noqa: BLE001
                logger.debug("niche classify failed: %s", niche_err)
            # Lifecycle timeline: log launches, stops and resumes only when
            # the state actually changes (repeated scans stay quiet).
            try:
                ev_row = dict(ad)
                ev_row["query"] = query
                ev_row["product_key"] = pkey
                ev_row["market"] = market
                event, detail = None, {}
                incoming_active = bool(ad.get("is_active", True))
                was_active = bool(existing.get("is_active")) if existing else None

                def _days_ago(value):
                    d = _to_algeria_date(value or "")
                    return max(0, (algeria_today() - d).days) if d else None

                if is_new:
                    event = "launched"
                    detail = {"start_date": start_date, "detected_at": now}
                    # A new ad for a product whose older ads are all stopped is
                    # a relaunch, not just another creative.
                    if pkey:
                        # execute() then fetchone(): psycopg2's execute returns
                        # None, so chaining them only worked on SQLite and every
                        # launch on PostgreSQL was silently lost.
                        cur.execute(
                            f"SELECT ad_id, COALESCE(stopped_at, last_seen_active) AS stopped "
                            f"FROM meta_ads WHERE product_key={p} AND ad_id<>{p} AND is_active=0 "
                            f"ORDER BY COALESCE(stopped_at, last_seen_active) DESC LIMIT 1",
                            (pkey, ad_id))
                        prev = cur.fetchone()
                        cur.execute(
                            f"SELECT COUNT(*) AS c FROM meta_ads WHERE product_key={p} "
                            f"AND ad_id<>{p} AND is_active=1", (pkey, ad_id))
                        act = cur.fetchone()
                        if prev and int(act[0] or 0) == 0:
                            detail.update({
                                "relaunch_of": str(prev[0]),
                                "previous_stopped_at": prev[1] or "",
                                "downtime_days": _days_ago(prev[1]),
                            })
                elif was_active is not None and was_active != incoming_active:
                    if incoming_active:
                        event = "resumed"
                        detail = {
                            "previous_stopped_at": existing.get("stopped_at") or "",
                            "downtime_days": _days_ago(
                                existing.get("stopped_at") or existing.get("last_seen_active")),
                            "days_active_before": int(existing.get("days_active") or 0),
                        }
                    else:
                        event = "stopped"
                        detail = {
                            "days_active": int(existing.get("days_active") or days_active),
                            "last_seen_active": existing.get("last_seen_active") or "",
                        }
                if event:
                    cur.execute(
                        f"INSERT INTO ad_events ({', '.join(self._EVENT_COLS)}) "
                        f"VALUES ({', '.join([p] * len(self._EVENT_COLS))})",
                        self._event_values(ad_id, event, now, detail, ev_row))
            except Exception as ev_err:  # noqa: BLE001
                logger.warning("ad event log failed for %s: %s", ad_id, ev_err)
            # Product strength for every ad of this product (and the old group
            # if the ad moved). Persisted so the winning preset can filter SQL.
            try:
                score, _ = self._group_hunter_score(cur, pkey)
                cur.execute(f"UPDATE meta_ads SET hunter_score={p} WHERE product_key={p}",
                            (score, pkey))
                if old_pkey and old_pkey != pkey:
                    old_score, _ = self._group_hunter_score(cur, old_pkey)
                    cur.execute(f"UPDATE meta_ads SET hunter_score={p} WHERE product_key={p}",
                                (old_score, old_pkey))
            except Exception as score_err:  # noqa: BLE001
                logger.debug("hunter score failed: %s", score_err)
            conn.commit()
            self.mark_groups_dirty(pkey, old_pkey)
            return is_new
        except Exception as exc:
            logger.error("save_ad failed: %s", exc)
            return False
        finally:
            conn.close()

    def ad_exists(self, ad_id: str) -> bool:
        return self._query_one(f"SELECT 1 AS x FROM meta_ads WHERE ad_id={self._ph()}", (str(ad_id),)) is not None

    # ── persisted Hunter Score (product strength) ─────────────────────────
    def _group_hunter_score(self, cur, product_key: str) -> tuple[int, int]:
        """Score one product group using the same rules as ``scoring.hunter``.

        Returns ``(score, ads_count)``; ``(0, 0)`` when the group is empty."""
        if not product_key:
            return 0, 0
        p = self._ph()
        cur.execute(
            f"SELECT COUNT(*) AS c, SUM(is_active) AS active, COUNT(DISTINCT body) AS texts, "
            f"MIN(start_date) AS first_launch, MAX(collected_at) AS last_collected "
            f"FROM meta_ads WHERE product_key={p}", (product_key,))
        row = cur.fetchone()
        if not row:
            return 0, 0
        count = int(row[0] or 0)
        if count <= 0:
            return 0, 0
        cur.execute(
            f"SELECT DISTINCT ak.keyword FROM ad_keywords ak "
            f"JOIN meta_ads m ON m.ad_id = ak.ad_id WHERE m.product_key={p}", (product_key,))
        keywords = [str(r[0]) for r in cur.fetchall() if r and r[0]]
        if scoring.hunter_version() == 2:
            return self._group_hunter_v2(cur, product_key, row, keywords), count
        result = scoring.hunter({
            "group": {
                "count": count,
                "active": int(row[1] or 0),
                "texts": int(row[2] or 0),
                "first_launch": row[3] or "",
                "last_collected": row[4] or "",
            },
            "keywords": keywords,
        })
        return int(result["score"]), count

    def _group_hunter_v2(self, cur, product_key: str, row, keywords: list[str]) -> int:
        """Hunter v2 for one product: adds the lifecycle counters to ``row``
        (count, active, texts, first_launch, last_collected)."""
        import lifecycle
        p = self._ph()
        today = algeria_today()
        d7 = (today - timedelta(days=7)).isoformat()
        d_back = (today - timedelta(days=lifecycle.COMEBACK_WINDOW + 1)).isoformat()
        cur.execute(
            f"SELECT MAX(start_date), MAX(days_active), MAX(stopped_at), "
            f"SUM(CASE WHEN start_date >= {p} THEN 1 ELSE 0 END), "
            f"SUM(CASE WHEN is_active = 0 AND stopped_at >= {p} THEN 1 ELSE 0 END) "
            f"FROM meta_ads WHERE product_key={p}", (d7, d7, product_key))
        extra = cur.fetchone() or (None,) * 5
        group = {
            "count": int(row[0] or 0), "active": int(row[1] or 0), "texts": int(row[2] or 0),
            "first_launch": row[3] or "", "last_launch": extra[0] or "",
            "max_days": int(extra[1] or 0), "last_stop": extra[2] or "",
            "new_7d": int(extra[3] or 0), "stopped_7d": int(extra[4] or 0),
            "comeback_at": "", "comeback_days": 0, "keywords": keywords,
        }
        cur.execute(
            f"SELECT event, event_at, detail FROM ad_events WHERE product_key={p} "
            f"AND market = 'dz' AND event IN ('launched', 'resumed') AND event_at >= {p}",
            (product_key, d_back))
        for ev in cur.fetchall():
            _apply_comeback(group, {"event": ev[0], "event_at": ev[1], "detail": ev[2]})
        return int(scoring.hunter_v2(group, today)["score"])

    @_changes_ads
    def backfill_hunter_scores(self, force: bool = False, batch: int = 500) -> int:
        """(Re)compute ``meta_ads.hunter_score`` for every product group.

        Ads scored before the column existed are picked up automatically; with
        ``force=True`` every score is recomputed. Returns the number of ads
        written."""
        if force:
            self._execute("UPDATE meta_ads SET hunter_score = NULL")
        p = self._ph()
        total = 0
        while True:
            rows = self._query(
                f"SELECT DISTINCT product_key FROM meta_ads "
                f"WHERE hunter_score IS NULL AND product_key IS NOT NULL AND product_key <> '' "
                f"LIMIT {int(batch)}")
            if not rows:
                break
            keys = [str(r["product_key"]) for r in rows]
            conn = self._connect()
            try:
                cur = conn.cursor()
                for key in keys:
                    score, count = self._group_hunter_score(cur, key)
                    cur.execute(f"UPDATE meta_ads SET hunter_score={p} WHERE product_key={p}",
                                (score, key))
                    total += count
                conn.commit()
            finally:
                conn.close()
            if len(keys) < batch:
                break
        # Ads with no product key cannot be grouped; score them on their own.
        while True:
            rows = self._query(
                "SELECT * FROM meta_ads WHERE hunter_score IS NULL "
                "AND (product_key IS NULL OR product_key = '') LIMIT 500")
            if not rows:
                break
            rows = self.attach_keywords(rows)
            updates = []
            for r in rows:
                try:
                    updates.append((int(scoring.hunter(r).get("score", 0)), r["ad_id"]))
                except Exception:  # noqa: BLE001
                    updates.append((0, r["ad_id"]))
            conn = self._connect()
            try:
                cur = conn.cursor()
                cur.executemany(f"UPDATE meta_ads SET hunter_score={p} WHERE ad_id={p}", updates)
                conn.commit()
            finally:
                conn.close()
            total += len(updates)
        return total

    # ── CTA allow-list (which call-to-action buttons are shown) ───────────
    DEFAULT_CTA_ALLOWLIST = ("SHOP_NOW", "BUY_NOW", "ORDER_NOW", "GET_OFFER", "MESSAGE_PAGE",
                             "WHATSAPP_MESSAGE", "GET_DETAILS", "LEARN_MORE")
    _cta_cache: tuple = (0.0, None)

    def cta_allowlist(self) -> list[str]:
        """CTAs an ad must have to be shown ([] = filter off). Cached briefly:
        it is read on every ads query."""
        import time as _t
        ts, val = self._cta_cache
        if val is not None and _t.monotonic() - ts < 10:
            return val
        st = {r["key"]: r["value"] for r in self._query(
            "SELECT key, value FROM settings WHERE key IN ('cta_filter_enabled', 'cta_allowlist')")}
        if st.get("cta_filter_enabled", "true").lower() not in ("1", "true", "yes", "on"):
            val = []
        else:
            raw = st.get("cta_allowlist")
            items = raw.split(",") if raw is not None else list(self.DEFAULT_CTA_ALLOWLIST)
            val = sorted({x.strip().upper() for x in items if x.strip()})
        self._cta_cache = (_t.monotonic(), val)
        return val

    def _cta_clause(self) -> tuple[str, list]:
        allow = self.cta_allowlist()
        if not allow:
            return "", []
        return f"UPPER(COALESCE(cta_text, '')) IN ({', '.join([self._ph()] * len(allow))})", list(allow)

    @staticmethod
    def _platform_expr() -> str:
        """The store platform of an ad, as the platform filter sees it: the one
        from its link when known, else the one read from the store's page
        (pixel_scans), else what the ad row holds. Unqualified column names:
        same convention as the rest of the filter."""
        return ("COALESCE(NULLIF(platform, 'Custom Domain'), "
                "NULLIF((SELECT ps.platform FROM pixel_scans ps WHERE ps.domain = store_domain), ''), "
                "platform)")

    def _build_ads_filter(self, search: str = "", stores_only: bool = False,
                           query: str = "", store_domain: str = "",
                           page_id: str = "", preset: str = "", active_only: bool = False,
                           start_date_min: str = "", start_date_max: str = "",
                           min_days_active: int = 0, target_id: Optional[int] = None,
                           user_id: Optional[int] = None,
                           min_product_ads: int = 0,
                           keywords: Optional[list[str]] = None,
                           niches: Optional[list[str]] = None,
                           market: str = "dz", price_min: int = 0, price_max: int = 0,
                           price_state: str = "", found_via: str = "", pixel_network: bool = False,
                           platform: str = "", states: Optional[list[str]] = None,
                           country: str = "", dz_presence: str = "",
                           profile: Optional[dict] = None,
                           found_job_id: Optional[int] = None) -> tuple[str, list]:
        p = self._ph()
        where = []
        params: list = []
        if found_job_id is not None:
            where.append(f"found_job_id = {p}")
            params.append(int(found_job_id))

        if found_via:
            where.append(f"found_via = {p}")
            params.append(found_via)
        if platform:
            where.append(f"{self._platform_expr()} = {p}")
            params.append(platform)

        if states:
            # Product lifecycle state (lifecycle.py), kept in the product summary.
            ss = [str(x).strip() for x in states if str(x).strip()]
            if "restock" in ss:
                # Not a state but a sign: tested, stopped, imported, relaunched.
                ss = [x for x in ss if x != "restock"]
                where.append("product_key IN (SELECT product_key FROM product_groups "
                             "WHERE restock_at IS NOT NULL AND restock_at <> '')")
            if ss:
                table = ("global_product_states" if str(market or "").lower() == "global"
                         else "product_groups")
                where.append(f"product_key IN (SELECT product_key FROM {table} "
                             f"WHERE state IN ({', '.join([p] * len(ss))}))")
                params.extend(ss)

        if profile:
            # Smart search: what the product is (product_profile.py).
            conds, args = [], []
            for col, key in (("ptype", "ptypes"), ("behavior", "behaviors"), ("season", "seasons")):
                vals = [str(v) for v in (profile.get(key) or []) if str(v)]
                if vals:
                    conds.append(f"{col} IN ({', '.join([p] * len(vals))})")
                    args.extend(vals)
            if conds:
                where.append("product_key IN (SELECT product_key FROM product_profiles WHERE "
                             + " AND ".join(conds) + ")")
                params.extend(args)
            ex = [str(v) for v in (profile.get("exclude_niches") or []) if str(v)]
            if ex:
                where.append(
                    f"ad_id NOT IN (SELECT an.ad_id FROM ad_niches an JOIN niches n ON n.id = an.niche_id "
                    f"WHERE n.slug IN ({', '.join([p] * len(ex))}) AND an.confidence >= 40)")
                params.extend(ex)

        if dz_presence in self._DZ_PRESENCE:
            # Foreign products by how present they already are in Algeria.
            where.append(f"product_key IN (SELECT product_key FROM global_dz_match "
                         f"WHERE counted_at IS NOT NULL AND {self._DZ_PRESENCE[dz_presence]})")

        if country:
            # Country the ad was collected for (foreign market keyword scans).
            where.append(f"country = {p}")
            params.append(str(country).strip().upper())

        if pixel_network:
            # Stores sharing a Facebook / TikTok pixel with another store
            # (platform pixels, on more than PLATFORM_MAX stores, left out).
            where.append(f"store_domain IN ({self._PIXEL_NETWORK_SQL})")

        # 'dz' is the default Arabic bank; 'global' is the foreign side tab.
        market = str(market or "dz").strip().lower()
        if market == "dz":
            where.append("(market IS NULL OR market = 'dz')")
        elif market != "all":
            where.append(f"market = {p}")
            params.append(market)

        # Only ads whose CTA is on the allow-list are ever listed/counted.
        # The foreign market keeps every CTA and language.
        cta_sql, cta_params = ("", []) if market == "global" else self._cta_clause()
        if cta_sql:
            where.append(cta_sql)
            params.extend(cta_params)

        if user_id is not None:
            where.append(self._user_scope_sql())
            params.extend(self._user_scope_params(user_id))

        if stores_only:
            where.append("store_domain != '' AND store_domain IS NOT NULL")
        if page_id and store_domain:
            # Quick filter "page + store": everything of this advertiser.
            where.append(f"(page_id = {p} OR store_domain = {p} OR query IN ({p}, {p}))")
            params.extend([page_id, store_domain, page_id, store_domain])
        elif page_id:
            where.append(f"(page_id = {p} OR query = {p})")
            params.extend([page_id, page_id])
        elif store_domain and "," in store_domain:
            # A pixel network: several stores of one advertiser.
            doms = [d.strip() for d in store_domain.split(",") if d.strip()][:80]
            where.append(f"store_domain IN ({', '.join([p] * len(doms))})")
            params.extend(doms)
        elif store_domain:
            where.append(f"(store_domain = {p} OR query = {p})")
            params.extend([store_domain, store_domain])
        elif query:
            where.append(f"query = {p}")
            params.append(query)

        if keywords:
            ks = [str(k).strip() for k in keywords if str(k).strip()]
            if ks:
                in_list = ", ".join([p] * len(ks))
                where.append(f"ad_id IN (SELECT ad_id FROM ad_keywords WHERE keyword IN ({in_list}))")
                params.extend(ks)

        if niches:
            ns = [str(n).strip() for n in niches if str(n).strip()]
            if ns:
                in_list = ", ".join([p] * len(ns))
                where.append(
                    f"ad_id IN (SELECT an.ad_id FROM ad_niches an "
                    f"JOIN niches n ON n.id = an.niche_id "
                    f"WHERE n.slug IN ({in_list}) AND an.confidence >= 40)")
                params.extend(ns)

        if target_id is not None and not (page_id or store_domain or query):
            where.append(f"target_id = {p}")
            params.append(target_id)
        if active_only or preset == "active":
            where.append("is_active = 1")
        elif preset == "stopped":
            where.append("is_active = 0")
        elif preset == "winning":
            # Persisted product strength, computed on save and backfilled.
            where.append(f"COALESCE(hunter_score, 0) >= {scoring.WINNING_THRESHOLD}")
        elif preset == "new_launches":
            where.append("days_active <= 3 AND is_active = 1")

        if min_days_active > 0:
            where.append(f"days_active >= {p}")
            params.append(min_days_active)

        if start_date_min:
            where.append(f"start_date >= {p}")
            params.append(start_date_min)
        if start_date_max:
            where.append(f"start_date <= {p}")
            params.append(start_date_max)

        if price_min or price_max or price_state in ("has", "none"):
            cond, args = ["price IS NOT NULL"], []
            if price_min and price_state != "none":
                cond.append(f"price >= {p}")
                args.append(int(price_min))
            if price_max and price_state != "none":
                cond.append(f"price <= {p}")
                args.append(int(price_max))
            exists = ("EXISTS (SELECT 1 FROM product_prices pp WHERE pp.product_key = meta_ads.product_key "
                      "AND " + " AND ".join(cond) + ")")
            where.append(("NOT " if price_state == "none" else "") + exists)
            params.extend(args)

        if search:
            like = "%" + search + "%"
            where.append(f"(body LIKE {p} OR page_name LIKE {p} OR store_domain LIKE {p})")
            params.extend([like, like, like])

        # Products (same advertiser + same product) with at least N ads that
        # match all the filters above.
        if min_product_ads and int(min_product_ads) > 1:
            base = ("WHERE " + " AND ".join(where)) if where else ""
            where.append(f"product_key IN (SELECT product_key FROM meta_ads {base} "
                         f"GROUP BY product_key HAVING COUNT(*) >= {p})")
            params = params + params + [int(min_product_ads)]

        clause = ("WHERE " + " AND ".join(where)) if where else ""
        return clause, params

    def get_ads(self, limit: int = 100, offset: int = 0, search: str = "",
                stores_only: bool = False, query: str = "", store_domain: str = "",
                page_id: str = "", preset: str = "", active_only: bool = False,
                start_date_min: str = "", start_date_max: str = "",
                min_days_active: int = 0, sort_by: str = "collected_at",
                target_id: Optional[int] = None, user_id: Optional[int] = None,
                min_product_ads: int = 0,
                keywords: Optional[list[str]] = None,
                niches: Optional[list[str]] = None,
                market: str = "dz", price_min: int = 0, price_max: int = 0,
                price_state: str = "", found_via: str = "", pixel_network: bool = False,
                platform: str = "", states: Optional[list[str]] = None,
                country: str = "", dz_presence: str = "",
                profile: Optional[dict] = None,
                found_job_id: Optional[int] = None) -> list[dict]:
        p = self._ph()
        clause, params = self._build_ads_filter(
            search=search, stores_only=stores_only, query=query,
            store_domain=store_domain, page_id=page_id, preset=preset,
            active_only=active_only, start_date_min=start_date_min,
            start_date_max=start_date_max, min_days_active=min_days_active,
            target_id=target_id, user_id=user_id, min_product_ads=min_product_ads,
            keywords=keywords, niches=niches, market=market,
            price_min=price_min, price_max=price_max, price_state=price_state,
            found_via=found_via, pixel_network=pixel_network, platform=platform,
            states=states, country=country, dz_presence=dz_presence, profile=profile,
            found_job_id=found_job_id,
        )

        order_map = {
            "longest_running": "days_active DESC, is_active DESC",
            "newest_launch": "start_date DESC",
            "most_collated": "collation_count DESC",
            "collected_at": "collected_at DESC",
            "biggest_page": "COALESCE(es.ent_ads, -1) DESC, collected_at DESC",
            "hunter": "COALESCE(hunter_score, 0) DESC, collected_at DESC",
            "price_desc": self._price_order("meta_ads", desc=True),
            "price_asc": self._price_order("meta_ads", desc=False),
        }
        order_clause = order_map.get(sort_by, "collected_at DESC")
        join = self._PAGE_STATS_JOIN if sort_by == "biggest_page" else ""

        sql = f"SELECT meta_ads.* FROM meta_ads {join} {clause} ORDER BY {order_clause} LIMIT {p} OFFSET {p}"
        params.extend([limit, offset])
        rows = self._query(sql, tuple(params))
        for r in rows:
            try:
                r["publisher_platforms"] = json.loads(r.get("publisher_platforms") or "[]")
            except Exception:
                r["publisher_platforms"] = []
        return self.attach_niches(self.attach_keywords(rows))

    def attach_keywords(self, rows: list[dict]) -> list[dict]:
        """Attach ``keywords`` (all scrape keywords that found each ad) to rows.

        Falls back to the legacy ``meta_ads.query`` column when an ad predates
        the ``ad_keywords`` table."""
        if not rows:
            return rows
        p = self._ph()
        ids = [str(r.get("ad_id") or "") for r in rows if r.get("ad_id")]
        mapping: dict[str, list[str]] = {}
        for i in range(0, len(ids), 400):
            chunk = ids[i:i + 400]
            in_list = ", ".join([p] * len(chunk))
            for r in self._query(
                    f"SELECT ad_id, keyword FROM ad_keywords WHERE ad_id IN ({in_list}) "
                    f"ORDER BY keyword", tuple(chunk)):
                mapping.setdefault(str(r["ad_id"]), []).append(str(r["keyword"]))
        for r in rows:
            ks = mapping.get(str(r.get("ad_id") or ""), [])
            if not ks and (r.get("query") or "").strip():
                ks = [str(r["query"]).strip()]
            r["keywords"] = ks
        return rows

    # ── big-marketplace blocklist (purged permanently) ────────────────────
    def _load_blocked_domains(self) -> None:
        """Extra blocked domains from Settings (comma/newline separated)."""
        extra = ""
        try:
            extra = (self.get_settings().get("blocked_domains") or "")
        except Exception:
            extra = ""
        text = str(extra).replace(";", ",").replace("\n", ",")
        self._blocked_domains = [x.strip().lower() for x in text.split(",") if x.strip()]

    def is_blocked_domain(self, domain: str) -> bool:
        return is_big_marketplace(domain, self._blocked_domains)

    _arabic_cache: tuple = (0.0, None)

    def arabic_only(self) -> bool:
        """Keep only Arabic ads (setting arabic_only, on by default). Cached briefly."""
        import time as _t
        ts, val = self._arabic_cache
        if val is not None and _t.monotonic() - ts < 10:
            return val
        row = self._query_one("SELECT value FROM settings WHERE key = 'arabic_only'")
        val = str((row or {}).get("value") or "true").lower() in ("1", "true", "yes", "on")
        self._arabic_cache = (_t.monotonic(), val)
        return val

    def is_unwanted_ad(self, ad: dict) -> bool:
        """Drama apps, foreign sites, non-Arabic ads and ads whose CTA would
        be hidden anyway are never stored.

        The foreign-market side tab keeps every language/CTA/foreign TLD; only
        the big-marketplace blocklist still applies (checked in save_ad)."""
        if str(ad.get("market") or "dz").lower() == "global":
            return False
        cta = (ad.get("cta_text") or "").strip().upper()
        if junk_reason(ad.get("store_domain") or "", cta, ad.get("body") or ""):
            return True
        if self.arabic_only() and is_non_arabic(ad.get("body") or ""):
            return True
        allow = self.cta_allowlist()
        return bool(allow) and cta not in allow

    @_changes_ads
    def purge_blocked_ads(self) -> int:
        """Permanently delete ads of big marketplaces (and their tags/links)."""
        domains = [d for d in (list(BIG_MARKETPLACES) + list(self._blocked_domains))
                   if str(d).strip()]
        p = self._ph()
        conds, params = [], []
        for raw in domains:
            b = str(raw).strip().lower().lstrip(".")
            if not b:
                continue
            if b.endswith("."):
                base = b[:-1]
                conds.append(f"(store_domain = {p} OR store_domain LIKE {p} OR store_domain LIKE {p})")
                params.extend([base, b + "%", "%." + b])
            else:
                conds.append(f"(store_domain = {p} OR store_domain LIKE {p})")
                params.extend([b, "%." + b])
        if not conds:
            return 0
        rows = self._query(f"SELECT ad_id FROM meta_ads WHERE {' OR '.join(conds)}", tuple(params))
        return self._delete_ads([str(r["ad_id"]) for r in rows])

    @_changes_ads
    def purge_junk_ads(self) -> int:
        """Permanently delete drama-app and foreign-site ads (see junk_reason)."""
        p = self._ph()
        conds = " OR ".join([f"LOWER(store_domain) LIKE {p}"] * len(JUNK_LIKE_PATTERNS))
        rows = self._query(
            f"SELECT ad_id, store_domain, cta_text, body FROM meta_ads "
            f"WHERE (market IS NULL OR market = 'dz') AND ({conds})",
            tuple(JUNK_LIKE_PATTERNS))
        return self._delete_ads([str(r["ad_id"]) for r in rows
                                 if junk_reason(r["store_domain"], r.get("cta_text") or "", r.get("body") or "")])

    def purge_non_arabic_ads(self) -> int:
        """Permanently delete ads written in Latin script (see is_non_arabic)."""
        if not self.arabic_only():
            return 0
        rows = self._query("SELECT ad_id, body FROM meta_ads WHERE (market IS NULL OR market = 'dz')")
        return self._delete_ads([str(r["ad_id"]) for r in rows if is_non_arabic(r.get("body") or "")])

    @_changes_ads
    def _delete_ads(self, ids: list[str]) -> int:
        p = self._ph()
        if not ids:
            return 0
        for i in range(0, len(ids), 400):
            chunk = ids[i:i + 400]
            in_list = ", ".join([p] * len(chunk))
            for table in ("ad_keywords", "ad_niches", "ad_events", "user_ads"):
                try:
                    self._execute(f"DELETE FROM {table} WHERE ad_id IN ({in_list})", tuple(chunk))
                except Exception:
                    pass
            self._execute(f"DELETE FROM meta_ads WHERE ad_id IN ({in_list})", tuple(chunk))
        return len(ids)

    # ── niche classification (multi-label, rules-based) ───────────────────
    def _load_niches(self) -> None:
        rows = self._query(
            "SELECT id, slug, name_ar, name_fr, keywords, negatives FROM niches WHERE enabled = 1")
        cache = []
        for r in rows:
            try:
                kws = [(x.get("k"), int(x.get("w") or 1)) for x in json.loads(r.get("keywords") or "[]")]
            except Exception:
                kws = []
            try:
                negs = json.loads(r.get("negatives") or "[]")
            except Exception:
                negs = []
            cache.append({
                "id": r["id"], "slug": r["slug"], "name_ar": r.get("name_ar") or "",
                "name_fr": r.get("name_fr") or "", "keywords": kws, "negatives": negs,
            })
        self._niches_cache = cache

    def _classify_results(self, ad: dict) -> list[dict]:
        if not self._niches_cache:
            return []
        return niche_defs.classify(
            ad.get("body") or "", ad.get("page_name") or "",
            ad.get("store_domain") or "", niches=self._niches_cache)

    def _save_niche_rows(self, cur, ad_id: str, results: list[dict], now: str) -> None:
        p = self._ph()
        # A niche chosen by the AI classifier or by hand wins over the keyword
        # rules: a re-scan must not overwrite it.
        cur.execute(f"SELECT 1 FROM ad_niches WHERE ad_id = {p} AND method IN ('llm', 'manual') LIMIT 1",
                    (ad_id,))
        if cur.fetchone():
            cur.execute(f"UPDATE meta_ads SET niche_checked_at = {p} WHERE ad_id = {p}", (now, ad_id))
            return
        by_slug = {n["slug"]: n["id"] for n in self._niches_cache}
        cur.execute(f"DELETE FROM ad_niches WHERE ad_id = {p} AND method = 'rules'", (ad_id,))
        for r in results:
            nid = by_slug.get(r["slug"])
            if not nid:
                continue
            if self.is_postgres:
                cur.execute(
                    f"INSERT INTO ad_niches (ad_id, niche_id, score, confidence, method, updated_at) "
                    f"VALUES ({p},{p},{p},{p},'rules',{p}) "
                    f"ON CONFLICT (ad_id, niche_id, method) DO UPDATE SET "
                    f"score = EXCLUDED.score, confidence = EXCLUDED.confidence, "
                    f"updated_at = EXCLUDED.updated_at",
                    (ad_id, nid, r["score"], r["confidence"], now))
            else:
                cur.execute(
                    f"INSERT OR REPLACE INTO ad_niches "
                    f"(ad_id, niche_id, score, confidence, method, updated_at) "
                    f"VALUES ({p},{p},{p},{p},'rules',{p})",
                    (ad_id, nid, r["score"], r["confidence"], now))
        primary = results[0]["slug"] if results else ""
        cur.execute(f"UPDATE meta_ads SET primary_niche = {p}, niche_checked_at = {p} "
                    f"WHERE ad_id = {p}", (primary, now, ad_id))

    def attach_niches(self, rows: list[dict]) -> list[dict]:
        """Attach ``niches`` (slug, name, confidence, method) to ad rows."""
        if not rows:
            return rows
        p = self._ph()
        ids = [str(r.get("ad_id") or "") for r in rows if r.get("ad_id")]
        mapping: dict[str, list[dict]] = {}
        for i in range(0, len(ids), 400):
            chunk = ids[i:i + 400]
            in_list = ", ".join([p] * len(chunk))
            for r in self._query(
                    f"SELECT an.ad_id, n.slug, n.name_ar, an.confidence, an.method "
                    f"FROM ad_niches an JOIN niches n ON n.id = an.niche_id "
                    f"WHERE an.ad_id IN ({in_list}) AND an.confidence >= 40 "
                    f"ORDER BY an.confidence DESC, n.slug", tuple(chunk)):
                mapping.setdefault(str(r["ad_id"]), []).append({
                    "slug": r["slug"], "name_ar": r.get("name_ar") or "",
                    "confidence": int(r["confidence"] or 0), "method": r["method"],
                })
        for r in rows:
            items = mapping.get(str(r.get("ad_id") or ""), [])
            r["niches"] = items
            r["primary_niche"] = items[0]["slug"] if items else (r.get("primary_niche") or "")
        return rows

    # ── AI niche classification (per product, see niche_ai.py) ─────────────
    def niche_list(self) -> list[dict]:
        if not self._niches_cache:
            self._load_niches()
        return list(self._niches_cache)

    def _niche_ai_where(self, since: str) -> tuple[str, list]:
        p = self._ph()
        where = ["(market IS NULL OR market = 'dz')", "niche_ai_at IS NULL",
                 "COALESCE(product_key, '') <> ''"]
        params: list = []
        if since:
            where.append(f"first_seen >= {p}")
            params.append(since)
        return " AND ".join(where), params

    def niche_ai_pending(self, limit: int = 25, since: str = "") -> list[dict]:
        """Products (same advertiser + same product) with ads the AI has not
        classified yet, active and newest first. ``since`` limits it to ads
        first seen after that time (new scrapes only)."""
        where, params = self._niche_ai_where(since)
        return self._query(
            f"SELECT product_key, COUNT(*) AS ads FROM meta_ads WHERE {where} "
            f"GROUP BY product_key ORDER BY MAX(is_active) DESC, MAX(collected_at) DESC "
            f"LIMIT {int(limit)}", tuple(params))

    def niche_ai_pending_count(self, since: str = "") -> int:
        where, params = self._niche_ai_where(since)
        row = self._query_one(f"SELECT COUNT(DISTINCT product_key) AS n FROM meta_ads WHERE {where}",
                              tuple(params))
        return int((row or {}).get("n") or 0)

    def niche_ai_test_products(self, limit: int = 10) -> list[str]:
        """Recent product keys that have ad text (for a dry-run model test)."""
        rows = self._query(
            "SELECT product_key FROM meta_ads WHERE (market IS NULL OR market = 'dz') "
            "AND COALESCE(product_key, '') <> '' AND COALESCE(body, '') <> '' "
            f"GROUP BY product_key ORDER BY MAX(collected_at) DESC LIMIT {int(limit)}")
        return [r["product_key"] for r in rows]

    def profile_pending(self, limit: int = 15) -> list[str]:
        """Products without a profile, strongest first: restock, strong
        states, then the rest by activity and strength."""
        import product_profile
        rows = self._query(
            "SELECT pg.product_key FROM product_groups pg "
            "LEFT JOIN product_profiles pp ON pp.product_key = pg.product_key "
            f"WHERE (pp.product_key IS NULL OR (pp.ptype IS NULL AND pp.tries < {product_profile.MAX_TRIES})) "
            "ORDER BY CASE WHEN COALESCE(pg.restock_at, '') <> '' THEN 0 "
            "WHEN pg.state IN ('comeback', 'scaling', 'winner') THEN 1 "
            "WHEN pg.state IN ('passed', 'paused', 'steady') THEN 2 ELSE 3 END, "
            f"pg.active DESC, pg.hunter DESC LIMIT {int(limit)}")
        return [r["product_key"] for r in rows]

    def save_profile(self, product_key: str, prof: Optional[dict], model: str = "") -> None:
        """Store a profile; ``None`` counts a failed try (given up after
        MAX_TRIES). A price read from the ad fills product_prices when empty."""
        p = self._ph()
        now = _now()
        if prof:
            self._execute(
                f"INSERT INTO product_profiles (product_key, ptype, problem, behavior, season, ad_price, "
                f"model, tries, profiled_at) VALUES ({p},{p},{p},{p},{p},{p},{p},0,{p}) "
                f"ON CONFLICT (product_key) DO UPDATE SET ptype = excluded.ptype, problem = excluded.problem, "
                f"behavior = excluded.behavior, season = excluded.season, ad_price = excluded.ad_price, "
                f"model = excluded.model, profiled_at = excluded.profiled_at",
                (product_key, prof["ptype"], prof.get("problem") or "", prof["behavior"],
                 prof.get("season") or "", int(prof.get("price") or 0) or None, model, now))
            if prof.get("price"):
                self._execute(
                    f"INSERT INTO product_prices (product_key, host, price, source, how, status, checked_at) "
                    f"VALUES ({p}, '', {p}, 'ad_text', 'ai', 'ok', {p}) ON CONFLICT (product_key) DO NOTHING",
                    (product_key, int(prof["price"]), now))
        else:
            self._execute(
                f"INSERT INTO product_profiles (product_key, tries, profiled_at) VALUES ({p}, 1, {p}) "
                f"ON CONFLICT (product_key) DO UPDATE SET tries = product_profiles.tries + 1, "
                f"profiled_at = excluded.profiled_at",
                (product_key, now))

    def profile_stats(self) -> dict:
        row = self._query_one(
            "SELECT (SELECT COUNT(*) FROM product_groups) AS products, "
            "(SELECT COUNT(*) FROM product_profiles WHERE ptype IS NOT NULL) AS profiled, "
            "(SELECT COUNT(*) FROM product_profiles WHERE ptype = 'problem') AS problem")
        return dict(row or {})

    def niche_ai_sample(self, product_key: str) -> Optional[dict]:
        """The product's richest ad text, for the classifier."""
        p = self._ph()
        rows = self._query(
            f"SELECT ad_id, page_name, store_domain, link_url, body FROM meta_ads "
            f"WHERE product_key = {p} ORDER BY LENGTH(COALESCE(body, '')) DESC LIMIT 3",
            (product_key,))
        if not rows:
            return None
        best = dict(rows[0])
        best["other_texts"] = [r["body"] for r in rows[1:]
                               if r.get("body") and r["body"] != best.get("body")][:1]
        return best

    def niche_ai_known(self, product_key: str) -> list[dict]:
        """AI niches already given to another ad of this product (reused for free)."""
        p = self._ph()
        return self._query(
            f"SELECT n.slug, MAX(an.confidence) AS confidence FROM ad_niches an "
            f"JOIN niches n ON n.id = an.niche_id JOIN meta_ads m ON m.ad_id = an.ad_id "
            f"WHERE m.product_key = {p} AND an.method = 'llm' GROUP BY n.slug "
            f"ORDER BY MAX(an.confidence) DESC", (product_key,))

    @_invalidates_cache
    def save_niche_ai(self, product_key: str, results: list[dict]) -> int:
        """Give every not-yet-classified ad of the product the AI niches
        (``results`` = [{"slug", "confidence"}], best first; empty = none fits).
        Keyword-rule niches of those ads are dropped. Returns the ads updated."""
        if not self._niches_cache:
            self._load_niches()
        by_slug = {n["slug"]: n["id"] for n in self._niches_cache}
        results = [r for r in results if r.get("slug") in by_slug][:2]
        p = self._ph()
        now = _now()
        conn = self._connect()
        try:
            cur = conn.cursor()
            cur.execute(f"SELECT ad_id FROM meta_ads WHERE product_key = {p} AND niche_ai_at IS NULL",
                        (product_key,))
            ad_ids = [r[0] for r in cur.fetchall()]
            for aid in ad_ids:
                cur.execute(f"DELETE FROM ad_niches WHERE ad_id = {p} AND method IN ('rules', 'llm')", (aid,))
                for r in results:
                    conf = int(max(40, min(100, int(r.get("confidence") or 80))))
                    cur.execute(f"INSERT INTO ad_niches (ad_id, niche_id, score, confidence, method, updated_at) "
                                f"VALUES ({p},{p},{p},{p},'llm',{p})", (aid, by_slug[r["slug"]], conf, conf, now))
                cur.execute(f"SELECT n.slug FROM ad_niches an JOIN niches n ON n.id = an.niche_id "
                            f"WHERE an.ad_id = {p} AND an.method = 'manual' LIMIT 1", (aid,))
                manual = cur.fetchone()
                primary = manual[0] if manual else (results[0]["slug"] if results else "")
                cur.execute(f"UPDATE meta_ads SET primary_niche = {p}, niche_ai_at = {p}, "
                            f"niche_checked_at = {p} WHERE ad_id = {p}", (primary, now, now, aid))
            conn.commit()
            return len(ad_ids)
        finally:
            conn.close()

    def niche_ai_skip(self, product_key: str) -> None:
        """Stop asking the AI about this product: it keeps its keyword-rule niches."""
        p = self._ph()
        self._execute(f"UPDATE meta_ads SET niche_ai_at = {p} WHERE product_key = {p} AND niche_ai_at IS NULL",
                      (_now(), product_key))

    def niche_counts(self, user_id: Optional[int] = None) -> list[dict]:
        p = self._ph()
        clause, params = self._build_ads_filter(user_id=user_id)
        sub = f"SELECT ad_id FROM meta_ads {clause}"
        return self._cached(("niche_counts", user_id), lambda: self._query(
            f"SELECT n.slug, n.name_ar, COUNT(DISTINCT an.ad_id) AS total_ads "
            f"FROM ad_niches an JOIN niches n ON n.id = an.niche_id "
            f"WHERE an.confidence >= 40 AND an.ad_id IN ({sub}) "
            f"GROUP BY n.slug, n.name_ar ORDER BY total_ads DESC", tuple(params)))

    def classify_pending(self, limit: int = 500) -> int:
        """Classify ads that were never classified (backfill + new scrapes)."""
        if not self._niches_cache:
            self._load_niches()
        if not self._niches_cache:
            return 0
        rows = self._query(
            "SELECT ad_id, body, page_name, store_domain FROM meta_ads "
            "WHERE niche_checked_at IS NULL AND (market IS NULL OR market = 'dz') "
            f"LIMIT {int(limit)}")
        if not rows:
            return 0
        conn = self._connect()
        try:
            cur = conn.cursor()
            now = _now()
            for r in rows:
                self._save_niche_rows(cur, str(r["ad_id"]), self._classify_results(r), now)
            conn.commit()
        finally:
            conn.close()
        return len(rows)

    @_invalidates_cache
    def set_manual_niche(self, ad_id: str, slug: str, add: bool = True) -> bool:
        p = self._ph()
        row = self._query_one(f"SELECT id FROM niches WHERE slug = {p}", (slug,))
        if not row:
            return False
        nid = int(row["id"])
        if add:
            if self.is_postgres:
                self._execute(
                    f"INSERT INTO ad_niches (ad_id, niche_id, score, confidence, method, updated_at) "
                    f"VALUES ({p},{p},99,100,'manual',{p}) "
                    f"ON CONFLICT (ad_id, niche_id, method) DO UPDATE SET "
                    f"confidence = 100, updated_at = EXCLUDED.updated_at",
                    (ad_id, nid, _now()))
            else:
                self._execute(
                    f"INSERT OR REPLACE INTO ad_niches "
                    f"(ad_id, niche_id, score, confidence, method, updated_at) "
                    f"VALUES ({p},{p},99,100,'manual',{p})", (ad_id, nid, _now()))
        else:
            self._execute(
                f"DELETE FROM ad_niches WHERE ad_id = {p} AND niche_id = {p} AND method = 'manual'",
                (ad_id, nid))
        best = self._query_one(
            f"SELECT n.slug FROM ad_niches an JOIN niches n ON n.id = an.niche_id "
            f"WHERE an.ad_id = {p} AND an.confidence >= 40 "
            f"ORDER BY (CASE WHEN an.method = 'manual' THEN 1 ELSE 0 END) DESC, "
            f"an.confidence DESC LIMIT 1", (ad_id,))
        self._execute(f"UPDATE meta_ads SET primary_niche = {p} WHERE ad_id = {p}",
                      ((best or {}).get("slug") or "", ad_id))
        return True

    # ── page / domain totals on Meta ──────────────────────────────────────
    def save_entity_stat(self, kind: str, key: str, ads: Optional[int], status: str = "ok") -> None:
        p = self._ph()
        sql = (f"INSERT INTO entity_stats (ent_kind, ent_key, ent_ads, ent_checked_at, ent_status) "
               f"VALUES ({p},{p},{p},{p},{p}) ON CONFLICT (ent_kind, ent_key) DO UPDATE SET "
               f"ent_ads = excluded.ent_ads, ent_checked_at = excluded.ent_checked_at, "
               f"ent_status = excluded.ent_status")
        self._execute(sql, (kind, str(key), ads, _now(), status))

    def stale_entities(self, max_age_hours: float = 24.0, retry_hours: float = 6.0,
                       limit: int = 50) -> list[tuple[str, str]]:
        """Pages and store domains seen in the bank whose total is missing or
        older than ``max_age_hours`` (failed checks retried after ``retry_hours``).
        Never-checked entities of the most recently collected ads come first."""
        p = self._ph()
        ok_cut = (datetime.now(timezone.utc) - timedelta(hours=max_age_hours)).isoformat()
        err_cut = (datetime.now(timezone.utc) - timedelta(hours=retry_hours)).isoformat()
        out: list[tuple[str, str]] = []
        for kind, col in (("page", "page_id"), ("domain", "store_domain")):
            rows = self._query(
                f"SELECT m.{col} AS k, MAX(m.collected_at) AS last, MAX(es.ent_checked_at) AS checked "
                f"FROM meta_ads m LEFT JOIN entity_stats es "
                f"ON es.ent_kind = {p} AND es.ent_key = m.{col} "
                f"WHERE m.{col} IS NOT NULL AND m.{col} != '' "
                f"AND (es.ent_checked_at IS NULL "
                f"OR (es.ent_status = 'ok' AND es.ent_checked_at < {p}) "
                f"OR (es.ent_status != 'ok' AND es.ent_checked_at < {p})) "
                f"GROUP BY m.{col} ORDER BY MAX(es.ent_checked_at) IS NOT NULL, MAX(m.collected_at) DESC "
                f"LIMIT {int(limit)}", (kind, ok_cut, err_cut))
            out += [(kind, r["k"]) for r in rows]
        # interleave so pages and domains progress together
        pages = [e for e in out if e[0] == "page"]
        doms = [e for e in out if e[0] == "domain"]
        mixed = []
        for i in range(max(len(pages), len(doms))):
            mixed += pages[i:i + 1] + doms[i:i + 1]
        return mixed[:limit]

    # ── page expansion: fetch every active ad of pages we only partly have ──
    def _page_gap_sql(self, min_gap: int, recheck_days: float, max_ads: int = 0,
                      cod_text: tuple = (), cod_hosts: tuple = ()) -> tuple[str, list]:
        """``cod_text`` / ``cod_hosts``: when given, only pages with at least one
        ad in the bank whose text holds one of the words (delivery, cash on
        delivery…) or whose store is on one of the platforms — COD stores, not
        apps, schools or airlines that happen to link a site."""
        p = self._ph()
        cut = (datetime.now(timezone.utc) - timedelta(days=recheck_days)).isoformat()
        size = f"AND es.ent_ads <= {int(max_ads)} " if max_ads else ""  # huge pages: rarely COD stores
        cod_params: list = []
        cod = ""
        if cod_text or cod_hosts:
            conds = [f"LOWER(COALESCE(m.body, '')) LIKE {p}" for _ in cod_text]
            conds += [f"LOWER(COALESCE(m.store_domain, '')) LIKE {p}" for _ in cod_hosts]
            cod = f" AND MAX(CASE WHEN {' OR '.join(conds)} THEN 1 ELSE 0 END) = 1"
            cod_params = [f"%{w.lower()}%" for w in cod_text] + [f"%{h.lower()}%" for h in cod_hosts]
        sql = (f"FROM meta_ads m JOIN entity_stats es ON es.ent_kind = 'page' AND es.ent_key = m.page_id "
               f"LEFT JOIN page_expand pe ON pe.page_id = m.page_id "
               f"WHERE (m.market IS NULL OR m.market = 'dz') AND COALESCE(m.page_id, '') <> '' "
               f"AND es.ent_status = 'ok' AND es.ent_ads IS NOT NULL {size}"
               f"AND (pe.page_id IS NULL OR pe.status = 'skipped_big' "  # size cap is gone: expand them
               f"OR (pe.expanded_at < {p} AND es.ent_ads > COALESCE(pe.meta_ads, 0))) "
               f"GROUP BY m.page_id, es.ent_ads "
               f"HAVING es.ent_ads - SUM(COALESCE(m.is_active, 0)) >= {p}{cod}")
        return sql, [cut, int(min_gap), *cod_params]

    def page_expand_candidates(self, limit: int = 30, min_gap: int = 3,
                               recheck_days: float = 7.0, max_ads: int = 0,
                               cod_text: tuple = (), cod_hosts: tuple = ()) -> list[dict]:
        """Pages whose Meta total is well above the active ads we hold, the
        biggest gap first. A page already expanded comes back only after
        ``recheck_days`` and only if its Meta total grew since. ``max_ads``
        leaves out pages running more ads than that (0 = no limit)."""
        sql, params = self._page_gap_sql(min_gap, recheck_days, max_ads, cod_text, cod_hosts)
        return self._query(
            f"SELECT m.page_id, MAX(m.page_name) AS page_name, es.ent_ads AS meta_ads, "
            f"SUM(COALESCE(m.is_active, 0)) AS have {sql} "
            f"ORDER BY es.ent_ads - SUM(COALESCE(m.is_active, 0)) DESC, MIN(m.start_date) "
            f"LIMIT {int(limit)}", tuple(params))

    def page_expand_pending(self, min_gap: int = 3, recheck_days: float = 7.0, max_ads: int = 0,
                            cod_text: tuple = (), cod_hosts: tuple = ()) -> dict:
        """{"pages": n, "missing": ads} still to expand."""
        sql, params = self._page_gap_sql(min_gap, recheck_days, max_ads, cod_text, cod_hosts)
        row = self._query_one(
            f"SELECT COUNT(*) AS pages, COALESCE(SUM(gap), 0) AS missing FROM ("
            f"SELECT es.ent_ads - SUM(COALESCE(m.is_active, 0)) AS gap {sql}) t",
            tuple(params))
        return {"pages": int((row or {}).get("pages") or 0), "missing": int((row or {}).get("missing") or 0)}

    def mark_page_expanded(self, page_id: str, meta_ads: Optional[int], found: int, status: str = "ok") -> None:
        p = self._ph()
        self._execute(
            f"INSERT INTO page_expand (page_id, expanded_at, meta_ads, found, status) VALUES ({p},{p},{p},{p},{p}) "
            f"ON CONFLICT (page_id) DO UPDATE SET expanded_at = excluded.expanded_at, "
            f"meta_ads = excluded.meta_ads, found = excluded.found, status = excluded.status",
            (str(page_id), _now(), meta_ads, int(found), status))

    def attach_entity_stats(self, ads: list[dict]) -> list[dict]:
        """Add page_total_ads / domain_total_ads (Meta totals) and
        domain_pages (pages in our bank using that domain) to each ad."""
        if not ads:
            return ads
        p = self._ph()
        pages = sorted({str(a.get("page_id") or "") for a in ads} - {""})
        doms = sorted({str(a.get("store_domain") or "") for a in ads} - {""})
        stats: dict = {}
        for kind, keys in (("page", pages), ("domain", doms)):
            if keys:
                rows = self._query(
                    f"SELECT ent_key, ent_ads, ent_checked_at FROM entity_stats WHERE ent_kind={p} "
                    f"AND ent_key IN ({', '.join([p] * len(keys))})", (kind, *keys))
                for r in rows:
                    stats[(kind, r["ent_key"])] = r
        dom_pages = {}
        if doms:
            rows = self._query(
                f"SELECT store_domain, COUNT(DISTINCT page_id) AS n FROM meta_ads "
                f"WHERE store_domain IN ({', '.join([p] * len(doms))}) GROUP BY store_domain", tuple(doms))
            dom_pages = {r["store_domain"]: int(r["n"] or 0) for r in rows}
        for a in ads:
            ps = stats.get(("page", str(a.get("page_id") or "")))
            ds = stats.get(("domain", str(a.get("store_domain") or "")))
            a["page_total_ads"] = ps["ent_ads"] if ps else None
            a["domain_total_ads"] = ds["ent_ads"] if ds else None
            a["domain_pages"] = dom_pages.get(a.get("store_domain") or "", 0)
        return ads

    @staticmethod
    def _price_order(table: str, desc: bool) -> str:
        """Order by product price; products without one always come last."""
        missing = "-1" if desc else "2000000000"
        return (f"COALESCE((SELECT pp.price FROM product_prices pp WHERE pp.product_key = "
                f"{table}.product_key), {missing}) {'DESC' if desc else 'ASC'}")

    def attach_prices(self, ads: list[dict]) -> list[dict]:
        """Add price_dzd / price_source / price_checked_at to each ad."""
        keys = sorted({str(a.get("product_key") or "") for a in ads} - {""})
        found: dict = {}
        p = self._ph()
        for i in range(0, len(keys), 400):
            chunk = keys[i:i + 400]
            for r in self._query(f"SELECT * FROM product_prices WHERE product_key IN "
                                 f"({', '.join([p] * len(chunk))})", tuple(chunk)):
                found[r["product_key"]] = r
        for a in ads:
            r = found.get(str(a.get("product_key") or "")) or {}
            a["price_dzd"] = r.get("price")
            a["price_source"] = r.get("source") or ""
            a["price_status"] = r.get("status") or ""
            a["price_checked_at"] = r.get("checked_at") or ""
        return ads

    def attach_sparklines(self, ads: list[dict], days: int = 10) -> list[dict]:
        """Attach a daily active-ads sparkline (last ``days`` days) and distinct
        stores count for each product card in one indexed query."""
        keys = sorted({str(a.get("product_key") or "") for a in ads} - {""})
        if not keys:
            return ads
        today = algeria_today()
        day_strs = [(today - timedelta(days=days - 1 - i)).isoformat() for i in range(days)]
        first_day = day_strs[0]
        today_s = today.isoformat()
        by_key: dict[str, list[dict]] = {k: [] for k in keys}
        p = self._ph()
        for i in range(0, len(keys), 400):
            chunk = keys[i:i + 400]
            rows = self._query(
                f"SELECT product_key, start_date, is_active, stopped_at, last_seen_active, store_domain "
                f"FROM meta_ads WHERE product_key IN ({', '.join([p] * len(chunk))})",
                tuple(chunk),
            )
            for r in rows:
                pk = str(r.get("product_key") or "")
                if pk in by_key:
                    by_key[pk].append(r)

        sparks: dict[str, list[int]] = {}
        stores_map: dict[str, list[str]] = {}
        for pk, rows in by_key.items():
            counts = [0] * days
            doms = set()
            for r in rows:
                dom = (r.get("store_domain") or "").strip().lower()
                if dom:
                    doms.add(dom)
                st = str(r.get("start_date") or "")[:10]
                if not st:
                    continue
                if r.get("is_active"):
                    en = today_s
                else:
                    en = str(r.get("stopped_at") or r.get("last_seen_active") or st)[:10]
                    if en < st:
                        en = st
                if en < first_day:
                    continue
                for idx, d in enumerate(day_strs):
                    if st <= d <= en:
                        counts[idx] += 1
            sparks[pk] = counts
            stores_map[pk] = sorted(doms)

        for a in ads:
            pk = str(a.get("product_key") or "")
            if pk in sparks:
                a["spark"] = sparks[pk]
                doms = stores_map.get(pk) or []
                a["stores_count"] = max(len(doms), 1 if a.get("store_domain") else 0)
                a["store_domains"] = doms[:4]
        return ads

    def get_product_detail(self, ad_id: str, user_id: Optional[int] = None,
                           days: int = 21) -> Optional[dict]:
        """Rich product-level metrics for the Phase 4 detail modal:
        store rank, 21-day daily series, 14-day delta, and all sellers."""
        p = self._ph()
        rows = self._query(f"SELECT * FROM meta_ads WHERE ad_id = {p} LIMIT 1", (str(ad_id),))
        if not rows:
            return None
        ad = rows[0]
        pk = str(ad.get("product_key") or "").strip()
        today = algeria_today()
        today_s = today.isoformat()
        week_ago_s = (today - timedelta(days=7)).isoformat()

        # 1. All ads for this product (or just this ad when ungrouped)
        if pk:
            clause, params = self._build_ads_filter(user_id=user_id, market=ad.get("market") or "dz")
            joiner = " AND " if clause else "WHERE "
            group_rows = self._query(
                f"SELECT ad_id, page_id, page_name, store_domain, start_date, is_active, "
                f"stopped_at, last_seen_active, days_active, collation_count, link_url, product_key "
                f"FROM meta_ads {clause}{joiner}product_key = {p} "
                f"ORDER BY is_active DESC, start_date ASC LIMIT 500",
                tuple(params) + (pk,),
            )
            if not group_rows:
                group_rows = [ad]
        else:
            group_rows = [ad]

        # 2. Daily active-ads series (last `days` days) + 14d delta
        day_strs = [(today - timedelta(days=days - 1 - i)).isoformat() for i in range(days)]
        first_day = day_strs[0]
        daily_series = [0] * days
        for r in group_rows:
            st = str(r.get("start_date") or "")[:10]
            if not st:
                continue
            if r.get("is_active"):
                en = today_s
            else:
                en = str(r.get("stopped_at") or r.get("last_seen_active") or st)[:10]
                if en < st:
                    en = st
            if en < first_day:
                continue
            for idx, d in enumerate(day_strs):
                if st <= d <= en:
                    daily_series[idx] += 1
        active_today = daily_series[-1] if daily_series else 0
        idx_14 = max(0, len(daily_series) - 15)
        active_14d_ago = daily_series[idx_14] if daily_series else 0
        delta_14d = active_today - active_14d_ago

        # 3. Price from product_prices
        price_dzd = None
        price_source = ""
        if pk:
            pr = self._query(f"SELECT price, source FROM product_prices WHERE product_key = {p} LIMIT 1", (pk,))
            if pr:
                price_dzd = pr[0].get("price")
                price_source = pr[0].get("source") or ""

        # 4. Sellers breakdown (grouped by store_domain or page_id)
        sellers_map: dict[str, dict] = {}
        for r in group_rows:
            dom = (r.get("store_domain") or "").strip().lower()
            pid = str(r.get("page_id") or "").strip()
            pname = (r.get("page_name") or "").strip()
            skey = dom or pid or pname or "unknown"
            st = str(r.get("start_date") or "")[:10]
            days_a = int(r.get("days_active") or 0)
            is_act = 1 if r.get("is_active") else 0
            cur = sellers_map.get(skey)
            if not cur:
                sellers_map[skey] = {
                    "store_domain": dom,
                    "page_id": pid,
                    "page_name": pname or dom or "متجر غير معروف",
                    "ads_count": 1,
                    "active_ads": is_act,
                    "first_launch": st,
                    "max_days": days_a,
                    "price_dzd": price_dzd,
                }
            else:
                cur["ads_count"] += 1
                cur["active_ads"] += is_act
                cur["max_days"] = max(cur["max_days"], days_a)
                if st and (not cur["first_launch"] or st < cur["first_launch"]):
                    cur["first_launch"] = st
        sellers = list(sellers_map.values())
        sellers.sort(key=lambda s: (s["first_launch"] or "9999-99-99", -s["active_ads"]))
        new_sellers_7d = 0
        for idx, s in enumerate(sellers):
            s["is_first"] = (idx == 0 and len(sellers) > 1)
            if s["first_launch"] and s["first_launch"] >= week_ago_s:
                new_sellers_7d += 1
            if s["active_ads"] >= 4 and s["max_days"] >= 7:
                s["stage"] = "scaling"
            elif s["active_ads"] >= 1 and s["max_days"] >= 14:
                s["stage"] = "winner"
            elif s["active_ads"] >= 1:
                s["stage"] = "testing"
            else:
                s["stage"] = "ended"

        # 5. Product rank inside its store (by active ads, total ads, max days)
        store_rank = None
        store_products_total = None
        dom = (ad.get("store_domain") or "").strip().lower()
        pid = str(ad.get("page_id") or "").strip()
        if pk and (dom or pid):
            if dom:
                s_rows = self._query(
                    f"SELECT product_key, SUM(CASE WHEN is_active = 1 THEN 1 ELSE 0 END) AS act, "
                    f"COUNT(*) AS cnt, MAX(days_active) AS md "
                    f"FROM meta_ads WHERE LOWER(store_domain) = {p} AND product_key IS NOT NULL AND product_key <> '' "
                    f"GROUP BY product_key ORDER BY act DESC, cnt DESC, md DESC",
                    (dom,),
                )
            else:
                s_rows = self._query(
                    f"SELECT product_key, SUM(CASE WHEN is_active = 1 THEN 1 ELSE 0 END) AS act, "
                    f"COUNT(*) AS cnt, MAX(days_active) AS md "
                    f"FROM meta_ads WHERE page_id = {p} AND product_key IS NOT NULL AND product_key <> '' "
                    f"GROUP BY product_key ORDER BY act DESC, cnt DESC, md DESC",
                    (pid,),
                )
            store_products_total = len(s_rows)
            for idx, sr in enumerate(s_rows, 1):
                if str(sr.get("product_key") or "") == pk:
                    store_rank = idx
                    break

        # 6. Entry window calculation from stores count + weekly entrants
        n_sellers = max(len(sellers), 1)
        if n_sellers <= 2:
            window_pct = 18
        elif n_sellers <= 5:
            window_pct = 38 + (n_sellers - 3) * 6
        elif n_sellers <= 9:
            window_pct = 62 + (n_sellers - 6) * 6
        else:
            window_pct = 90
        if new_sellers_7d >= 2:
            window_pct = min(96, window_pct + 10)

        return {
            "ad_id": str(ad_id),
            "product_key": pk,
            "daily_series": daily_series,
            "delta_14d": delta_14d,
            "store_rank": store_rank,
            "store_products_total": store_products_total,
            "sellers": sellers,
            "sellers_count": n_sellers,
            "new_sellers_7d": new_sellers_7d,
            "window_pct": window_pct,
            "price_dzd": price_dzd,
            "price_source": price_source,
            "total_ads": len(group_rows),
            "active_ads": sum(1 for r in group_rows if r.get("is_active")),
            "total_copies": sum(max(1, int(r.get("collation_count") or 1)) for r in group_rows),
        }

    def get_home_summary(self, user_id: Optional[int] = None,
                         include_admin: bool = False) -> dict:
        """Data for the Phase 5 Home screen: 4 market KPIs, scaling/comeback
        product rows, growing stores with 10-day sparklines, and admin strip."""
        p = self._ph()
        today = algeria_today()
        today_s = today.isoformat()
        week_ago_s = (today - timedelta(days=7)).isoformat()
        clause, params = self._build_ads_filter(stores_only=True, user_id=user_id, market="dz")
        joiner = " AND " if clause else "WHERE "

        # 1. Active / total ads & new stores in last 7 days
        agg = self._query(
            f"SELECT COUNT(*) AS total_ads, "
            f"SUM(CASE WHEN is_active = 1 THEN 1 ELSE 0 END) AS active_ads "
            f"FROM meta_ads {clause}",
            tuple(params),
        )
        total_ads = int((agg[0].get("total_ads") or 0) if agg else 0)
        active_ads = int((agg[0].get("active_ads") or 0) if agg else 0)

        new_stores_rows = self._query(
            f"SELECT COUNT(*) AS n FROM ("
            f"  SELECT LOWER(store_domain) AS d, MIN(COALESCE(first_seen, collected_at, start_date)) AS fs "
            f"  FROM meta_ads {clause}{joiner}store_domain IS NOT NULL AND store_domain <> '' "
            f"  GROUP BY LOWER(store_domain)"
            f") t WHERE SUBSTR(COALESCE(fs, ''), 1, 10) >= {p}",
            tuple(params) + (week_ago_s,),
        )
        new_stores_7d = int((new_stores_rows[0].get("n") or 0) if new_stores_rows else 0)

        # 2. Scaling (green) & Comeback (blue) product groups
        green_states = ["scaling", "winner", "passed"]
        blue_states = ["comeback", "paused"]
        scaling_count = self.count_ad_groups(stores_only=True, user_id=user_id, states=green_states)
        comeback_count = self.count_ad_groups(stores_only=True, user_id=user_id, states=blue_states)

        scaling_rows = self.get_ad_groups(
            limit=3, offset=0, sort_by="hunter", stores_only=True,
            user_id=user_id, states=green_states,
        )
        scaling_fallback = False
        if not scaling_rows:
            scaling_rows = self.get_ad_groups(
                limit=3, offset=0, sort_by="hunter", stores_only=True,
                user_id=user_id, active_only=True,
            )
            scaling_fallback = bool(scaling_rows)

        comeback_rows = self.get_ad_groups(
            limit=3, offset=0, sort_by="hunter", stores_only=True,
            user_id=user_id, states=blue_states,
        )

        # 3. Growing stores (top 3 by active ads + 10-day sparkline)
        store_rows = self._query(
            f"SELECT LOWER(store_domain) AS store_domain, "
            f"MAX(page_name) AS page_name, "
            f"COUNT(DISTINCT COALESCE(NULLIF(product_key, ''), ad_id)) AS products_count, "
            f"SUM(CASE WHEN is_active = 1 THEN 1 ELSE 0 END) AS active_ads, "
            f"COUNT(*) AS total_ads, "
            f"MAX(days_active) AS max_days, "
            f"MIN(start_date) AS first_launch "
            f"FROM meta_ads {clause}{joiner}store_domain IS NOT NULL AND store_domain <> '' "
            f"GROUP BY LOWER(store_domain) "
            f"ORDER BY active_ads DESC, products_count DESC, total_ads DESC LIMIT 3",
            tuple(params),
        )
        growing_stores = []
        day_strs = [(today - timedelta(days=9 - i)).isoformat() for i in range(10)]
        first_day = day_strs[0]
        for sr in store_rows:
            dom = sr.get("store_domain") or ""
            ad_rows = self._query(
                f"SELECT start_date, is_active, stopped_at, last_seen_active, days_active "
                f"FROM meta_ads WHERE LOWER(store_domain) = {p} LIMIT 300",
                (dom,),
            )
            spark = [0] * 10
            for ar in ad_rows:
                st = str(ar.get("start_date") or "")[:10]
                if not st:
                    continue
                en = today_s if ar.get("is_active") else str(ar.get("stopped_at") or ar.get("last_seen_active") or st)[:10]
                if en < st:
                    en = st
                if en < first_day:
                    continue
                for idx, d in enumerate(day_strs):
                    if st <= d <= en:
                        spark[idx] += 1
            start_v = spark[2] if len(spark) > 2 else 0
            end_v = spark[-1] if spark else 0
            if start_v > 0:
                growth_pct = round(((end_v - start_v) / start_v) * 100)
            elif end_v > 0:
                growth_pct = 100
            else:
                growth_pct = 0
            max_days = int(sr.get("max_days") or 0)
            is_new = bool(sr.get("first_launch") and str(sr.get("first_launch"))[:10] >= week_ago_s)
            growing_stores.append({
                "store_domain": dom,
                "page_name": sr.get("page_name") or dom,
                "products_count": int(sr.get("products_count") or 0),
                "active_ads": int(sr.get("active_ads") or 0),
                "total_ads": int(sr.get("total_ads") or 0),
                "max_days": max_days,
                "spark": spark,
                "growth_pct": growth_pct,
                "stage": "new" if is_new else ("growing" if growth_pct > 0 else "active"),
            })

        out = {
            "pulse": {
                "scaling_count": scaling_count,
                "comeback_count": comeback_count,
                "new_stores_7d": new_stores_7d,
                "active_ads": active_ads,
                "total_ads": total_ads,
            },
            "scaling_products": scaling_rows,
            "scaling_fallback": scaling_fallback,
            "comeback_products": comeback_rows,
            "growing_stores": growing_stores,
        }

        if include_admin:
            q_rows = self._query("SELECT COUNT(*) AS n FROM jobs WHERE status = 'pending'")
            queued = int((q_rows[0].get("n") or 0) if q_rows else 0)
            new_today_rows = self._query(
                f"SELECT COUNT(*) AS n FROM meta_ads WHERE SUBSTR(COALESCE(first_seen, collected_at, ''), 1, 10) = {p}",
                (today_s,),
            )
            new_today = int((new_today_rows[0].get("n") or 0) if new_today_rows else 0)
            err_rows = self._query(
                "SELECT id, query, error, finished_at, created_at FROM jobs "
                "WHERE status = 'failed' AND error IS NOT NULL AND error <> '' "
                "ORDER BY id DESC LIMIT 1"
            )
            last_err = None
            if err_rows:
                er = err_rows[0]
                last_err = {
                    "id": er.get("id"),
                    "query": er.get("query") or "",
                    "error": str(er.get("error") or "")[:160],
                    "at": er.get("finished_at") or er.get("created_at") or "",
                }
            out["admin"] = {
                "queued_jobs": queued,
                "new_ads_today": new_today,
                "last_error": last_err,
            }

        return out

    # ── Phase 6: Simplified Competitors (stores overview + store profile) ──
    def _store_spark_points(self, ad_rows: list[dict], days: int, points: int = 10) -> tuple[list[int], list[str]]:
        """Sample active-ad counts across ``days`` into ``points`` evenly spaced dates."""
        today = algeria_today()
        today_s = today.isoformat()
        days = max(2, int(days or 30))
        points = max(2, min(int(points or 10), days))
        if points >= days:
            day_strs = [(today - timedelta(days=days - 1 - i)).isoformat() for i in range(days)]
        else:
            step = (days - 1) / (points - 1)
            day_strs = [(today - timedelta(days=round((days - 1) - i * step))).isoformat() for i in range(points)]
        first_day = day_strs[0]
        counts = [0] * len(day_strs)
        for ar in ad_rows:
            st = str(ar.get("start_date") or ar.get("first_seen") or "")[:10]
            if not st:
                continue
            en = today_s if ar.get("is_active") else str(ar.get("stopped_at") or ar.get("last_seen_active") or st)[:10]
            if en < st:
                en = st
            if en < first_day:
                continue
            for idx, d in enumerate(day_strs):
                if st <= d <= en:
                    counts[idx] += 1
        return counts, day_strs

    def list_competitor_stores(self, days: int = 30, search: str = "",
                               niche: str = "", status: str = "",
                               user_id: Optional[int] = None,
                               limit: int = 60) -> dict:
        """Store-level competitor table for Phase 6 with status, trend sparkline,
        hero product hint, niche, and whether the user already follows the store."""
        p = self._ph()
        days = int(days) if int(days or 30) in (7, 30, 90) else 30
        today = algeria_today()
        period_start_s = (today - timedelta(days=days)).isoformat()
        week_ago_s = (today - timedelta(days=7)).isoformat()
        two_weeks_ago_s = (today - timedelta(days=14)).isoformat()

        clause, params = self._build_ads_filter(stores_only=True, user_id=user_id, market="dz")
        joiner = " AND " if clause else "WHERE "
        extra_cond = ""
        extra_params: list = []
        s_clean = (search or "").strip().lower()
        if s_clean:
            like = f"%{s_clean}%"
            extra_cond = f" AND (LOWER(store_domain) LIKE {p} OR LOWER(page_name) LIKE {p} OR LOWER(body) LIKE {p})"
            extra_params.extend([like, like, like])

        rows = self._query(
            f"SELECT LOWER(store_domain) AS store_domain, "
            f"MAX(page_name) AS page_name, "
            f"MAX(page_id) AS page_id, "
            f"COUNT(*) AS total_ads, "
            f"SUM(CASE WHEN is_active = 1 THEN 1 ELSE 0 END) AS active_ads, "
            f"COUNT(DISTINCT COALESCE(NULLIF(product_key, ''), ad_id)) AS products_count, "
            f"SUM(CASE WHEN SUBSTR(COALESCE(start_date, first_seen, ''), 1, 10) >= {p} THEN 1 ELSE 0 END) AS new_ads_period, "
            f"SUM(CASE WHEN SUBSTR(COALESCE(start_date, first_seen, ''), 1, 10) >= {p} THEN 1 ELSE 0 END) AS new_ads_7d, "
            f"MAX(days_active) AS max_days, "
            f"MIN(COALESCE(NULLIF(start_date, ''), first_seen)) AS first_launch, "
            f"MAX(COALESCE(NULLIF(start_date, ''), first_seen)) AS last_launch "
            f"FROM meta_ads {clause}{joiner}store_domain IS NOT NULL AND store_domain <> ''{extra_cond} "
            f"GROUP BY LOWER(store_domain) "
            f"ORDER BY active_ads DESC, new_ads_period DESC, total_ads DESC LIMIT {p}",
            (period_start_s, week_ago_s) + tuple(params) + tuple(extra_params) + (max(1, min(int(limit or 60), 200)),),
        )

        # Followed targets map (by domain or page_id) for the current scope
        tracked_by_domain: dict[str, int] = {}
        tracked_by_page: dict[str, int] = {}
        for t in self.list_competitors(user_id=user_id):
            tt = str(t.get("type") or "").lower()
            tv = str(t.get("target_value") or "").strip().lower()
            if tv.startswith("www."):
                tv = tv[4:]
            if tt == "domain" and tv:
                tracked_by_domain[tv] = int(t["id"])
            elif tt == "page" and tv:
                tracked_by_page[tv] = int(t["id"])

        doms = [r["store_domain"] for r in rows if r.get("store_domain")]
        niches_by_dom: dict[str, dict] = {}
        all_niches: dict[str, str] = {}
        hero_by_dom: dict[str, dict] = {}
        ads_by_dom: dict[str, list[dict]] = {}

        if doms:
            ph_list = ", ".join([p] * len(doms))
            # Top niche per store
            n_rows = self._query(
                f"SELECT LOWER(m.store_domain) AS d, n.slug, n.name_ar, COUNT(*) AS c "
                f"FROM meta_ads m JOIN ad_niches an ON an.ad_id = m.ad_id "
                f"JOIN niches n ON n.id = an.niche_id "
                f"WHERE LOWER(m.store_domain) IN ({ph_list}) "
                f"GROUP BY LOWER(m.store_domain), n.slug, n.name_ar "
                f"ORDER BY c DESC",
                tuple(doms),
            )
            for nr in n_rows:
                d = nr["d"]
                slug = nr.get("slug") or ""
                name_ar = nr.get("name_ar") or slug
                if slug:
                    all_niches[slug] = name_ar
                if d not in niches_by_dom and slug:
                    niches_by_dom[d] = {"slug": slug, "name": name_ar}

            # Ads for sparkline + hero product hint
            a_rows = self._query(
                f"SELECT LOWER(store_domain) AS d, ad_id, body, link_url, start_date, first_seen, "
                f"is_active, stopped_at, last_seen_active, days_active, collation_count, product_key "
                f"FROM meta_ads WHERE LOWER(store_domain) IN ({ph_list}) "
                f"ORDER BY is_active DESC, days_active DESC, collation_count DESC",
                tuple(doms),
            )
            for ar in a_rows:
                d = ar["d"]
                ads_by_dom.setdefault(d, []).append(ar)
                if d not in hero_by_dom:
                    body = str(ar.get("body") or "").strip()
                    first_line = next((ln.strip() for ln in body.splitlines() if ln.strip()), "")
                    hero_by_dom[d] = {
                        "ad_id": ar.get("ad_id") or "",
                        "title": first_line[:60],
                        "days": int(ar.get("days_active") or 0),
                    }

        items = []
        niche_f = (niche or "").strip().lower()
        status_f = (status or "").strip().lower()

        for r in rows:
            dom = r["store_domain"]
            ad_rows = ads_by_dom.get(dom, [])
            spark, _ = self._store_spark_points(ad_rows, days=days, points=10)
            start_v = spark[0] if spark else 0
            mid_v = spark[len(spark) // 3] if len(spark) >= 3 else start_v
            end_v = spark[-1] if spark else 0
            base_v = start_v if start_v > 0 else mid_v
            if base_v > 0:
                growth_pct = round(((end_v - base_v) / base_v) * 100)
            elif end_v > 0:
                growth_pct = 100
            else:
                growth_pct = 0

            active_ads = int(r.get("active_ads") or 0)
            total_ads = int(r.get("total_ads") or 0)
            products_count = int(r.get("products_count") or 0)
            new_ads_period = int(r.get("new_ads_period") or 0)
            new_ads_7d = int(r.get("new_ads_7d") or 0)
            max_days = int(r.get("max_days") or 0)
            first_launch = str(r.get("first_launch") or "")[:10]
            is_new = bool(first_launch and first_launch >= two_weeks_ago_s and max_days <= 14)

            if active_ads == 0 or (growth_pct <= -25 and total_ads >= 2):
                st_code = "falling"
            elif is_new:
                st_code = "new"
            elif growth_pct >= 30 and active_ads >= 3:
                st_code = "fast_growing"
            elif growth_pct > 0:
                st_code = "growing"
            else:
                st_code = "steady"

            n_info = niches_by_dom.get(dom) or {"slug": "", "name": ""}
            if niche_f and n_info["slug"].lower() != niche_f:
                continue
            if status_f:
                if status_f == "growing" and st_code not in ("fast_growing", "growing"):
                    continue
                elif status_f != "growing" and st_code != status_f:
                    continue

            pid = str(r.get("page_id") or "").strip().lower()
            dom_clean = dom[4:] if dom.startswith("www.") else dom
            target_id = tracked_by_domain.get(dom_clean) or tracked_by_page.get(pid)
            hero = hero_by_dom.get(dom) or {}

            items.append({
                "store_domain": dom,
                "page_name": r.get("page_name") or dom,
                "page_id": r.get("page_id") or "",
                "niche_slug": n_info["slug"],
                "niche_name": n_info["name"],
                "status": st_code,
                "active_ads": active_ads,
                "total_ads": total_ads,
                "products_count": products_count,
                "new_ads_period": new_ads_period,
                "new_ads_7d": new_ads_7d,
                "max_days": max_days,
                "first_launch": first_launch,
                "last_launch": str(r.get("last_launch") or "")[:10],
                "spark": spark,
                "growth_pct": growth_pct,
                "hero_title": hero.get("title") or "",
                "hero_days": hero.get("days") or 0,
                "tracked": target_id is not None,
                "target_id": target_id,
            })

        return {
            "days": days,
            "total": len(items),
            "stores": items,
            "niches": [{"slug": k, "name": v} for k, v in sorted(all_niches.items(), key=lambda kv: kv[1])],
        }

    def get_competitor_store_profile(self, domain: str, days: int = 30,
                                     user_id: Optional[int] = None,
                                     watch_user_id: Optional[int] = None) -> Optional[dict]:
        """Detailed Phase 6 store profile: 4 KPIs, activity timeline, and
        hero / comeback / failed product cards (full ad-group objects)."""
        dom = (domain or "").strip().lower()
        if dom.startswith("www."):
            dom = dom[4:]
        if not dom:
            return None
        p = self._ph()
        days = int(days) if int(days or 30) in (7, 30, 90) else 30
        today = algeria_today()
        period_start_s = (today - timedelta(days=days)).isoformat()
        week_ago_s = (today - timedelta(days=7)).isoformat()

        ad_rows = self._query(
            f"SELECT ad_id, page_name, page_id, start_date, first_seen, is_active, "
            f"stopped_at, last_seen_active, days_active, collected_at "
            f"FROM meta_ads WHERE LOWER(store_domain) IN ({p}, {p}) "
            f"AND (market IS NULL OR market = 'dz') ORDER BY start_date DESC",
            (dom, "www." + dom),
        )
        if not ad_rows:
            return None

        active_ads = sum(1 for r in ad_rows if r.get("is_active"))
        total_ads = len(ad_rows)
        new_ads_7d = sum(1 for r in ad_rows if str(r.get("start_date") or r.get("first_seen") or "")[:10] >= week_ago_s)
        new_ads_period = sum(1 for r in ad_rows if str(r.get("start_date") or r.get("first_seen") or "")[:10] >= period_start_s)

        # Publish cadence (hours between launches in period, else across all ads)
        launch_dates = sorted({
            str(r.get("start_date") or r.get("first_seen") or "")[:10]
            for r in ad_rows if str(r.get("start_date") or r.get("first_seen") or "")[:10]
        })
        last_launch = launch_dates[-1] if launch_dates else ""
        last_launch_days_ago = None
        if last_launch:
            try:
                last_launch_days_ago = max(0, (today - date.fromisoformat(last_launch)).days)
            except ValueError:
                last_launch_days_ago = None

        cadence_hours = None
        if new_ads_period >= 2:
            cadence_hours = round((days * 24.0) / new_ads_period, 1)
        elif total_ads >= 2 and len(launch_dates) >= 2:
            try:
                span_days = max(1, (date.fromisoformat(launch_dates[-1]) - date.fromisoformat(launch_dates[0])).days)
                cadence_hours = round((span_days * 24.0) / total_ads, 1)
            except ValueError:
                cadence_hours = None

        # Timeline points for the selected window
        timeline_pts, timeline_dates = self._store_spark_points(ad_rows, days=days, points=min(days, 24))

        # Product groups for this store (full objects so clicking opens Phase 4 modal!)
        groups = self.get_ad_groups(
            limit=30, offset=0, sort_by="hunter",
            stores_only=False, user_id=user_id, store_domain=dom,
        )
        products_count = len(groups) or 1

        def _stage(g_ad: dict) -> str:
            st = (g_ad.get("group") or {}).get("state") or {}
            return str(st.get("code") or g_ad.get("state_code") or "").lower()

        winning_states = {"scaling", "winner", "passed"}
        comeback_states = {"comeback", "paused"}
        failed_states = {"failed", "ended"}

        winning_count = sum(1 for g_ad in groups if _stage(g_ad) in winning_states)
        hero = next((g_ad for g_ad in groups if g_ad.get("is_active") or (g_ad.get("group") or {}).get("active", 0) > 0), None)
        if not hero and groups:
            hero = groups[0]

        used_ids = {str(hero.get("ad_id"))} if hero else set()
        comeback = next((g_ad for g_ad in groups if _stage(g_ad) in comeback_states and str(g_ad.get("ad_id")) not in used_ids), None)
        if comeback:
            used_ids.add(str(comeback.get("ad_id")))
        failed = next((g_ad for g_ad in groups if (_stage(g_ad) in failed_states or not (g_ad.get("group") or {}).get("active", 0)) and str(g_ad.get("ad_id")) not in used_ids), None)
        if failed:
            used_ids.add(str(failed.get("ad_id")))
        others = [g_ad for g_ad in groups if str(g_ad.get("ad_id")) not in used_ids][:4]

        # Check if followed (scoped to the caller's personal watch list when given)
        target_id = None
        page_id = str(ad_rows[0].get("page_id") or "")
        watch_uid = watch_user_id if watch_user_id is not None else user_id
        for t in self.list_competitors(user_id=watch_uid):
            tt = str(t.get("type") or "").lower()
            tv = str(t.get("target_value") or "").strip().lower()
            if tv.startswith("www."):
                tv = tv[4:]
            if (tt == "domain" and tv == dom) or (tt == "page" and page_id and tv == page_id.lower()):
                target_id = int(t["id"])
                break

        return {
            "store_domain": dom,
            "page_name": ad_rows[0].get("page_name") or dom,
            "page_id": page_id,
            "tracked": target_id is not None,
            "target_id": target_id,
            "days": days,
            "kpis": {
                "active_ads": active_ads,
                "total_ads": total_ads,
                "new_ads_7d": new_ads_7d,
                "products_count": products_count,
                "winning_products_count": winning_count,
                "new_ads_period": new_ads_period,
                "cadence_hours": cadence_hours,
                "last_launch": last_launch,
                "last_launch_days_ago": last_launch_days_ago,
            },
            "timeline": {
                "points": timeline_pts,
                "dates": timeline_dates,
                "max_active": max(timeline_pts) if timeline_pts else 0,
            },
            "featured": {
                "hero": hero,
                "comeback": comeback,
                "failed": failed,
                "others": others,
            },
        }

    # ── Phase 7: Saved & Alert Rules ──────────────────────────────────────
    def get_alert_rules(self, user_id: int) -> dict:
        p = self._ph()
        row = self._query_one(
            f"SELECT rule_saved_scaling, rule_store_new_product, rule_niche_winner, "
            f"niche_slug, send_telegram, updated_at FROM user_alert_rules WHERE user_id = {p}",
            (int(user_id),),
        )
        s = self.get_settings()
        tg_ok = bool((s.get("telegram_token") or "").strip() and (s.get("telegram_chat_id") or "").strip())
        if not row:
            return {
                "rule_saved_scaling": True,
                "rule_store_new_product": True,
                "rule_niche_winner": False,
                "niche_slug": "",
                "send_telegram": tg_ok,
                "telegram_configured": tg_ok,
                "updated_at": "",
            }
        return {
            "rule_saved_scaling": bool(row.get("rule_saved_scaling")),
            "rule_store_new_product": bool(row.get("rule_store_new_product")),
            "rule_niche_winner": bool(row.get("rule_niche_winner")),
            "niche_slug": str(row.get("niche_slug") or ""),
            "send_telegram": bool(row.get("send_telegram")),
            "telegram_configured": tg_ok,
            "updated_at": str(row.get("updated_at") or ""),
        }

    def save_alert_rules(self, user_id: int, cfg: dict) -> dict:
        p = self._ph()
        cur = self.get_alert_rules(user_id)
        r_scaling = 1 if bool(cfg.get("rule_saved_scaling", cur["rule_saved_scaling"])) else 0
        r_store = 1 if bool(cfg.get("rule_store_new_product", cur["rule_store_new_product"])) else 0
        r_niche = 1 if bool(cfg.get("rule_niche_winner", cur["rule_niche_winner"])) else 0
        niche_slug = str(cfg.get("niche_slug", cur["niche_slug"]) or "").strip()[:80]
        send_tg = 1 if bool(cfg.get("send_telegram", cur["send_telegram"])) else 0
        now = _now()
        existing = self._query_one(
            f"SELECT user_id FROM user_alert_rules WHERE user_id = {p}", (int(user_id),)
        )
        if existing:
            self._execute(
                f"UPDATE user_alert_rules SET rule_saved_scaling={p}, rule_store_new_product={p}, "
                f"rule_niche_winner={p}, niche_slug={p}, send_telegram={p}, updated_at={p} "
                f"WHERE user_id={p}",
                (r_scaling, r_store, r_niche, niche_slug, send_tg, now, int(user_id)),
            )
        else:
            self._execute(
                f"INSERT INTO user_alert_rules (user_id, rule_saved_scaling, rule_store_new_product, "
                f"rule_niche_winner, niche_slug, send_telegram, updated_at) "
                f"VALUES ({p}, {p}, {p}, {p}, {p}, {p}, {p})",
                (int(user_id), r_scaling, r_store, r_niche, niche_slug, send_tg, now),
            )
        return self.get_alert_rules(user_id)

    def get_saved_overview(self, user_id: int, scope_user_id: Optional[int] = None) -> dict:
        """Unified Phase 7 payload: folders (categories), saved products (enriched
        for Phase 3/4 cards), followed competitors, recent alerts feed, and alert rules."""
        import notify as _notify
        p = self._ph()
        cats = self.list_categories(int(user_id))
        cat_items = cats.get("items") or {}

        # Saved winning products
        win_rows = self.list_winning_products(user_id=scope_user_id)
        products_out = []
        pkeys = []
        for w in win_rows:
            wid = int(w["id"])
            pk = str(w.get("product_key") or "")
            if pk:
                pkeys.append(pk)
            rep_ad = None
            if w.get("ad_id"):
                ad_rows = self._query(
                    f"SELECT * FROM meta_ads WHERE ad_id = {p} LIMIT 1", (str(w["ad_id"]),)
                )
                if ad_rows:
                    rep_ad = dict(ad_rows[0])
            w_copy = dict(w)
            w_copy["category_ids"] = cat_items.get(f"winning:{wid}", [])
            if rep_ad:
                w_copy["ad"] = rep_ad
            products_out.append(w_copy)

        # Followed competitors
        comp_rows = self.list_competitors(user_id=scope_user_id)
        comps_out = []
        target_domains = []
        for c in comp_rows:
            cid = int(c["id"])
            c_copy = dict(c)
            c_copy["category_ids"] = cat_items.get(f"target:{cid}", [])
            if str(c.get("type") or "").lower() == "domain" and c.get("target_value"):
                target_domains.append(str(c["target_value"]).strip().lower())
            comps_out.append(c_copy)

        # Recent alerts feed: combine Telegram alert log + recent ad_events on saved/watched items
        alerts = []
        for al in (_notify.alert_log(self) or [])[:8]:
            alerts.append({
                "kind": str(al.get("kind") or "telegram"),
                "title": str(al.get("title") or "تنبيه تيليغرام"),
                "at": str(al.get("at") or ""),
                "ok": bool(al.get("ok", True)),
                "source": "telegram",
            })

        ev_where = []
        ev_params: list = []
        if pkeys:
            ev_where.append(f"product_key IN ({', '.join([p] * len(pkeys))})")
            ev_params.extend(pkeys)
        if target_domains:
            ev_where.append(f"LOWER(store_domain) IN ({', '.join([p] * len(target_domains))})")
            ev_params.extend(target_domains)
        if ev_where:
            ev_rows = self._query(
                f"SELECT event, event_at, page_name, store_domain, ad_id, body "
                f"FROM ad_events WHERE ({' OR '.join(ev_where)}) "
                f"ORDER BY event_at DESC LIMIT 12",
                tuple(ev_params),
            )
            for er in ev_rows:
                ev_type = str(er.get("event") or "")
                who = er.get("store_domain") or er.get("page_name") or "متجر"
                snippet = str(er.get("body") or "").strip().splitlines()
                prod_hint = snippet[0][:40] if snippet else ""
                if ev_type == "stopped":
                    title = f"{who} حبس إعلان" + (f" ({prod_hint})" if prod_hint else "")
                elif ev_type == "resumed":
                    title = f"{who} رجع إعلان بعد توقف" + (f" ({prod_hint})" if prod_hint else "")
                else:
                    title = f"{who} أطلق إعلان جديد" + (f" ({prod_hint})" if prod_hint else "")
                alerts.append({
                    "kind": ev_type or "launched",
                    "title": title,
                    "at": str(er.get("event_at") or ""),
                    "ad_id": str(er.get("ad_id") or ""),
                    "store_domain": str(er.get("store_domain") or ""),
                    "source": "event",
                })

        alerts.sort(key=lambda x: str(x.get("at") or ""), reverse=True)

        niches = self._query(
            "SELECT slug, name_ar FROM niches WHERE enabled = 1 ORDER BY name_ar ASC"
        )

        return {
            "folders": cats.get("categories") or [],
            "items_map": cat_items,
            "products": products_out,
            "competitors": comps_out,
            "alerts": alerts[:15],
            "rules": self.get_alert_rules(int(user_id)),
            "niches": [{"slug": r["slug"], "name": r["name_ar"] or r["slug"]} for r in niches],
        }

    # ── product groups (same advertiser + same product) ───────────────────
    _GROUP_ORDER = {
        "longest_running": "max_days DESC, active DESC",
        "newest_launch": "last_launch DESC",
        "most_collated": "ads_count DESC, active DESC",
        "collected_at": "last_collected DESC",
        "biggest_page": "page_ads DESC, ads_count DESC",
        "hunter": "hunter DESC, active DESC",
        # Foreign market: strong abroad and not yet in Algeria first.
        "opportunity": (
            "COALESCE((SELECT CASE s.state WHEN 'comeback' THEN 3 WHEN 'scaling' THEN 3 "
            "WHEN 'winner' THEN 3 WHEN 'passed' THEN 2 WHEN 'testing' THEN 1 ELSE 0 END "
            "FROM global_product_states s WHERE s.product_key = meta_ads.product_key), 0) * 3 + "
            "COALESCE((SELECT CASE WHEN m.dz_stores = 0 THEN 2 WHEN m.dz_stores <= 2 THEN 1 ELSE 0 END "
            "FROM global_dz_match m WHERE m.product_key = meta_ads.product_key "
            "AND m.counted_at IS NOT NULL), 1) DESC, active DESC, ads_count DESC"),
    }
    # Foreign product presence in Algeria (filter values -> condition).
    _DZ_PRESENCE = {
        "none": "dz_stores = 0",
        "few": "dz_stores BETWEEN 1 AND 2",
        "many": "dz_stores >= 3",
    }
    _PAGE_STATS_JOIN = ("LEFT JOIN entity_stats es ON es.ent_kind = 'page' "
                        "AND es.ent_key = meta_ads.page_id")

    # ── precomputed product summary (the default grouped view) ────────────
    # One row per product with the same numbers get_ad_groups computes, over
    # the ads the default view shows (Algerian bank, allowed CTA, has a store).
    # Saving an ad refreshes its product row on the next read; bulk changes
    # (status check, purge, CTA setting…) rebuild the table in the background,
    # and until that finishes the view falls back to the live GROUP BY, so the
    # numbers shown are never older than the ads table.
    _SUMMARY_ORDER = {
        "longest_running": "pg.max_days DESC, pg.active DESC",
        "newest_launch": "pg.last_launch DESC",
        "most_collated": "pg.ads_count DESC, pg.active DESC",
        "collected_at": "pg.last_collected DESC",
        "biggest_page": "page_ads DESC, pg.ads_count DESC",
        "hunter": "pg.hunter DESC, pg.active DESC",
    }
    _SUMMARY_COLS = ("product_key, ads_count, active, first_launch, last_launch, texts, "
                     "max_days, last_collected, page_id, hunter")
    _SUMMARY_SELECT = (
        "SELECT product_key, COUNT(*), SUM(is_active), MIN(start_date), MAX(start_date), "
        "COUNT(DISTINCT body), MAX(days_active), MAX(collected_at), MAX(page_id), "
        "MAX(COALESCE(hunter_score, 0)) FROM meta_ads ")
    SUMMARY_MAX_AGE_S = float(os.environ.get("GROUP_SUMMARY_MAX_AGE", "900"))
    _groups_lock = threading.Lock()

    def _summary_state(self) -> dict:
        st = getattr(self, "_gs", None)
        if st is None:
            # Fresh process: whatever the table holds may predate this run.
            st = self._gs = {"stale": True, "gen": 0, "dirty": set(), "built": 0.0,
                             "building": False}
        return st

    def mark_groups_dirty(self, *keys) -> None:
        """These products changed (an ad was saved): refresh them on next read."""
        st = self._summary_state()
        with self._groups_lock:
            st["dirty"].update(k for k in keys if k)

    def mark_groups_stale(self) -> None:
        """Many ads changed: the whole summary needs a rebuild."""
        st = self._summary_state()
        with self._groups_lock:
            st["stale"] = True
            st["gen"] += 1

    @staticmethod
    def _is_default_view(filters: dict) -> bool:
        """Only the default listing (stores only, no other filter) is summarised."""
        if not filters.get("stores_only"):
            return False
        if str(filters.get("market") or "dz").lower() != "dz":
            return False
        return not any(v for k, v in filters.items() if k not in ("stores_only", "market"))

    def can_use_group_summary(self, filters: dict) -> bool:
        return self._is_default_view(filters) and not self._summary_state()["stale"]

    def _summary_ready(self, filters: dict) -> bool:
        """True when the summary can answer this request (refreshing the
        products saved since the last read first). Kicks off a background
        rebuild when the summary is stale or old."""
        if not self._is_default_view(filters):
            return False
        st = self._summary_state()
        if st["stale"] or time.monotonic() - st["built"] > self.SUMMARY_MAX_AGE_S:
            self._start_group_rebuild()
        if st["stale"]:
            return False
        with self._groups_lock:
            keys, st["dirty"] = st["dirty"], set()
        if len(keys) > 5000:          # a huge burst: cheaper to rebuild everything
            self.mark_groups_stale()
            self._start_group_rebuild()
            return False
        if keys:
            try:
                self._refresh_group_keys(sorted(keys))
            except Exception as exc:  # noqa: BLE001
                logger.warning("product summary refresh failed: %s", exc)
                with self._groups_lock:
                    st["dirty"].update(keys)
                return False
        return True

    def _summary_write(self, delete_sql: str, insert_sql: str, params: tuple) -> None:
        """Replace summary rows in one transaction (readers see old or new, never half)."""
        conn = self._connect()
        try:
            cur = conn.cursor()
            if self.is_postgres:
                cur.execute("BEGIN")
            try:
                cur.execute(delete_sql, params[:delete_sql.count(self._ph())])
                cur.execute(insert_sql, params[delete_sql.count(self._ph()):])
                cur.execute("COMMIT") if self.is_postgres else conn.commit()
            except Exception:
                cur.execute("ROLLBACK") if self.is_postgres else conn.rollback()
                raise
        finally:
            conn.close()

    def _refresh_group_keys(self, keys: list[str]) -> None:
        p = self._ph()
        base, base_params = self._build_ads_filter(stores_only=True)
        for i in range(0, len(keys), 400):
            chunk = keys[i:i + 400]
            in_list = ", ".join([p] * len(chunk))
            with self._groups_lock_rw():
                self._summary_write(
                    f"DELETE FROM product_groups WHERE product_key IN ({in_list})",
                    f"INSERT INTO product_groups ({self._SUMMARY_COLS}) {self._SUMMARY_SELECT}"
                    f"{base} AND product_key IN ({in_list}) GROUP BY product_key",
                    tuple(chunk) + tuple(base_params) + tuple(chunk))
        self._refresh_states(keys)

    def rebuild_group_summary(self) -> bool:
        """Recompute the whole summary. Returns True when it is now current."""
        st = self._summary_state()
        with self._groups_lock:
            gen = st["gen"]
            st["dirty"] = set()       # a full rebuild covers everything saved so far
        t0 = time.perf_counter()
        base, base_params = self._build_ads_filter(stores_only=True)
        with self._groups_lock_rw():
            self._summary_write(
                "DELETE FROM product_groups",
                f"INSERT INTO product_groups ({self._SUMMARY_COLS}) {self._SUMMARY_SELECT}"
                f"{base} AND product_key IS NOT NULL GROUP BY product_key",
                tuple(base_params))
        self._refresh_states(None)
        with self._groups_lock:
            st["built"] = time.monotonic()
            if st["gen"] == gen:      # nothing went stale while we were building
                st["stale"] = False
                current = True
            else:
                current = False
        logger.info("product summary rebuilt in %.0f ms (current=%s)",
                    (time.perf_counter() - t0) * 1000, current)
        return current

    # ── product lifecycle state (lifecycle.py) ────────────────────────────
    _STATE_DDL = (
        ("new_7d", "INTEGER"), ("new_30d", "INTEGER"), ("stopped_7d", "INTEGER"),
        ("last_stop", "TEXT"), ("comeback_at", "TEXT"), ("comeback_days", "INTEGER"),
        ("state", "TEXT"), ("state_since", "TEXT"), ("state_reason", "TEXT"),
        # lifecycle.restock: tested, stopped, imported, relaunched the same ads.
        ("restock_at", "TEXT"), ("restock_reason", "TEXT"),
    )

    def product_lifecycle_stats(self, keys: Optional[list[str]] = None,
                                today: Optional[date] = None,
                                market: str = "dz") -> dict[str, dict]:
        """Per-product counters for ``lifecycle.state``. Read-only.

        Same ads as the product summary (stores only, dz). ``keys=None`` reads
        every product. Also returns page_name / store_domain / hunter so a
        report can show them."""
        import lifecycle
        today = today or algeria_today()
        d7 = (today - timedelta(days=7)).isoformat()
        d30 = (today - timedelta(days=30)).isoformat()
        d_back = (today - timedelta(days=lifecycle.COMEBACK_WINDOW + 1)).isoformat()
        p = self._ph()
        mkt = "global" if str(market).lower() == "global" else "dz"
        base, base_params = self._build_ads_filter(stores_only=True, market=mkt)
        select = (
            f"SELECT product_key, SUM(is_active) AS active, COUNT(*) AS ads_count, "
            f"MIN(start_date) AS first_launch, MAX(start_date) AS last_launch, "
            f"MAX(days_active) AS max_days, "
            f"SUM(CASE WHEN start_date >= {p} THEN 1 ELSE 0 END) AS new_7d, "
            f"SUM(CASE WHEN start_date >= {p} THEN 1 ELSE 0 END) AS new_30d, "
            f"SUM(CASE WHEN is_active = 0 AND stopped_at >= {p} THEN 1 ELSE 0 END) AS stopped_7d, "
            f"MAX(stopped_at) AS last_stop, MAX(page_name) AS page_name, "
            f"MAX(store_domain) AS store_domain, MAX(COALESCE(hunter_score, 0)) AS hunter "
            f"FROM meta_ads {base} ")
        ev_sql = (f"SELECT product_key, event, event_at, detail FROM ad_events "
                  f"WHERE market = '{mkt}' AND event IN ('launched', 'resumed') AND event_at >= {p} ")
        chunks = [None] if keys is None else [keys[i:i + 400] for i in range(0, len(keys), 400)]
        out: dict[str, dict] = {}
        events: list[dict] = []
        for chunk in chunks:
            if chunk is None:
                rows = self._query(select + "AND product_key IS NOT NULL GROUP BY product_key",
                                   (d7, d30, d7, *base_params))
                events += self._query(ev_sql + "AND product_key IS NOT NULL", (d_back,))
            elif chunk:
                in_list = ", ".join([p] * len(chunk))
                rows = self._query(select + f"AND product_key IN ({in_list}) GROUP BY product_key",
                                   (d7, d30, d7, *base_params, *chunk))
                events += self._query(ev_sql + f"AND product_key IN ({in_list})", (d_back, *chunk))
            else:
                rows = []
            for r in rows:
                r["comeback_at"], r["comeback_days"] = "", 0
                out[r["product_key"]] = r
        # Latest real comeback per product: a relaunch (new ad after all were
        # stopped) or a resumed ad, after a pause long enough to be a restock.
        for e in events:
            row = out.get(e.get("product_key"))
            if row is not None:
                _apply_comeback(row, e)
        return out

    def product_restocks(self, keys: Optional[list[str]] = None,
                         today: Optional[date] = None) -> dict[str, dict]:
        """lifecycle.restock per product (only products that have one).
        ``keys=None`` reads every product with ads launched on 2+ days."""
        import lifecycle
        today = today or algeria_today()
        p = self._ph()
        base, base_params = self._build_ads_filter(stores_only=True)
        select = ("SELECT product_key, start_date, days_active, is_active, stopped_at, "
                  f"creative_key FROM meta_ads {base} ")
        rows: list[dict] = []
        if keys is None:
            rows = self._query(
                select + "AND product_key IN (SELECT product_key FROM product_groups "
                         "WHERE ads_count >= 2 AND last_launch > first_launch)",
                tuple(base_params))
        else:
            for i in range(0, len(keys), 400):
                chunk = keys[i:i + 400]
                rows += self._query(select + f"AND product_key IN ({', '.join([p] * len(chunk))})",
                                    (*base_params, *chunk))
        by_key: dict[str, list] = {}
        for r in rows:
            by_key.setdefault(str(r.get("product_key") or ""), []).append(r)
        out: dict[str, dict] = {}
        for pkey, ads in by_key.items():
            if pkey and len(ads) >= 2:
                found = lifecycle.restock(ads, today)
                if found:
                    out[pkey] = found
        return out

    def _refresh_states(self, keys: Optional[list[str]]) -> None:
        """Write lifecycle state into product_groups for these products (all
        when ``keys`` is None). A failure only leaves the state empty."""
        try:
            import lifecycle
            today = algeria_today()
            stats = self.product_lifecycle_stats(keys, today)
            restocks = self.product_restocks(keys, today)
            cols = [c for c, _ in self._STATE_DDL]
            rows = []
            for pkey, s in stats.items():
                st = lifecycle.state(s, today)
                rs = restocks.get(pkey) or {}
                rows.append((int(s.get("new_7d") or 0), int(s.get("new_30d") or 0),
                             int(s.get("stopped_7d") or 0), s.get("last_stop") or "",
                             s.get("comeback_at") or "", int(s.get("comeback_days") or 0),
                             st["code"], st["since"], st["reason"],
                             rs.get("at") or "", rs.get("reason") or "", pkey))
            if not rows:
                return
            conn = self._connect()
            try:
                cur = conn.cursor()
                if self.is_postgres:
                    from psycopg2.extras import execute_values
                    casts = ["int", "int", "int", "text", "text", "int", "text", "text", "text",
                             "text", "text"]
                    sets = ", ".join(f"{c} = v.{c}::{t}" for c, t in zip(cols, casts))
                    execute_values(
                        cur, f"UPDATE product_groups AS pg SET {sets} FROM (VALUES %s) "
                             f"AS v({', '.join(cols)}, product_key) "
                             f"WHERE pg.product_key = v.product_key", rows, page_size=1000)
                else:
                    sets = ", ".join(f"{c} = ?" for c in cols)
                    cur.executemany(f"UPDATE product_groups SET {sets} WHERE product_key = ?", rows)
                conn.commit()
            finally:
                conn.close()
        except Exception as exc:  # noqa: BLE001
            logger.warning("product state refresh failed: %s", exc)

    GLOBAL_STATES_MAX_AGE_S = 120

    def refresh_global_states(self, force: bool = False) -> int:
        """Recompute the lifecycle state of every foreign-market product.
        Skipped when done less than GLOBAL_STATES_MAX_AGE_S ago (unless
        ``force``). Returns the number of products written."""
        now = time.monotonic()
        last = getattr(self, "_global_states_at", None)
        if not force and last is not None and now - last < self.GLOBAL_STATES_MAX_AGE_S:
            return 0
        self._global_states_at = now
        try:
            import lifecycle
            today = algeria_today()
            stats = self.product_lifecycle_stats(None, today, market="global")
            rows = []
            for pkey, s in stats.items():
                st = lifecycle.state(s, today)
                rows.append((pkey, st["code"], st["since"], st["reason"]))
            # Unchanged: no write (a write empties the read cache).
            current = {(r["product_key"], r["state"], r["state_since"], r["state_reason"])
                       for r in self._query("SELECT product_key, state, state_since, state_reason "
                                            "FROM global_product_states")}
            if current == set(rows):
                return 0
            self._write_global_states(rows)
            return len(rows)
        except Exception as exc:  # noqa: BLE001
            self._global_states_at = None
            logger.warning("foreign product state refresh failed: %s", exc)
            return 0

    # ── foreign products in Algeria (dz_match.py) ──────────────────────────
    def dz_match_pending(self, limit: int = 15, max_tries: int = 3) -> list[dict]:
        """Foreign products not named yet, strongest first, each with the
        richest text of its ads."""
        p = self._ph()
        rows = self._query(
            f"SELECT s.product_key FROM global_product_states s "
            f"LEFT JOIN global_dz_match m ON m.product_key = s.product_key "
            f"WHERE m.product_key IS NULL OR (m.named_at IS NULL AND COALESCE(m.tries, 0) < {p}) "
            f"ORDER BY CASE s.state WHEN 'comeback' THEN 0 WHEN 'scaling' THEN 0 WHEN 'winner' THEN 0 "
            f"WHEN 'passed' THEN 1 WHEN 'testing' THEN 2 ELSE 3 END, s.product_key LIMIT {p}",
            (int(max_tries), int(limit)))
        out = []
        for r in rows:
            ad = self._query_one(
                f"SELECT product_key, body, page_name, store_domain, link_url, country FROM meta_ads "
                f"WHERE product_key = {p} AND market = 'global' ORDER BY LENGTH(COALESCE(body, '')) DESC LIMIT 1",
                (r["product_key"],))
            if ad:
                out.append(ad)
        return out

    def dz_match_save_terms(self, product_key: str, name: str, terms: list[str]) -> None:
        p = self._ph()
        self._execute(f"DELETE FROM global_dz_match WHERE product_key = {p}", (product_key,))
        self._execute(
            f"INSERT INTO global_dz_match (product_key, name, terms, tries, named_at) VALUES ({p},{p},{p},0,{p})",
            (product_key, name[:120], json.dumps(terms, ensure_ascii=False), _now()))

    def dz_match_failed(self, product_key: str) -> None:
        p = self._ph()
        row = self._query_one(f"SELECT tries FROM global_dz_match WHERE product_key = {p}", (product_key,))
        if row:
            self._execute(f"UPDATE global_dz_match SET tries = COALESCE(tries, 0) + 1 WHERE product_key = {p}",
                          (product_key,))
        else:
            self._execute(f"INSERT INTO global_dz_match (product_key, tries) VALUES ({p}, 1)", (product_key,))

    def dz_match_to_count(self, max_age_hours: float = 24, limit: int = 40) -> list[dict]:
        """Named products never counted, or counted more than max_age_hours ago."""
        p = self._ph()
        old = (datetime.now(timezone.utc) - timedelta(hours=max_age_hours)).isoformat()
        return self._query(
            f"SELECT product_key, terms FROM global_dz_match WHERE named_at IS NOT NULL "
            f"AND (counted_at IS NULL OR counted_at < {p}) ORDER BY counted_at IS NOT NULL, counted_at LIMIT {p}",
            (old, int(limit)))

    def dz_presence(self, terms: list[str]) -> dict:
        """How many Algerian stores advertise any of these phrases."""
        p = self._ph()
        terms = [t for t in terms if t][:8]
        if not terms:
            return {"stores": 0, "ads": 0, "active": 0, "examples": []}
        like = "ILIKE" if self.is_postgres else "LIKE"
        cond = " OR ".join([f"body {like} {p}"] * len(terms))
        params = tuple("%" + t + "%" for t in terms)
        base = (f"FROM meta_ads WHERE (market IS NULL OR market = 'dz') AND store_domain IS NOT NULL "
                f"AND store_domain <> '' AND ({cond})")
        rows = self._query(
            f"SELECT store_domain, COUNT(*) AS ads, SUM(CASE WHEN is_active = 1 THEN 1 ELSE 0 END) AS active "
            f"{base} GROUP BY store_domain ORDER BY active DESC, ads DESC", params)
        return {"stores": len(rows), "ads": sum(int(r["ads"] or 0) for r in rows),
                "active": sum(int(r["active"] or 0) for r in rows),
                "examples": [r["store_domain"] for r in rows[:3]]}

    def dz_match_save_counts(self, product_key: str, res: dict) -> None:
        p = self._ph()
        self._execute(
            f"UPDATE global_dz_match SET dz_stores = {p}, dz_ads = {p}, dz_active = {p}, dz_examples = {p}, "
            f"counted_at = {p} WHERE product_key = {p}",
            (int(res["stores"]), int(res["ads"]), int(res["active"]),
             json.dumps(res["examples"], ensure_ascii=False), _now(), product_key))

    def dz_match_for(self, keys: list[str]) -> dict:
        """{product_key: {name, terms, stores, ads, active, examples}} (counted ones,
        and named-but-not-counted ones with stores None)."""
        if not keys:
            return {}
        p = self._ph()
        out = {}
        for r in self._query(f"SELECT * FROM global_dz_match WHERE product_key IN ({', '.join([p] * len(keys))})",
                             tuple(keys)):
            if not r.get("named_at"):
                out[r["product_key"]] = {"pending": int(r.get("tries") or 0) < 3, "failed": int(r.get("tries") or 0) >= 3}
                continue
            out[r["product_key"]] = {
                "name": r.get("name") or "", "terms": _json_list(r.get("terms")),
                "stores": r.get("dz_stores") if r.get("counted_at") else None,
                "ads": int(r.get("dz_ads") or 0), "active": int(r.get("dz_active") or 0),
                "examples": _json_list(r.get("dz_examples")),
                "counted_at": r.get("counted_at") or "",
            }
        return out

    # ── foreign product alerts (Telegram) ─────────────────────────────────
    def global_alert_candidates(self, states: tuple = ("scaling", "comeback")) -> list[dict]:
        """Foreign products now in one of ``states`` with no alert sent yet for it."""
        p = self._ph()
        return self._query(
            f"SELECT s.product_key, s.state, s.state_reason FROM global_product_states s "
            f"LEFT JOIN global_alerts a ON a.product_key = s.product_key AND a.state = s.state "
            f"WHERE s.state IN ({', '.join([p] * len(states))}) AND a.product_key IS NULL "
            f"ORDER BY s.product_key", tuple(states))

    def global_alert_sent(self, rows: list[tuple]) -> None:
        p = self._ph()
        now = _now()
        for key, state in rows:
            self._execute(f"DELETE FROM global_alerts WHERE product_key = {p} AND state = {p}", (key, state))
            self._execute(f"INSERT INTO global_alerts (product_key, state, sent_at) VALUES ({p},{p},{p})",
                          (key, state, now))

    @_invalidates_cache
    def _write_global_states(self, rows: list[tuple]) -> None:
        p = self._ph()
        conn = self._connect()
        try:
            cur = conn.cursor()
            if self.is_postgres:
                cur.execute("BEGIN")
            try:
                cur.execute("DELETE FROM global_product_states")
                if rows:
                    if self.is_postgres:
                        from psycopg2.extras import execute_values
                        execute_values(cur, "INSERT INTO global_product_states "
                                            "(product_key, state, state_since, state_reason) VALUES %s",
                                       rows, page_size=1000)
                    else:
                        cur.executemany(f"INSERT INTO global_product_states "
                                        f"(product_key, state, state_since, state_reason) "
                                        f"VALUES ({p},{p},{p},{p})", rows)
                cur.execute("COMMIT") if self.is_postgres else conn.commit()
            except Exception:
                cur.execute("ROLLBACK") if self.is_postgres else conn.rollback()
                raise
        finally:
            conn.close()

    def _groups_lock_rw(self):
        """Serialises summary writers in this process (full rebuild vs per-key refresh)."""
        lock = getattr(self, "_gw_lock", None)
        if lock is None:
            lock = self._gw_lock = threading.Lock()
        return lock

    def _start_group_rebuild(self) -> None:
        st = self._summary_state()
        with self._groups_lock:
            if st["building"]:
                return
            st["building"] = True

        def run():
            try:
                for _ in range(3):    # retry if ads went stale mid-build
                    if self.rebuild_group_summary():
                        break
            except Exception as exc:  # noqa: BLE001
                logger.warning("product summary rebuild failed: %s", exc)
            finally:
                with self._groups_lock:
                    st["building"] = False
        threading.Thread(target=run, name="group-summary", daemon=True).start()

    def get_ad_groups(self, limit: int = 60, offset: int = 0, sort_by: str = "collected_at",
                      **filters) -> list[dict]:
        """One item per product: a representative ad plus a ``group`` summary.

        Filters are the same as :meth:`get_ads` and apply to the ads before
        grouping, so counts reflect only the matching ads.
        """
        p = self._ph()
        clause, params = self._build_ads_filter(**filters)
        if self._summary_ready(filters):
            # Default view: read the precomputed product summary (an indexed
            # ORDER BY … LIMIT) instead of grouping the whole ads table.
            order = (self._price_order("pg", sort_by == "price_desc") if sort_by in ("price_desc", "price_asc")
                     else self._SUMMARY_ORDER.get(sort_by, self._SUMMARY_ORDER["collected_at"]))
            groups = self._query(
                f"SELECT pg.*, COALESCE(es.ent_ads, -1) AS page_ads FROM product_groups pg "
                f"LEFT JOIN entity_stats es ON es.ent_kind = 'page' AND es.ent_key = pg.page_id "
                f"ORDER BY {order}, pg.product_key LIMIT {p} OFFSET {p}", (limit, offset))
        else:
            order = (self._price_order("meta_ads", sort_by == "price_desc")
                     if sort_by in ("price_desc", "price_asc")
                     else self._GROUP_ORDER.get(sort_by, self._GROUP_ORDER["collected_at"]))
            groups = self._query(
                f"SELECT product_key, COUNT(*) AS ads_count, SUM(is_active) AS active, "
                f"MIN(start_date) AS first_launch, MAX(start_date) AS last_launch, "
                f"COUNT(DISTINCT body) AS texts, MAX(days_active) AS max_days, "
                f"MAX(collected_at) AS last_collected, MAX(COALESCE(es.ent_ads, -1)) AS page_ads, "
                f"MAX(COALESCE(hunter_score, 0)) AS hunter "
                f"FROM meta_ads {self._PAGE_STATS_JOIN} {clause} GROUP BY product_key "
                f"ORDER BY {order}, product_key LIMIT {p} OFFSET {p}",
                tuple(params) + (limit, offset))
        if not groups:
            return []
        keys = [g["product_key"] for g in groups]
        in_list = ", ".join([p] * len(keys))
        joiner = " AND " if clause else "WHERE "
        rows = self._query(
            f"SELECT * FROM meta_ads {clause}{joiner}product_key IN ({in_list})",
            tuple(params) + tuple(keys))
        # Representative: an active ad first, then the most recently launched.
        best: dict = {}
        last_stop: dict = {}  # last day any ad of the product was seen running
        for r in rows:
            k = r["product_key"]
            stop = str(r.get("stopped_at") or r.get("last_seen_active") or "")
            if stop > last_stop.get(k, ""):
                last_stop[k] = stop
            rank = (int(r.get("is_active") or 0), r.get("start_date") or "", r.get("collected_at") or "")
            if k not in best or rank > best[k][0]:
                best[k] = (rank, r)
        out = []
        for g in groups:
            ad = dict(best[g["product_key"]][1])
            try:
                ad["publisher_platforms"] = json.loads(ad.get("publisher_platforms") or "[]")
            except Exception:
                ad["publisher_platforms"] = []
            ad["group"] = {
                "key": g["product_key"],
                "count": int(g["ads_count"] or 0),
                "active": int(g["active"] or 0),
                "first_launch": g["first_launch"] or "",
                "last_launch": g["last_launch"] or "",
                "texts": int(g["texts"] or 0),
                "max_days": int(g["max_days"] or 0),
                "last_stopped": last_stop.get(g["product_key"], ""),
            }
            out.append(ad)
        self._attach_states(out, keys, market=str(filters.get("market") or "dz"))
        # A product group can be found by several keywords: expose the union so
        # the grouped card shows every keyword behind it.
        if keys:
            in_list = ", ".join([p] * len(keys))
            kmap: dict = {}
            for r in self._query(
                    f"SELECT m.product_key AS pk, ak.keyword AS kw FROM ad_keywords ak "
                    f"JOIN meta_ads m ON m.ad_id = ak.ad_id "
                    f"WHERE m.product_key IN ({in_list}) "
                    f"GROUP BY m.product_key, ak.keyword ORDER BY ak.keyword",
                    tuple(keys)):
                kmap.setdefault(str(r["pk"]), []).append(str(r["kw"]))
            for ad in out:
                gk = kmap.get(str(ad["group"]["key"]))
                if not gk and (ad.get("query") or "").strip():
                    gk = [str(ad["query"]).strip()]
                ad["keywords"] = gk or []
                ad["group"]["keywords"] = ad["keywords"]
        return self.attach_niches(out)

    def _attach_states(self, items: list[dict], keys: list[str], market: str = "dz") -> None:
        """Put the lifecycle state of each product on its card: group.state =
        {code, badge, label, since, reason}, empty code when not computed yet."""
        import lifecycle
        states: dict = {}
        if keys:
            p = self._ph()
            try:
                for r in self._query(
                        f"SELECT product_key, state, state_since, state_reason"
                        f"{'' if market.lower() == 'global' else ', restock_at, restock_reason'} FROM "
                        f"{'global_product_states' if market.lower() == 'global' else 'product_groups'} "
                        f"WHERE product_key IN ({', '.join([p] * len(keys))})", tuple(keys)):
                    states[str(r["product_key"])] = r
            except Exception as exc:  # noqa: BLE001
                logger.warning("product state read failed: %s", exc)
        profiles: dict = {}
        if keys and market.lower() != "global":
            try:
                for r in self._query(
                        f"SELECT product_key, ptype, problem, behavior, season FROM product_profiles "
                        f"WHERE ptype IS NOT NULL AND product_key IN ({', '.join([p] * len(keys))})",
                        tuple(keys)):
                    profiles[str(r["product_key"])] = r
            except Exception as exc:  # noqa: BLE001
                logger.warning("product profile read failed: %s", exc)
        for ad in items:
            r = states.get(str((ad.get("group") or {}).get("key") or "")) or {}
            code = str(r.get("state") or "")
            code = code if code in lifecycle.BADGES else ""
            ad.setdefault("group", {})["state"] = {
                "code": code,
                "badge": lifecycle.BADGES.get(code, ""),
                "label": lifecycle.LABELS_AR.get(code, ""),
                "since": str(r.get("state_since") or ""),
                "reason": str(r.get("state_reason") or ""),
            }
            pr = profiles.get(str((ad.get("group") or {}).get("key") or ""))
            if pr:
                import product_profile as _pp
                ad["group"]["profile"] = {
                    "type": pr["ptype"], "type_label": _pp.TYPES.get(pr["ptype"], ""),
                    "problem": pr.get("problem") or "",
                    "behavior": pr.get("behavior") or "",
                    "behavior_label": _pp.BEHAVIORS.get(pr.get("behavior") or "", ""),
                    "season_label": _pp.SEASONS.get(pr.get("season") or "", ""),
                }
            if r.get("restock_at"):
                ad["group"]["restock"] = {"at": str(r.get("restock_at")),
                                          "badge": lifecycle.RESTOCK_BADGE,
                                          "label": lifecycle.RESTOCK_LABEL,
                                          "reason": str(r.get("restock_reason") or "")}

    def count_ad_groups(self, **filters) -> int:
        if self._summary_ready(filters):
            sql, params = "SELECT COUNT(*) AS c FROM product_groups", []
        else:
            clause, params = self._build_ads_filter(**filters)
            sql = f"SELECT COUNT(DISTINCT product_key) AS c FROM meta_ads {clause}"

        def run() -> int:
            row = self._query_one(sql, tuple(params))
            return int(row["c"]) if row else 0
        return self._cached(("count", sql, tuple(params)), run)

    def get_group_ads(self, product_key: str, user_id: Optional[int] = None,
                      limit: int = 500, market: str = "dz") -> list[dict]:
        """All ads of one product group (newest launch first)."""
        p = self._ph()
        clause, params = self._build_ads_filter(user_id=user_id, market=market)
        joiner = " AND " if clause else "WHERE "
        rows = self._query(
            f"SELECT * FROM meta_ads {clause}{joiner}product_key = {p} "
            f"ORDER BY is_active DESC, start_date DESC LIMIT {int(limit)}",
            tuple(params) + (product_key,))
        for r in rows:
            try:
                r["publisher_platforms"] = json.loads(r.get("publisher_platforms") or "[]")
            except Exception:
                r["publisher_platforms"] = []
        return self.attach_niches(self.attach_keywords(rows))

    def ad_platforms(self, user_id: Optional[int] = None) -> list[dict]:
        """Store platforms that hold ads, with their ad counts (platform filter list)."""
        clause, params = self._build_ads_filter(stores_only=True, user_id=user_id)
        expr = self._platform_expr()
        extra = f" AND {expr} IS NOT NULL AND {expr} <> ''"
        sql = (f"SELECT {expr} AS platform, COUNT(*) AS n FROM meta_ads {clause}{extra} "
               f"GROUP BY 1 ORDER BY n DESC")
        rows = self._query(sql, tuple(params))
        return [{"platform": r["platform"], "count": int(r["n"] or 0)} for r in rows]

    def count_ads(self, search: str = "", stores_only: bool = False,
                  query: str = "", store_domain: str = "",
                  page_id: str = "", preset: str = "", active_only: bool = False,
                  start_date_min: str = "", start_date_max: str = "",
                  min_days_active: int = 0, target_id: Optional[int] = None,
                  user_id: Optional[int] = None, min_product_ads: int = 0,
                  keywords: Optional[list[str]] = None,
                  niches: Optional[list[str]] = None, market: str = "dz",
                  price_min: int = 0, price_max: int = 0, price_state: str = "",
                  found_via: str = "", pixel_network: bool = False, platform: str = "",
                  states: Optional[list[str]] = None, country: str = "",
                  dz_presence: str = "", profile: Optional[dict] = None,
                  found_job_id: Optional[int] = None) -> int:
        clause, params = self._build_ads_filter(
            search=search, stores_only=stores_only, query=query,
            store_domain=store_domain, page_id=page_id, preset=preset,
            active_only=active_only, start_date_min=start_date_min,
            start_date_max=start_date_max, min_days_active=min_days_active,
            target_id=target_id, user_id=user_id, min_product_ads=min_product_ads,
            keywords=keywords, niches=niches, market=market,
            price_min=price_min, price_max=price_max, price_state=price_state,
            found_via=found_via, pixel_network=pixel_network, platform=platform,
            states=states, country=country, dz_presence=dz_presence, profile=profile,
            found_job_id=found_job_id,
        )
        filters = dict(search=search, stores_only=stores_only, query=query,
                       store_domain=store_domain, page_id=page_id, preset=preset,
                       active_only=active_only, start_date_min=start_date_min,
                       start_date_max=start_date_max, min_days_active=min_days_active,
                       target_id=target_id, user_id=user_id, min_product_ads=min_product_ads,
                       keywords=keywords, niches=niches, market=market,
                       price_min=price_min, price_max=price_max, price_state=price_state,
                       found_via=found_via, pixel_network=pixel_network, platform=platform,
                       states=states, country=country, dz_presence=dz_presence, profile=profile)
        if self._summary_ready(filters):
            # Default view: the summary already counts every grouped ad; only
            # ads without a product key (none normally) are counted live.
            sql = (f"SELECT (SELECT COALESCE(SUM(ads_count), 0) FROM product_groups) + "
                   f"(SELECT COUNT(*) FROM meta_ads {clause} AND product_key IS NULL) AS c")
        else:
            sql = f"SELECT COUNT(*) AS c FROM meta_ads {clause}"

        def run() -> int:
            row = self._query_one(sql, tuple(params))
            return int(row["c"]) if row else 0
        return self._cached(("count", sql, tuple(params)), run)

    def get_queries(self) -> list[dict]:
        sql = ("SELECT query, COUNT(*) AS total_ads, "
               "SUM(CASE WHEN store_domain != '' AND store_domain IS NOT NULL THEN 1 ELSE 0 END) AS store_ads, "
               "MAX(collected_at) AS last_run FROM meta_ads "
               "WHERE query != '' AND (market IS NULL OR market = 'dz') "
               "GROUP BY query ORDER BY last_run DESC LIMIT 100")
        return self._query(sql)

    def get_keywords_overview(self, user_id: Optional[int] = None,
                              limit: int = 300) -> list[dict]:
        """Per-keyword counters for the keyword filter bar (ads, store ads,
        winning ads, recent launches, last run)."""
        p = self._ph()
        where = ["ak.keyword <> ''", "(m.market IS NULL OR m.market = 'dz')"]
        params: list = []
        if user_id is not None:
            where.append(self._user_scope_sql(prefix="m."))
            params.extend(self._user_scope_params(user_id))
        clause = "WHERE " + " AND ".join(where)
        sql = (
            "SELECT ak.keyword AS keyword, COUNT(*) AS total_ads, "
            "SUM(CASE WHEN m.store_domain != '' AND m.store_domain IS NOT NULL THEN 1 ELSE 0 END) AS store_ads, "
            "SUM(CASE WHEN m.days_active >= 5 AND m.is_active = 1 THEN 1 ELSE 0 END) AS winning, "
            "SUM(CASE WHEN m.days_active <= 3 AND m.is_active = 1 THEN 1 ELSE 0 END) AS fresh, "
            "MAX(m.collected_at) AS last_run "
            f"FROM ad_keywords ak JOIN meta_ads m ON m.ad_id = ak.ad_id {clause} "
            f"GROUP BY ak.keyword ORDER BY total_ads DESC, ak.keyword LIMIT {int(limit)}"
        )
        return self._cached(("keywords", sql, tuple(params)),
                            lambda: self._query(sql, tuple(params)))

    def get_stores(self, search: str = "", user_id: Optional[int] = None) -> list[dict]:
        p = self._ph()
        where = ["store_domain != '' AND store_domain IS NOT NULL",
                 "(market IS NULL OR market = 'dz')"]
        params: list = []
        if search:
            where.append(f"store_domain LIKE {p}")
            params.append("%" + search + "%")
        cta_sql, cta_params = self._cta_clause()
        if cta_sql:
            where.append(cta_sql)
            params.extend(cta_params)
        if user_id is not None:
            where.append(self._user_scope_sql())
            params.extend(self._user_scope_params(user_id))
        sql = (f"SELECT store_domain, platform, COUNT(*) AS total_ads, "
               f"MAX(collected_at) AS last_seen FROM meta_ads "
               f"WHERE {' AND '.join(where)} "
               f"GROUP BY store_domain, platform ORDER BY total_ads DESC LIMIT 300")
        return self._query(sql, tuple(params))

    # ── foreign market side tab ───────────────────────────────────────────
    def global_stores(self, search: str = "", limit: int = 200) -> list[dict]:
        """Store domains collected in the foreign market, with ad counters."""
        p = self._ph()
        where = ["market = 'global' AND store_domain != '' AND store_domain IS NOT NULL"]
        params: list = []
        if search:
            where.append(f"store_domain LIKE {p}")
            params.append("%" + search + "%")
        return self._query(
            f"SELECT store_domain, COUNT(*) AS total_ads, SUM(is_active) AS active_ads, "
            f"MAX(collected_at) AS last_seen FROM meta_ads WHERE {' AND '.join(where)} "
            f"GROUP BY store_domain ORDER BY total_ads DESC LIMIT {int(limit)}", tuple(params))

    def get_stats(self, user_id: Optional[int] = None) -> dict:
        return self._cached(("stats", user_id), lambda: self._get_stats(user_id))

    def _get_stats(self, user_id: Optional[int] = None) -> dict:
        p = self._ph()
        total = self.count_ads(user_id=user_id)
        scope, scope_params = "", ()
        if user_id is not None:
            scope = " AND " + self._user_scope_sql()
            scope_params = tuple(self._user_scope_params(user_id))
        scope = " AND (market IS NULL OR market = 'dz')" + scope
        cta_sql, cta_params = self._cta_clause()
        if cta_sql:
            scope += " AND " + cta_sql
            scope_params = tuple(scope_params) + tuple(cta_params)
        stores = self._query_one(
            "SELECT COUNT(DISTINCT store_domain) AS c FROM meta_ads "
            "WHERE store_domain != '' AND store_domain IS NOT NULL" + scope, scope_params)
        last = self._query_one("SELECT MAX(collected_at) AS t FROM meta_ads WHERE 1=1" + scope, scope_params)
        if user_id is not None:
            tracked = self._query_one(f"SELECT COUNT(*) AS c FROM user_pages WHERE user_id={p}", (int(user_id),))
        else:
            tracked = self._query_one("SELECT COUNT(*) AS c FROM tracked_pages")
        return {
            "backend": "PostgreSQL" if self.is_postgres else "SQLite",
            "total_ads": total,
            "total_stores": int(stores["c"]) if stores and stores.get("c") else 0,
            "total_tracked_pages": int(tracked["c"]) if tracked and tracked.get("c") else 0,
            "last_collection": last["t"] if last else None,
        }

    # ── user categories (nested, many per item) ──────────────────────────
    CATEGORY_KINDS = ("target", "winning")
    MAX_CATEGORY_DEPTH = 4

    def list_categories(self, user_id: int) -> dict:
        """{categories: [...with counts], items: {kind: {item_id: [category ids]}}}."""
        p = self._ph()
        cats = self._query(f"SELECT id, name, color, parent_id, sort FROM categories WHERE user_id={p} "
                           f"ORDER BY sort, id", (int(user_id),))
        links = self._query(
            f"SELECT ci.category_id, ci.kind, ci.item_id FROM category_items ci "
            f"JOIN categories c ON c.id = ci.category_id WHERE c.user_id={p}", (int(user_id),))
        counts: dict = {}
        items: dict = {k: {} for k in self.CATEGORY_KINDS}
        for r in links:
            c = counts.setdefault(int(r["category_id"]), {k: 0 for k in self.CATEGORY_KINDS})
            if r["kind"] in c:
                c[r["kind"]] += 1
                items[r["kind"]].setdefault(str(int(r["item_id"])), []).append(int(r["category_id"]))
        for c in cats:
            c["counts"] = counts.get(int(c["id"]), {k: 0 for k in self.CATEGORY_KINDS})
        return {"categories": cats, "items": items}

    def _own_category(self, user_id: int, cid) -> Optional[dict]:
        if cid in (None, "", 0):
            return None
        p = self._ph()
        return self._query_one(f"SELECT * FROM categories WHERE id={p} AND user_id={p}",
                               (int(cid), int(user_id)))

    def _category_depth(self, user_id: int, cid: Optional[int]) -> int:
        depth, seen = 0, set()
        while cid and cid not in seen:
            seen.add(cid)
            row = self._own_category(user_id, cid)
            if not row:
                break
            depth += 1
            cid = row.get("parent_id")
        return depth

    def _category_descendants(self, user_id: int, cid: int) -> list[int]:
        p = self._ph()
        rows = self._query(f"SELECT id, parent_id FROM categories WHERE user_id={p}", (int(user_id),))
        kids: dict = {}
        for r in rows:
            kids.setdefault(r.get("parent_id"), []).append(int(r["id"]))
        out, stack = [], [int(cid)]
        while stack:
            c = stack.pop()
            out.append(c)
            stack.extend(kids.get(c, []))
        return out

    def create_category(self, user_id: int, name: str, color: str = "",
                        parent_id: Optional[int] = None) -> int:
        name = " ".join(str(name or "").split())[:60]
        if not name:
            raise ValueError("الاسم مطلوب")
        if parent_id:
            if not self._own_category(user_id, parent_id):
                raise ValueError("التصنيف الأب غير موجود")
            if self._category_depth(user_id, parent_id) >= self.MAX_CATEGORY_DEPTH:
                raise ValueError(f"أقصى عمق {self.MAX_CATEGORY_DEPTH} مستويات")
        p = self._ph()
        vals = (int(user_id), name, str(color or "")[:20], int(parent_id) if parent_id else None, _now())
        conn = self._connect()
        try:
            cur = conn.cursor()
            sql = (f"INSERT INTO categories (user_id, name, color, parent_id, created_at) "
                   f"VALUES ({p},{p},{p},{p},{p})")
            if self.is_postgres:
                cur.execute(sql + " RETURNING id", vals)
                new_id = cur.fetchone()[0]
            else:
                cur.execute(sql, vals)
                new_id = cur.lastrowid
            conn.commit()
            return int(new_id)
        finally:
            conn.close()

    def update_category(self, user_id: int, cid: int, name: Optional[str] = None,
                        color: Optional[str] = None, parent_id="__keep__") -> None:
        row = self._own_category(user_id, cid)
        if not row:
            raise ValueError("التصنيف غير موجود")
        sets, vals = [], []
        p = self._ph()
        if name is not None:
            name = " ".join(str(name).split())[:60]
            if not name:
                raise ValueError("الاسم مطلوب")
            sets.append(f"name={p}"); vals.append(name)
        if color is not None:
            sets.append(f"color={p}"); vals.append(str(color)[:20])
        if parent_id != "__keep__":
            if parent_id:
                if int(parent_id) in self._category_descendants(user_id, cid):
                    raise ValueError("لا يمكن نقل تصنيف داخل نفسه أو أحد فروعه")
                if not self._own_category(user_id, parent_id):
                    raise ValueError("التصنيف الأب غير موجود")
            sets.append(f"parent_id={p}"); vals.append(int(parent_id) if parent_id else None)
        if sets:
            self._execute(f"UPDATE categories SET {', '.join(sets)} WHERE id={p}", tuple(vals) + (int(cid),))

    def delete_category(self, user_id: int, cid: int) -> int:
        """Delete a category and all its sub-categories (the items stay)."""
        if not self._own_category(user_id, cid):
            return 0
        ids = self._category_descendants(user_id, cid)
        p = self._ph()
        marks = ", ".join([p] * len(ids))
        self._execute(f"DELETE FROM category_items WHERE category_id IN ({marks})", tuple(ids))
        self._execute(f"DELETE FROM categories WHERE id IN ({marks})", tuple(ids))
        return len(ids)

    def set_item_categories(self, user_id: int, kind: str, item_id: int,
                            category_ids: list) -> list[int]:
        """Replace the categories of one item with ``category_ids`` (own ones only)."""
        if kind not in self.CATEGORY_KINDS:
            raise ValueError("نوع غير معروف")
        p = self._ph()
        own = {int(r["id"]) for r in self._query(f"SELECT id FROM categories WHERE user_id={p}", (int(user_id),))}
        wanted = [int(c) for c in dict.fromkeys(category_ids or []) if str(c).isdigit() and int(c) in own]
        if own:
            marks = ", ".join([p] * len(own))
            self._execute(f"DELETE FROM category_items WHERE kind={p} AND item_id={p} "
                          f"AND category_id IN ({marks})", (kind, int(item_id)) + tuple(own))
        now = _now()
        for c in wanted:
            self._execute(f"INSERT INTO category_items (category_id, kind, item_id, created_at) "
                          f"VALUES ({p},{p},{p},{p})", (c, kind, int(item_id), now))
        return wanted

    # ── selective reset ("مسح القاعدة") ───────────────────────────────────
    # Sections an ad can belong to. An ad is deleted only when EVERY section it
    # belongs to was chosen; ads in no section are the plain bank ("bank").
    RESET_SECTIONS = ("bank", "competitors", "keywords", "winning", "global")
    _DZ = "(market IS NULL OR market = 'dz')"

    def _reset_conditions(self) -> dict:
        dz_t = "(t.market IS NULL OR t.market = 'dz')"
        comp = (
            f"(page_id IN (SELECT t.target_value FROM targets t WHERE t.type = 'page' AND {dz_t}) "
            f"OR page_id IN (SELECT page_id FROM tracked_pages) "
            f"OR store_domain IN (SELECT t.target_value FROM targets t WHERE t.type = 'domain' AND {dz_t}) "
            f"OR target_id IN (SELECT t.id FROM targets t WHERE t.type IN ('page', 'domain') AND {dz_t}))")
        kw = (
            f"(query IN (SELECT t.target_value FROM targets t WHERE t.type = 'keyword' AND {dz_t}) "
            f"OR ad_id IN (SELECT ak.ad_id FROM ad_keywords ak WHERE ak.keyword IN "
            f"(SELECT t.target_value FROM targets t WHERE t.type = 'keyword' AND {dz_t})) "
            f"OR target_id IN (SELECT t.id FROM targets t WHERE t.type = 'keyword' AND {dz_t}))")
        win = ("(product_key IS NOT NULL AND product_key <> '' "
               "AND product_key IN (SELECT product_key FROM winning_products))")
        # "IS TRUE": an ad with an empty page/store/key makes these NULL, and
        # NOT NULL is NULL too, which would neither protect nor delete it.
        return {k: f"({v} IS TRUE)" for k, v in
                (("competitors", comp), ("keywords", kw), ("winning", win))}

    def _reset_where(self, sel: dict) -> list[str]:
        """WHERE clauses (OR-ed) of the ads a selection deletes."""
        c = self._reset_conditions()
        out = []
        if any(sel.get(k) for k in ("bank", "competitors", "keywords", "winning")):
            parts = [self._DZ]
            for k in ("competitors", "keywords", "winning"):
                if not sel.get(k):
                    parts.append(f"NOT {c[k]}")  # protected section
            if not sel.get("bank"):
                parts.append("(" + " OR ".join(c[k] for k in ("competitors", "keywords", "winning")
                                               if sel.get(k)) + ")")
            out.append("(" + " AND ".join(parts) + ")")
        if sel.get("global"):
            out.append("(market = 'global')")
        return out

    def reset_counts(self, sel: Optional[dict] = None) -> dict:
        """Ads per section, and how many a selection would delete."""
        c = self._reset_conditions()
        n = lambda where: int((self._query_one(f"SELECT COUNT(*) AS n FROM meta_ads WHERE {where}") or {}).get("n") or 0)
        counts = {
            "bank": n(f"{self._DZ} AND NOT {c['competitors']} AND NOT {c['keywords']} AND NOT {c['winning']}"),
            "competitors": n(f"{self._DZ} AND {c['competitors']}"),
            "keywords": n(f"{self._DZ} AND {c['keywords']}"),
            "winning": n(f"{self._DZ} AND {c['winning']}"),
            "global": n("market = 'global'"),
            "total": n("1=1"),
        }
        where = self._reset_where(sel or {})
        counts["to_delete"] = n(" OR ".join(where)) if where else 0
        return counts

    @_changes_ads
    def reset_ads(self, sel: dict) -> int:
        """Delete the ads of the chosen sections (and their tags, niches,
        events and per-user links). Lists (competitors, winning products),
        users and settings are never touched. Returns the ads deleted."""
        where = self._reset_where(sel)
        if not where:
            return 0
        cond = " OR ".join(where)
        doomed = f"SELECT ad_id FROM meta_ads WHERE {cond}"
        conn = self._connect()
        try:
            cur = conn.cursor()
            # Postgres can't reuse a subquery on a table being deleted from in
            # one statement safely across the sequence, so snapshot the ids.
            cur.execute("CREATE TEMP TABLE IF NOT EXISTS reset_ids (ad_id TEXT PRIMARY KEY)")
            cur.execute("DELETE FROM reset_ids")
            cur.execute(f"INSERT INTO reset_ids (ad_id) {doomed}")
            for t in ("ad_keywords", "ad_niches", "ad_events", "user_ads"):
                cur.execute(f"DELETE FROM {t} WHERE ad_id IN (SELECT ad_id FROM reset_ids)")
            cur.execute("DELETE FROM meta_ads WHERE ad_id IN (SELECT ad_id FROM reset_ids)")
            deleted = cur.rowcount if cur.rowcount is not None else 0
            cur.execute("DELETE FROM reset_ids")
            conn.commit()
            return int(deleted)
        finally:
            conn.close()

    @_changes_ads
    def clear_ads(self) -> None:
        """Reset the Algerian bank only; the foreign side tab is separate."""
        self._execute("DELETE FROM ad_events WHERE (market IS NULL OR market = 'dz')")
        self._execute("DELETE FROM meta_ads WHERE (market IS NULL OR market = 'dz')")

    # ── jobs (remote scrape queue) ────────────────────────────────────────
    def get_known_ad_ids(self, query: str = "", store_domain: str = "",
                         page_id: str = "", limit: int = 150) -> list[str]:
        """Fetch recently stored ad IDs for early stopping."""
        p = self._ph()
        where = ["(market IS NULL OR market = 'dz')"]
        params = []
        if query:
            where.append(f"query = {p}")
            params.append(query)
        if store_domain:
            where.append(f"store_domain = {p}")
            params.append(store_domain)
        if page_id:
            where.append(f"page_id = {p}")
            params.append(page_id)
        clause = ("WHERE " + " AND ".join(where)) if where else ""
        sql = f"SELECT ad_id FROM meta_ads {clause} ORDER BY collected_at DESC LIMIT {p}"
        params.append(limit)
        rows = self._query(sql, tuple(params))
        return [r["ad_id"] for r in rows if r.get("ad_id")]

    @_changes_ads
    def mark_page_inactive_ads(self, page_id: str, active_ad_ids: list[str]) -> int:
        """Mark ads that disappeared from a monitored page as inactive."""
        if not page_id or not active_ad_ids:
            return 0
        p = self._ph()
        placeholders = ", ".join([p] * len(active_ad_ids))
        sql = f"UPDATE meta_ads SET is_active = 0 WHERE page_id = {p} AND ad_id NOT IN ({placeholders})"
        conn = self._connect()
        try:
            cur = conn.cursor()
            cur.execute(sql, (page_id, *active_ad_ids))
            count = cur.rowcount if hasattr(cur, "rowcount") else 0
            conn.commit()
            return max(0, count)
        except Exception:
            return 0
        finally:
            conn.close()

    def create_job(self, query: str, country: str = "DZ", exact_phrase: bool = False,
                   stores_only: bool = False, sort_mode: str = "total_impressions",
                   source: str = "manual", url: str = "",
                   target_id: Optional[int] = None, incremental: bool = False,
                   start_date_min: str = "", start_date_max: str = "",
                   date_scope: str = "impressions", mode: str = "", languages: str = "",
                   market: str = "dz", priority: Optional[int] = None) -> int:
        p = self._ph()
        if priority is None:
            # A single scan the user asked for runs before queued background
            # work and pauses a running market scan / page expansion.
            priority = job_priority(source, mode)
        conn = self._connect()
        try:
            cur = conn.cursor()
            cols = ("query", "url", "country", "exact_phrase", "stores_only",
                    "sort_mode", "status", "source", "created_at", "target_id", "incremental",
                    "start_date_min", "start_date_max", "date_scope", "mode", "languages", "market",
                    "priority")
            vals = (query, url, country, int(exact_phrase), int(stores_only),
                    sort_mode, "pending", source, _now(), target_id, int(incremental),
                    start_date_min, start_date_max, date_scope or "impressions", mode or "", languages or "",
                    "global" if str(market).lower() == "global" else "dz", int(priority))
            placeholders = ", ".join([p] * len(cols))
            col_list = ", ".join(cols)
            if self.is_postgres:
                cur.execute(
                    f"INSERT INTO jobs ({col_list}) VALUES ({placeholders}) RETURNING id", vals)
                new_id = cur.fetchone()[0]
            else:
                cur.execute(
                    f"INSERT INTO jobs ({col_list}) VALUES ({placeholders})", vals)
                new_id = cur.lastrowid
            conn.commit()
            return int(new_id)
        finally:
            conn.close()

    def list_jobs(self, limit: int = 50) -> list[dict]:
        return self._query(f"SELECT * FROM jobs ORDER BY id DESC LIMIT {limit}")

    def claim_next_job(self, worker_id: str, only_modes=None, skip_modes=None) -> Optional[dict]:
        """Atomically mark the next pending job as running and return it:
        priority jobs first (scans the user started by hand), then the oldest.
        ``only_modes`` / ``skip_modes`` split the queue between workers
        (the tablet worker takes the checks, the scrape worker the rest)."""
        p = self._ph()
        conn = self._connect()
        job = None
        claimed = ("status='running', worker_id={p}, started_at={p}, heartbeat_at={p}, "
                   "pause_requested='', paused_reason='', "
                   "first_started_at=COALESCE(first_started_at, {p})")
        mf, mparams = _mode_filter(only_modes, skip_modes)
        try:
            cur = conn.cursor()
            if self.is_postgres:
                now = _now()
                cur.execute(
                    f"UPDATE jobs SET {claimed.format(p='%s')} "
                    "WHERE id = (SELECT id FROM jobs WHERE status='pending' "
                    "AND (retry_at IS NULL OR retry_at <= %s)" + mf.format(p="%s") + " "
                    "ORDER BY COALESCE(priority, 0) DESC, id LIMIT 1 FOR UPDATE SKIP LOCKED) "
                    "RETURNING *", (worker_id, now, now, now, now, *mparams))
                row = cur.fetchone()
                if row:
                    cols = [c[0] for c in cur.description]
                    job = dict(zip(cols, row))
            else:
                now = _now()
                cur.execute("SELECT id FROM jobs WHERE status='pending' "
                            "AND (retry_at IS NULL OR retry_at <= ?)" + mf.format(p="?") + " "
                            "ORDER BY COALESCE(priority, 0) DESC, id LIMIT 1", (now, *mparams))
                r = cur.fetchone()
                if r:
                    jid = r[0]
                    cur.execute(f"UPDATE jobs SET {claimed.format(p='?')} WHERE id=?",
                                (worker_id, now, now, now, jid))
                    conn.commit()
                    job = self._query_one("SELECT * FROM jobs WHERE id=?", (jid,))
        finally:
            conn.close()

        if job and job.get("incremental"):
            # Provide recently known ad_ids for smart early stopping
            q = job.get("query") or ""
            job["known_ad_ids"] = self.get_known_ad_ids(query=q, limit=150)
        return job

    @_invalidates_cache
    def finish_job(self, job_id: int, status: str = "done", result_count: int = 0,
                   error: str = "", checkpoint: Optional[str] = None,
                   scanned_count: Optional[int] = None, completed: Optional[bool] = None,
                   slices_total: Optional[int] = None, slices_ok: Optional[int] = None,
                   summary: Optional[str] = None) -> None:
        """Close a job. ``checkpoint`` is kept on failure so it can be resumed.

        The coverage fields (scanned / completed / slices) are only written
        when given, so callers that do not track them leave them untouched.
        """
        p = self._ph()
        sets = [f"status={p}", f"finished_at={p}", f"result_count={p}", f"error={p}",
                f"checkpoint={p}", "retry_at=NULL"]
        vals: list = [status, _now(), result_count, error, checkpoint]
        if scanned_count is not None:
            sets.append(f"scanned_count={p}")
            vals.append(int(scanned_count))
        if completed is not None:
            sets.append(f"completed={p}")
            vals.append(1 if completed else 0)
        for col, val in (("slices_total", slices_total), ("slices_ok", slices_ok), ("summary", summary)):
            if val is not None:
                sets.append(f"{col}={p}")
                vals.append(val if col == "summary" else int(val))
        vals.append(job_id)
        self._execute(f"UPDATE jobs SET {', '.join(sets)} WHERE id={p}", tuple(vals))

    def set_job_reported(self, job_id: int, reported_count: Optional[int]) -> None:
        """Store Meta's estimated result count, as soon as it is known."""
        if reported_count is None:
            return
        p = self._ph()
        self._execute(f"UPDATE jobs SET reported_count={p} WHERE id={p}",
                      (int(reported_count), job_id))

    def save_checkpoint(self, job_id: int, checkpoint: Optional[str],
                        result_count: Optional[int] = None) -> None:
        """Persist the resume point and refresh the job heartbeat."""
        p = self._ph()
        if result_count is None:
            self._execute(f"UPDATE jobs SET checkpoint={p}, heartbeat_at={p} WHERE id={p}",
                          (checkpoint, _now(), job_id))
        else:
            self._execute(
                f"UPDATE jobs SET checkpoint={p}, heartbeat_at={p}, result_count={p} WHERE id={p}",
                (checkpoint, _now(), result_count, job_id))

    def schedule_retry(self, job_id: int, delay_minutes: float, checkpoint: Optional[str],
                       result_count: int = 0, error: str = "",
                       scanned_count: Optional[int] = None) -> None:
        """Put an interrupted job back in the queue, to resume after a delay."""
        from datetime import timedelta
        p = self._ph()
        retry_at = (datetime.now(timezone.utc) + timedelta(minutes=delay_minutes)).isoformat()
        extra, vals = "", [retry_at, checkpoint, result_count, error]
        if scanned_count is not None:
            extra = f", scanned_count={p}"
            vals.append(int(scanned_count))
        vals.append(job_id)
        self._execute(
            f"UPDATE jobs SET status='pending', worker_id=NULL, started_at=NULL, "
            f"attempts=COALESCE(attempts, 0) + 1, retry_at={p}, checkpoint={p}, "
            f"result_count={p}, error={p}{extra} WHERE id={p}",
            tuple(vals))

    def release_job(self, job_id: int) -> None:
        """Hand a claimed-but-not-started job back to the queue untouched."""
        p = self._ph()
        self._execute(
            f"UPDATE jobs SET status='pending', worker_id=NULL, started_at=NULL WHERE id={p}",
            (job_id,))

    def update_job_progress(self, job_id: int, progress: int, note: str = "") -> None:
        p = self._ph()
        self._execute(
            f"UPDATE jobs SET progress={p}, progress_note={p} WHERE id={p}",
            (progress, note, job_id))

    def request_stop(self, job_id: int) -> None:
        self._execute(f"UPDATE jobs SET stop_requested={self._ph()} WHERE id={self._ph()}", (1, job_id))

    def cancel_job_if_pending(self, job_id: int) -> None:
        """Close a job nobody runs yet (a claimed one sees its stop flag)."""
        p = self._ph()
        self._execute(f"UPDATE jobs SET status='stopped', finished_at={p}, retry_at=NULL, paused_reason='' "
                      f"WHERE id={p} AND status='pending'", (_now(), job_id))

    def reopen_job(self, job_id: int) -> None:
        """Queue a failed job again from its checkpoint, with fresh attempts."""
        self._execute("UPDATE jobs SET status='pending', attempts=0, error='', finished_at=NULL, retry_at=NULL, "
                      "stop_requested=0, pause_requested='', paused_reason='', worker_id=NULL, started_at=NULL "
                      f"WHERE id={self._ph()} AND status='failed'", (job_id,))

    def request_pause(self, job_id: int) -> Optional[str]:
        """Pause a job by hand. A queued job is parked at once; a running one is
        asked to stop at its next checkpoint (the worker parks it). Returns
        'paused', 'pausing' or None (finished / unknown job)."""
        p = self._ph()
        job = self.get_job(job_id)
        if not job:
            return None
        if job["status"] == "pending":
            self._execute(f"UPDATE jobs SET status='paused', paused_reason='manual', retry_at=NULL "
                          f"WHERE id={p} AND status='pending'", (job_id,))
            return "paused"
        if job["status"] == "running":
            self._execute(f"UPDATE jobs SET pause_requested='manual' WHERE id={p}", (job_id,))
            return "pausing"
        return "paused" if job["status"] == "paused" else None

    def pause_job(self, job_id: int, reason: str, checkpoint: Optional[str], result_count: int = 0,
                  scanned_count: Optional[int] = None) -> None:
        """Park a job that stopped for a pause, keeping its resume point.
        'auto' goes back to the queue behind the priority jobs; 'manual'
        waits (status 'paused') until resume_job."""
        p = self._ph()
        status = "pending" if reason == "auto" else "paused"
        extra, vals = "", [status, reason, checkpoint, result_count]
        if scanned_count is not None:
            extra = f", scanned_count={p}"
            vals.append(int(scanned_count))
        vals.append(job_id)
        self._execute(
            f"UPDATE jobs SET status={p}, paused_reason={p}, pause_requested='', worker_id=NULL, "
            f"started_at=NULL, retry_at=NULL, checkpoint={p}, result_count={p}{extra} WHERE id={p}",
            tuple(vals))

    def resume_job(self, job_id: int) -> bool:
        """Put a paused job back in the queue; it continues from its checkpoint."""
        p = self._ph()
        job = self.get_job(job_id)
        if not job or job["status"] != "paused":
            return False
        self._execute(f"UPDATE jobs SET status='pending', paused_reason='', pause_requested='', "
                      f"retry_at=NULL WHERE id={p} AND status='paused'", (job_id,))
        return True

    def has_priority_pending(self, above: int = PRIORITY_MARKET, skip_modes=None) -> bool:
        """True if a job of a higher priority than ``above`` waits to run now
        (``skip_modes``: jobs another worker runs, which never preempt)."""
        p = self._ph()
        mf, mparams = _mode_filter(None, skip_modes)
        return bool(self._query_one(
            f"SELECT id FROM jobs WHERE status='pending' AND COALESCE(priority, 0) > {p} "
            f"AND (retry_at IS NULL OR retry_at <= {p})" + mf.format(p=p) + " LIMIT 1",
            (int(above), _now(), *mparams)))

    def get_job(self, job_id: int) -> Optional[dict]:
        return self._query_one(f"SELECT * FROM jobs WHERE id={self._ph()}", (job_id,))

    def requeue_stale_jobs(self, minutes: int = 20) -> int:
        """Return 'running' jobs with no heartbeat for too long back to 'pending'.

        Long healthy jobs keep refreshing ``heartbeat_at`` so they are never
        requeued (and re-run) while still working. Requeued jobs keep their
        checkpoint and resume where they stopped.
        """
        from datetime import timedelta
        cutoff = (datetime.now(timezone.utc) - timedelta(minutes=minutes)).isoformat()
        p = self._ph()
        stale = self._query(
            f"SELECT id FROM jobs WHERE status={p} AND started_at IS NOT NULL "
            f"AND COALESCE(heartbeat_at, started_at) < {p}",
            ("running", cutoff))
        for row in stale:
            self._execute(
                f"UPDATE jobs SET status={p}, worker_id=NULL, started_at=NULL WHERE id={p}",
                ("pending", row["id"]))
        return len(stale)

    def has_pending_jobs(self, skip_modes=None, only_modes=None) -> bool:
        """True if a job is waiting to run now (not one scheduled for later)."""
        p = self._ph()
        mf, mparams = _mode_filter(only_modes, skip_modes)
        return bool(self._query_one(
            f"SELECT id FROM jobs WHERE status='pending' AND (retry_at IS NULL OR retry_at <= {p})"
            + mf.format(p=p) + " LIMIT 1", (_now(), *mparams)))

    def cancel_pending_jobs(self, source: str) -> int:
        """Cancel queued jobs of a source (incl. ones waiting to resume). A
        job paused to let a priority scan through is kept: it is not "queued
        behind" the stopped scrape, it was interrupted by it."""
        p = self._ph()
        rows = self._query(f"SELECT id FROM jobs WHERE status='pending' AND source={p} "
                           f"AND COALESCE(paused_reason, '')=''", (source,))
        for row in rows:
            self._execute(
                f"UPDATE jobs SET status='stopped', finished_at={p}, retry_at=NULL WHERE id={p}",
                (_now(), row["id"]))
        return len(rows)

    def has_open_mode_job(self, mode: str) -> bool:
        """True if a job of this mode is queued, waiting to resume or running."""
        p = self._ph()
        return bool(self._query_one(
            f"SELECT id FROM jobs WHERE mode={p} AND status IN ('pending', 'running', 'paused') LIMIT 1",
            (mode,)))

    def has_open_job(self, target_id: Optional[int]) -> bool:
        """True if the target already has a pending or running job."""
        if target_id is None:
            return False
        p = self._ph()
        return bool(self._query_one(
            f"SELECT id FROM jobs WHERE target_id={p} AND status IN ('pending', 'running', 'paused') LIMIT 1",
            (target_id,)))

    def requeue_orphaned_jobs(self, worker_prefix: str) -> int:
        """At startup: jobs left 'running' by a previous process of this
        worker (crash / redeploy) go straight back to the queue to resume."""
        p = self._ph()
        rows = self._query(
            f"SELECT id FROM jobs WHERE status='running' AND worker_id LIKE {p}",
            (worker_prefix + "%",))
        for row in rows:
            self.release_job(row["id"])
        return len(rows)

    # ── targets (Pages, Domains, Keywords, Custom URLs) ───────────────────
    def add_target(self, type: str, target_value: str, label: str = "",
                   country: str = "DZ", interval_hours: float = 12.0,
                   market: str = "dz", exact_phrase: bool = True) -> bool:
        val = (target_value or "").strip()
        typ = (type or "keyword").strip().lower()
        if not val:
            return False
        p = self._ph()
        mkt = "global" if str(market).lower() == "global" else "dz"
        if mkt == "global":
            # The same keyword can be followed in several countries, exact and broad.
            dup = self._query_one(
                f"SELECT id FROM targets WHERE type={p} AND target_value={p} AND market={p} "
                f"AND COALESCE(country, 'ALL') = {p} AND COALESCE(exact_phrase, 1) = {p}",
                (typ, val, mkt, (country or "ALL").upper(), 1 if exact_phrase else 0))
        else:
            dup = self._query_one(
                f"SELECT id FROM targets WHERE type={p} AND target_value={p} "
                f"AND (market IS NULL OR market = 'dz')", (typ, val))
        if dup:
            return False
        self._execute(
            f"INSERT INTO targets (type, target_value, label, country, enabled, interval_hours, created_at, market, exact_phrase) "
            f"VALUES ({p},{p},{p},{p},1,{p},{p},{p},{p})",
            (typ, val, label or val, country or "DZ", float(interval_hours or 12.0), _now(), mkt,
             1 if exact_phrase else 0))
        return True

    def list_targets(self, market: Optional[str] = None) -> list[dict]:
        # Migrate any old keywords to targets if targets is empty
        if not self._query_one("SELECT 1 FROM targets LIMIT 1"):
            old_kws = self._query("SELECT * FROM keywords")
            for k in old_kws:
                t_type = k.get("type") or "keyword"
                self.add_target(type=t_type, target_value=k.get("query", ""),
                                label=k.get("label", ""), country="DZ")
        p = self._ph()
        if market:
            if str(market).lower() == "dz":
                targets = self._query(
                    "SELECT * FROM targets WHERE (market IS NULL OR market = 'dz') ORDER BY id DESC")
            else:
                targets = self._query(
                    f"SELECT * FROM targets WHERE market={p} ORDER BY id DESC", (market,))
        else:
            targets = self._query("SELECT * FROM targets ORDER BY id DESC")
        for t in targets:
            typ = t.get("type") or "keyword"
            val = t.get("target_value") or ""
            tid = t.get("id")
            mkt = t.get("market") or "dz"
            mcond = "market = 'global'" if mkt == "global" else "(market IS NULL OR market = 'dz')"
            if typ == "page":
                row = self._query_one(
                    f"SELECT COUNT(*) AS c FROM meta_ads WHERE ({mcond}) "
                    f"AND (page_id = {p} OR target_id = {p})", (val, tid))
            elif typ == "domain":
                row = self._query_one(
                    f"SELECT COUNT(*) AS c FROM meta_ads WHERE ({mcond}) "
                    f"AND (store_domain = {p} OR target_id = {p})", (val, tid))
            else:
                row = self._query_one(
                    f"SELECT COUNT(*) AS c FROM meta_ads WHERE ({mcond}) "
                    f"AND (query = {p} OR target_id = {p})", (val, tid))
            t["ads_count"] = int(row["c"]) if row and row.get("c") else 0
        return targets

    def delete_target(self, target_id: int) -> None:
        self._execute(f"DELETE FROM targets WHERE id={self._ph()}", (target_id,))

    def toggle_target(self, target_id: int, enabled: bool) -> None:
        self._execute(f"UPDATE targets SET enabled={self._ph()} WHERE id={self._ph()}",
                      (1 if enabled else 0, target_id))

    def update_target_scraped(self, target_id: int) -> None:
        self._execute(f"UPDATE targets SET last_scraped_at={self._ph()} WHERE id={self._ph()}",
                      (_now(), target_id))

    # ── competitors per user (shared targets + user_targets links) ────────
    def get_target(self, target_id: int) -> Optional[dict]:
        return self._query_one(f"SELECT * FROM targets WHERE id={self._ph()}", (int(target_id),))

    def find_target(self, type: str, target_value: str,
                    market: Optional[str] = None, country: str = "",
                    exact_phrase: bool = True) -> Optional[dict]:
        p = self._ph()
        typ = (type or "").strip().lower()
        val = (target_value or "").strip()
        if market:
            mkt = str(market).lower()
            if mkt == "global":
                if country:
                    return self._query_one(
                        f"SELECT * FROM targets WHERE type={p} AND target_value={p} AND market={p} "
                        f"AND COALESCE(country, 'ALL') = {p} AND COALESCE(exact_phrase, 1) = {p}",
                        (typ, val, mkt, country.upper(), 1 if exact_phrase else 0))
                return self._query_one(
                    f"SELECT * FROM targets WHERE type={p} AND target_value={p} AND market={p}",
                    (typ, val, mkt))
            return self._query_one(
                f"SELECT * FROM targets WHERE type={p} AND target_value={p} "
                f"AND (market IS NULL OR market = 'dz')", (typ, val))
        return self._query_one(f"SELECT * FROM targets WHERE type={p} AND target_value={p}",
                               (typ, val))

    def _sync_target_from_links(self, target_id: int) -> None:
        """Shared target settings follow its users: enabled if any user has it
        enabled, scraped as often as the most demanding user asks."""
        p = self._ph()
        row = self._query_one(
            f"SELECT MAX(enabled) AS en, MIN(interval_hours) AS iv FROM user_targets WHERE target_id={p}",
            (int(target_id),))
        if row and row.get("en") is not None:
            self._execute(f"UPDATE targets SET enabled={p}, interval_hours={p} WHERE id={p}",
                          (int(row["en"] or 0), float(row["iv"] or 12.0), int(target_id)))

    @_invalidates_cache
    def add_user_target(self, user_id: int, type: str, target_value: str, label: str = "",
                        country: str = "DZ", interval_hours: float = 12.0,
                        source: str = "dashboard", market: str = "dz",
                        exact_phrase: bool = True) -> tuple[int, bool]:
        """Track a competitor for one user. Returns (target_id, newly_linked)."""
        typ = (type or "keyword").strip().lower()
        val = (target_value or "").strip()
        self.add_target(type=typ, target_value=val, label=label or val, country=country,
                        interval_hours=interval_hours, market=market, exact_phrase=exact_phrase)
        t = self.find_target(typ, val, market=market,
                             country=(country if str(market).lower() == "global" else ""),
                             exact_phrase=exact_phrase)
        tid = int(t["id"])
        p = self._ph()
        existing = self._query_one(
            f"SELECT target_id FROM user_targets WHERE user_id={p} AND target_id={p}", (int(user_id), tid))
        if existing:
            if label:
                self._execute(f"UPDATE user_targets SET label={p} WHERE user_id={p} AND target_id={p}",
                              (label, int(user_id), tid))
            return tid, False
        self._execute(
            f"INSERT INTO user_targets (user_id, target_id, label, enabled, interval_hours, source, created_at) "
            f"VALUES ({p},{p},{p},1,{p},{p},{p})",
            (int(user_id), tid, label or val, float(interval_hours or 12.0), source, _now()))
        if typ == "page":
            self.link_user_page(user_id, val)
        self._sync_target_from_links(tid)
        return tid, True

    def user_has_target(self, user_id: int, target_id: int) -> bool:
        p = self._ph()
        return self._query_one(f"SELECT 1 AS x FROM user_targets WHERE user_id={p} AND target_id={p}",
                               (int(user_id), int(target_id))) is not None

    # ── winning products (saved by a user, followed every 12 h) ───────────
    WINNING_STAGES = ("watching", "testing", "ordered", "dropped")

    def add_winning_product(self, user_id: int, ad_id: str) -> Optional[dict]:
        """Save the product of ``ad_id`` for ``user_id`` (idempotent).

        A product is every ad of the same advertiser for the same product
        page (product_key). Returns the saved row, or None if the ad is unknown.
        """
        p = self._ph()
        ad = self._query_one(
            f"SELECT ad_id, product_key, page_id, page_name, store_domain, link_url, body "
            f"FROM meta_ads WHERE ad_id={p}", (str(ad_id),))
        if not ad:
            return None
        pkey = str(ad.get("product_key") or "")
        if not pkey:
            from store_filter import product_key
            pkey = product_key(str(ad.get("page_id") or ""), ad.get("link_url") or "",
                               ad.get("body") or "", ad.get("store_domain") or "")
        now = _now()
        self._execute(
            f"INSERT INTO winning_products (user_id, product_key, ad_id, page_id, page_name, "
            f"store_domain, link_url, body, notes, stage, created_at, updated_at) "
            f"VALUES ({', '.join([p] * 12)}) ON CONFLICT (user_id, product_key) DO NOTHING",
            (int(user_id), pkey, str(ad["ad_id"]), str(ad.get("page_id") or ""),
             str(ad.get("page_name") or ""), str(ad.get("store_domain") or ""),
             str(ad.get("link_url") or ""), str(ad.get("body") or "")[:2000], "", "watching", now, now))
        return self._query_one(f"SELECT * FROM winning_products WHERE user_id={p} AND product_key={p}",
                               (int(user_id), pkey))

    def get_winning_product(self, wid: int) -> Optional[dict]:
        return self._query_one(f"SELECT * FROM winning_products WHERE id={self._ph()}", (int(wid),))

    def update_winning_product(self, wid: int, notes: Optional[str] = None,
                               stage: Optional[str] = None) -> None:
        p = self._ph()
        sets, vals = [f"updated_at={p}"], [_now()]
        if notes is not None:
            sets.append(f"notes={p}")
            vals.append(str(notes)[:4000])
        if stage is not None and stage in self.WINNING_STAGES:
            sets.append(f"stage={p}")
            vals.append(stage)
        vals.append(int(wid))
        self._execute(f"UPDATE winning_products SET {', '.join(sets)} WHERE id={p}", tuple(vals))

    def remove_winning_product(self, wid: int) -> None:
        self._execute(f"DELETE FROM winning_products WHERE id={self._ph()}", (int(wid),))

    def winning_product_keys(self, user_id: int) -> dict[str, int]:
        """{product_key: saved id} of one user's winning products."""
        rows = self._query(f"SELECT id, product_key FROM winning_products WHERE user_id={self._ph()}",
                           (int(user_id),))
        return {r["product_key"]: int(r["id"]) for r in rows}

    def winning_pages(self) -> list[str]:
        """Pages of every saved product, active or not: a stopped product's
        page must keep being checked so a relaunch is noticed."""
        # Foreign products are left out: the check scans pages in Algeria and
        # would see their ads as stopped.
        rows = self._query("SELECT DISTINCT page_id FROM winning_products w "
                           "WHERE page_id IS NOT NULL AND page_id <> '' AND NOT EXISTS ("
                           "SELECT 1 FROM meta_ads m WHERE m.ad_id = w.ad_id AND m.market = 'global') "
                           "ORDER BY page_id")
        return [str(r["page_id"]) for r in rows]

    def alert_competitors(self) -> list[dict]:
        """Page and store competitors (Algerian market) that an active admin
        follows and has not paused: the ones whose launches and stops go to
        the admin's Telegram chat. Each has id, type, value and label."""
        rows = self._query(
            "SELECT t.id, t.type, t.target_value, MAX(COALESCE(NULLIF(ut.label, ''), t.label, '')) AS label "
            "FROM targets t JOIN user_targets ut ON ut.target_id = t.id "
            "JOIN users u ON u.id = ut.user_id "
            "WHERE u.role = 'admin' AND u.is_active = 1 AND ut.enabled = 1 "
            "AND t.type IN ('page', 'domain') AND (t.market IS NULL OR t.market = 'dz') "
            "GROUP BY t.id, t.type, t.target_value ORDER BY t.id")
        out = []
        for r in rows:
            val = str(r.get("target_value") or "").strip()
            typ = r["type"]
            if typ == "page" and not val.isdigit():
                # Added as a page but holding a store host (e.g. x.myecomsite.net):
                # its ads are found by their store.
                typ = "domain"
            if typ == "domain":
                val = val.lower()
                val = val[4:] if val.startswith("www.") else val
            if val:
                out.append({"id": int(r["id"]), "type": typ, "value": val,
                            "label": str(r.get("label") or "") or val})
        return out

    def watched_pages(self) -> list[str]:
        """Pages the 12-hour check follows: saved products' pages and the
        admin's page competitors, so their stops and returns show up fast."""
        pages = set(self.winning_pages())
        pages.update(c["value"] for c in self.alert_competitors() if c["type"] == "page")
        return sorted(pages)

    def competitor_events_after(self, last_id: int, competitors: list[dict],
                                limit: int = 5000, since: str = "") -> list[dict]:
        """Events newer than ``last_id`` (oldest first) of these competitors'
        pages or stores. Each event carries ``target_id`` of its competitor."""
        pages = {c["value"]: c["id"] for c in competitors if c["type"] == "page"}
        stores = {c["value"]: c["id"] for c in competitors if c["type"] == "domain"}
        if not pages and not stores:
            return []
        p = self._ph()
        conds, params = [], [int(last_id)]
        if pages:
            conds.append(f"page_id IN ({', '.join([p] * len(pages))})")
            params += list(pages)
        if stores:
            conds.append(f"LOWER(store_domain) IN ({', '.join([p] * len(stores))})")
            params += list(stores)
        when = ""
        if since:
            when = f"AND event_at >= {p} "
            params.append(since)
        rows = self._query(
            f"SELECT id, product_key, ad_id, page_id, event, event_at, detail, page_name, store_domain, "
            f"link_url, body FROM ad_events WHERE id > {p} AND (market IS NULL OR market = 'dz') "
            f"AND ({' OR '.join(conds)}) {when}ORDER BY id LIMIT {int(limit)}", tuple(params))
        for r in rows:
            r["detail"] = _json_or_empty(r.get("detail"))
            r["target_id"] = pages.get(str(r.get("page_id") or "")) or \
                stores.get(str(r.get("store_domain") or "").lower())
        return rows

    def competitor_active_count(self, competitor: dict) -> int:
        p = self._ph()
        col = "page_id" if competitor["type"] == "page" else "LOWER(store_domain)"
        row = self._query_one(
            f"SELECT COUNT(*) AS c FROM meta_ads WHERE {col} = {p} AND is_active = 1 "
            f"AND (market IS NULL OR market = 'dz')", (competitor["value"],))
        return int((row or {}).get("c") or 0)

    def list_winning_products(self, user_id: Optional[int] = None) -> list[dict]:
        """Saved products with their live numbers (None = every user's)."""
        p = self._ph()
        where, params = ("WHERE w.user_id = " + p, (int(user_id),)) if user_id is not None else ("", ())
        rows = self._query(
            f"SELECT w.*, u.email AS owner_email FROM winning_products w "
            f"LEFT JOIN users u ON u.id = w.user_id {where} ORDER BY w.created_at DESC", params)
        keys = sorted({r["product_key"] for r in rows})
        if not keys:
            return rows
        in_list = ", ".join([p] * len(keys))
        stats = {r["product_key"]: r for r in self._query(
            f"SELECT product_key, COUNT(*) AS total_ads, "
            f"SUM(CASE WHEN is_active = 1 THEN 1 ELSE 0 END) AS active_ads, "
            f"MIN(start_date) AS first_launch, MAX(start_date) AS last_launch, "
            f"MAX(days_active) AS max_days, MAX(COALESCE(stopped_at, last_seen_active)) AS last_seen, "
            f"MAX(status_checked_at) AS checked_at "
            f"FROM meta_ads WHERE product_key IN ({in_list}) GROUP BY product_key", tuple(keys))}
        # Picture: the newest running ad's image, else the newest ad's.
        images: dict = {}
        for r in self._query(
                f"SELECT product_key, preview_image_url FROM meta_ads WHERE product_key IN ({in_list}) "
                f"AND preview_image_url IS NOT NULL AND preview_image_url <> '' "
                f"ORDER BY is_active DESC, start_date DESC", tuple(keys)):
            images.setdefault(r["product_key"], r["preview_image_url"])
        week_ago = (datetime.now(timezone.utc) - timedelta(days=7)).isoformat()
        recent: dict = {}
        last_event: dict = {}
        for e in self._query(
                f"SELECT product_key, event, event_at, detail FROM ad_events "
                f"WHERE product_key IN ({in_list}) ORDER BY event_at DESC, id DESC", tuple(keys)):
            k = e["product_key"]
            if k not in last_event:
                last_event[k] = {"event": e["event"], "event_at": e["event_at"],
                                 "detail": _json_or_empty(e.get("detail"))}
            if str(e.get("event_at") or "") >= week_ago:
                c = recent.setdefault(k, {"launched": 0, "stopped": 0, "resumed": 0})
                if e["event"] in c:
                    c[e["event"]] += 1
        out = []
        for r in rows:
            k = r["product_key"]
            s = stats.get(k) or {}
            item = dict(r)
            item.update({
                "total_ads": int(s.get("total_ads") or 0),
                "active_ads": int(s.get("active_ads") or 0),
                "first_launch": s.get("first_launch") or "",
                "last_launch": s.get("last_launch") or "",
                "max_days": int(s.get("max_days") or 0),
                "last_seen": s.get("last_seen") or "",
                "checked_at": s.get("checked_at") or "",
                "image": images.get(k, ""),
                "last_event": last_event.get(k),
                "week": recent.get(k, {"launched": 0, "stopped": 0, "resumed": 0}),
            })
            out.append(item)
        return out

    def winning_product_events(self, pkey: str, limit: int = 60) -> list[dict]:
        p = self._ph()
        rows = self._query(
            f"SELECT id, ad_id, event, event_at, detail FROM ad_events WHERE product_key={p} "
            f"ORDER BY event_at DESC, id DESC LIMIT {int(limit)}", (pkey,))
        for r in rows:
            r["detail"] = _json_or_empty(r.get("detail"))
        return rows

    def max_ad_event_id(self) -> int:
        row = self._query_one("SELECT MAX(id) AS m FROM ad_events")
        return int((row or {}).get("m") or 0)

    def winning_events_after(self, last_id: int, limit: int = 1000) -> list[dict]:
        """Events of saved products newer than ``last_id`` (oldest first)."""
        p = self._ph()
        rows = self._query(
            f"SELECT id, product_key, ad_id, event, event_at, detail, page_name, store_domain, "
            f"link_url, body FROM ad_events WHERE id > {p} AND product_key IN "
            f"(SELECT product_key FROM winning_products) ORDER BY id LIMIT {int(limit)}",
            (int(last_id),))
        for r in rows:
            r["detail"] = _json_or_empty(r.get("detail"))
        return rows

    def product_active_count(self, pkey: str) -> int:
        row = self._query_one(
            f"SELECT COUNT(*) AS c FROM meta_ads WHERE product_key={self._ph()} AND is_active = 1", (pkey,))
        return int((row or {}).get("c") or 0)

    @_invalidates_cache
    def delete_target_everywhere(self, target_id: int) -> None:
        """Remove a competitor for everyone (and its page history)."""
        t = self.get_target(target_id)
        p = self._ph()
        self._execute(f"DELETE FROM user_targets WHERE target_id={p}", (int(target_id),))
        self.delete_target(int(target_id))
        if t and t.get("type") == "page":
            self.untrack_page(t.get("target_value"))

    @_invalidates_cache
    def remove_user_target(self, user_id: int, target_id: int) -> None:
        """One user stops tracking; the competitor is dropped when nobody follows it."""
        t = self.get_target(target_id)
        p = self._ph()
        self._execute(f"DELETE FROM user_targets WHERE user_id={p} AND target_id={p}",
                      (int(user_id), int(target_id)))
        if t and t.get("type") == "page":
            self._execute(f"DELETE FROM user_pages WHERE user_id={p} AND page_id={p}",
                          (int(user_id), str(t.get("target_value"))))
        left = self._query_one(f"SELECT COUNT(*) AS c FROM user_targets WHERE target_id={p}", (int(target_id),))
        if not left or not int(left.get("c") or 0):
            self.delete_target_everywhere(target_id)
        else:
            self._sync_target_from_links(target_id)

    @_invalidates_cache
    def set_user_target_enabled(self, user_id: Optional[int], target_id: int, enabled: bool) -> None:
        """Per user, or for the shared target itself when user_id is None (admin)."""
        p = self._ph()
        if user_id is None:
            self._execute(f"UPDATE user_targets SET enabled={p} WHERE target_id={p}",
                          (1 if enabled else 0, int(target_id)))
            self.toggle_target(int(target_id), enabled)
            return
        self._execute(f"UPDATE user_targets SET enabled={p} WHERE user_id={p} AND target_id={p}",
                      (1 if enabled else 0, int(user_id), int(target_id)))
        self._sync_target_from_links(target_id)

    def list_competitors(self, user_id: Optional[int] = None,
                        market: str = "dz") -> list[dict]:
        """Competitors of one user (their label/enabled), or all of them for
        an admin overview (with the emails of the users following each)."""
        self.list_targets()  # keeps the legacy keywords -> targets migration
        p = self._ph()
        mkt = "global" if str(market).lower() == "global" else "dz"
        mfilter = f"t.market={p}" if mkt == "global" else "(t.market IS NULL OR t.market = 'dz')"
        if user_id is not None:
            params = [int(user_id)] + ([mkt] if mkt == "global" else [])
            rows = self._query(
                f"SELECT t.*, ut.label AS user_label, ut.enabled AS user_enabled, "
                f"ut.interval_hours AS user_interval, ut.source AS source, ut.created_at AS tracked_at "
                f"FROM targets t JOIN user_targets ut ON ut.target_id = t.id "
                f"WHERE ut.user_id={p} AND {mfilter} "
                f"ORDER BY ut.created_at DESC, t.id DESC", tuple(params))
            for r in rows:
                r["label"] = r.pop("user_label") or r.get("label")
                r["enabled"] = r.pop("user_enabled")
                r["interval_hours"] = r.pop("user_interval") or r.get("interval_hours")
        else:
            if mkt == "global":
                rows = self._query(
                    f"SELECT * FROM targets WHERE market={p} ORDER BY id DESC", (mkt,))
            else:
                rows = self._query(
                    "SELECT * FROM targets WHERE (market IS NULL OR market = 'dz') ORDER BY id DESC")
        for t in rows:
            typ, val, tid = t.get("type") or "keyword", t.get("target_value") or "", t.get("id")
            mkt = t.get("market") or "dz"
            mcond = "market = 'global'" if mkt == "global" else "(market IS NULL OR market = 'dz')"
            if typ == "page":
                row = self._query_one(
                    f"SELECT COUNT(*) AS c FROM meta_ads WHERE ({mcond}) AND page_id = {p}", (val,))
                pg = self._query_one(f"SELECT * FROM tracked_pages WHERE page_id={p}", (val,))
                snaps = self._query(
                    f"SELECT captured_at, active_ads_count, total_ads_count FROM page_snapshots "
                    f"WHERE page_id={p} ORDER BY id DESC LIMIT 20", (val,))
                t["activity"] = {
                    "active_ads_count": (pg or {}).get("active_ads_count"),
                    "last_snapshot_at": (pg or {}).get("last_snapshot_at"),
                    "snapshots_count": (pg or {}).get("snapshots_count") or 0,
                    "page_likes": (pg or {}).get("page_likes") or 0,
                    "snapshots": list(reversed(snaps)),
                }
            elif typ == "domain":
                row = self._query_one(
                    f"SELECT COUNT(*) AS c FROM meta_ads WHERE ({mcond}) "
                    f"AND (store_domain = {p} OR query = {p})", (val, val))
            elif mkt == "global":
                # A foreign keyword is followed per country.
                row = self._query_one(
                    f"SELECT COUNT(*) AS c FROM meta_ads WHERE ({mcond}) AND query = {p} "
                    f"AND country = {p}", (val, (t.get("country") or "ALL").upper()))
            else:
                row = self._query_one(
                    f"SELECT COUNT(*) AS c FROM meta_ads WHERE ({mcond}) AND query = {p}", (val,))
            t["ads_count"] = int(row["c"]) if row and row.get("c") else 0
            owners = self._query(
                f"SELECT u.email FROM user_targets ut JOIN users u ON u.id = ut.user_id "
                f"WHERE ut.target_id={p} ORDER BY ut.created_at", (tid,))
            t["tracked_by"] = [o["email"] for o in owners]
        return rows

    @_invalidates_cache
    def migrate_user_targets(self) -> int:
        """One-time move to per-user competitors: extension pages go to the
        users tracking them, the remaining (admin-made) targets to the admins."""
        if self._query_one("SELECT 1 AS x FROM user_targets LIMIT 1"):
            return 0
        p = self._ph()
        moved = 0
        for up in self._query("SELECT user_id, page_id, tracked_at FROM user_pages"):
            name = (self._query_one(f"SELECT page_name FROM tracked_pages WHERE page_id={p}",
                                    (up["page_id"],)) or {}).get("page_name") or ""
            self.add_user_target(up["user_id"], "page", up["page_id"], label=name, source="extension")
            moved += 1
        admins = [r["id"] for r in self._query("SELECT id FROM users WHERE role='admin' ORDER BY id")]
        for t in self._query("SELECT * FROM targets"):
            if self._query_one(f"SELECT 1 AS x FROM user_targets WHERE target_id={p} LIMIT 1", (t["id"],)):
                continue
            for aid in admins:
                self.add_user_target(aid, t["type"], t["target_value"], label=t.get("label") or "",
                                     country=t.get("country") or "DZ",
                                     interval_hours=t.get("interval_hours") or 12.0)
                moved += 1
            if admins and not t.get("enabled"):
                self.set_user_target_enabled(None, t["id"], False)
        return moved

    # ── tracked pages (browser-extension integration) ─────────────────────
    def upsert_tracked_page(self, page_id, page_name: str = "", page_url: str = "",
                            page_likes: int = 0, platform: str = "", country: str = "DZ",
                            source: str = "extension") -> bool:
        """Insert or update a tracked page. Returns True when newly created."""
        pid = str(page_id or "").strip()
        if not pid:
            return False
        p = self._ph()
        existing = self._query_one(f"SELECT page_id FROM tracked_pages WHERE page_id={p}", (pid,))
        now = _now()
        if existing is None:
            self._execute(
                f"INSERT INTO tracked_pages (page_id, page_name, page_url, page_likes, platform, "
                f"country, source, enabled, first_tracked_at) "
                f"VALUES ({p},{p},{p},{p},{p},{p},{p},1,{p})",
                (pid, page_name or "", page_url or "", int(page_likes or 0),
                 platform or "", country or "DZ", source or "extension", now))
            is_new = True
        else:
            is_new = False
        updates, params = [], []
        if page_name:
            updates.append(f"page_name={p}"); params.append(page_name)
        if page_url:
            updates.append(f"page_url={p}"); params.append(page_url)
        if page_likes:
            updates.append(f"page_likes={p}"); params.append(int(page_likes))
        if platform:
            updates.append(f"platform={p}"); params.append(platform)
        if updates:
            params.append(pid)
            self._execute(f"UPDATE tracked_pages SET {', '.join(updates)} WHERE page_id={p}", tuple(params))
        return is_new

    def untrack_page(self, page_id) -> None:
        pid = str(page_id or "").strip()
        if not pid:
            return
        p = self._ph()
        self._execute(f"DELETE FROM tracked_pages WHERE page_id={p}", (pid,))
        self._execute(f"DELETE FROM page_snapshots WHERE page_id={p}", (pid,))
        self._execute(f"DELETE FROM user_pages WHERE page_id={p}", (pid,))

    def delete_all_tracked_pages(self) -> None:
        self._execute("DELETE FROM tracked_pages")
        self._execute("DELETE FROM page_snapshots")
        self._execute("DELETE FROM user_pages")

    def add_page_snapshot(self, page_id, active_ads_count: int = 0, total_ads_count: int = 0,
                          ad_ids=None, source: str = "extension") -> None:
        """Store one observation of a page and refresh its denormalized counters."""
        pid = str(page_id or "").strip()
        if not pid:
            return
        p = self._ph()
        now = _now()
        self._execute(
            f"INSERT INTO page_snapshots (page_id, captured_at, active_ads_count, total_ads_count, "
            f"ad_ids, source) VALUES ({p},{p},{p},{p},{p},{p})",
            (pid, now, int(active_ads_count or 0), int(total_ads_count or 0),
             json.dumps(ad_ids or [], ensure_ascii=False), source or "extension"))
        self._execute(
            f"UPDATE tracked_pages SET last_snapshot_at={p}, active_ads_count={p}, total_ads_count={p}, "
            f"snapshots_count=(SELECT COUNT(*) FROM page_snapshots WHERE page_id={p}) WHERE page_id={p}",
            (now, int(active_ads_count or 0), int(total_ads_count or 0), pid, pid))

    def list_tracked_pages(self, limit: int = 500, user_id: Optional[int] = None) -> list[dict]:
        """All tracked pages, or only those one user tracks. Each page lists the
        emails of the users tracking it (``tracked_by``)."""
        p = self._ph()
        if user_id is not None:
            pages = self._query(
                f"SELECT * FROM tracked_pages WHERE page_id IN "
                f"(SELECT page_id FROM user_pages WHERE user_id={p}) "
                f"ORDER BY COALESCE(last_snapshot_at, first_tracked_at) DESC LIMIT {p}",
                (int(user_id), limit))
        else:
            pages = self._query(
                f"SELECT * FROM tracked_pages ORDER BY COALESCE(last_snapshot_at, first_tracked_at) DESC LIMIT {p}",
                (limit,))
        for pg in pages:
            owners = self._query(
                f"SELECT u.email FROM user_pages up JOIN users u ON u.id = up.user_id "
                f"WHERE up.page_id={p} ORDER BY up.tracked_at", (pg["page_id"],))
            pg["tracked_by"] = [o["email"] for o in owners]
            snaps = self._query(
                f"SELECT captured_at, active_ads_count, total_ads_count FROM page_snapshots "
                f"WHERE page_id={p} ORDER BY id DESC LIMIT 20", (pg["page_id"],))
            pg["snapshots"] = list(reversed(snaps))
            row = self._query_one(f"SELECT COUNT(*) AS c FROM meta_ads WHERE page_id={p}", (pg["page_id"],))
            pg["ads_count"] = int(row["c"]) if row and row.get("c") else 0
        return pages

    def get_page_snapshots(self, page_id, limit: int = 100) -> list[dict]:
        p = self._ph()
        rows = self._query(
            f"SELECT * FROM page_snapshots WHERE page_id={p} ORDER BY id DESC LIMIT {p}",
            (str(page_id), limit))
        for r in rows:
            try:
                r["ad_ids"] = json.loads(r.get("ad_ids") or "[]")
            except Exception:
                r["ad_ids"] = []
        return rows


    # Compatibility wrappers for old keyword routes
    def add_keyword(self, query: str, type: str = "keyword", label: str = "") -> bool:
        return self.add_target(type=type, target_value=query, label=label)

    def list_keywords(self) -> list[dict]:
        targets = self.list_targets()
        return [{"id": t["id"], "query": t["target_value"], "type": t["type"],
                 "label": t["label"], "enabled": t["enabled"]} for t in targets]

    def delete_keyword(self, kw_id: int) -> None:
        self.delete_target(kw_id)

    def toggle_keyword(self, kw_id: int, enabled: bool) -> None:
        self.toggle_target(kw_id, enabled)

    # ── settings (schedule) ───────────────────────────────────────────────
    # ── users & authentication ───────────────────────────────────────────
    def create_user(self, email: str, password_hash: str, role: str = "user", is_active: int = 1) -> Optional[int]:
        p = self._ph()
        conn = self._connect()
        try:
            cur = conn.cursor()
            cols = ("email", "password_hash", "role", "is_active", "created_at")
            vals = (email.strip().lower(), password_hash, role, int(is_active), _now())
            placeholders = ", ".join([p] * len(cols))
            col_list = ", ".join(cols)
            if self.is_postgres:
                cur.execute(f"INSERT INTO users ({col_list}) VALUES ({placeholders}) RETURNING id", vals)
                new_id = cur.fetchone()[0]
            else:
                cur.execute(f"INSERT INTO users ({col_list}) VALUES ({placeholders})", vals)
                new_id = cur.lastrowid
            conn.commit()
            return int(new_id)
        except Exception as exc:
            logger.error("create_user failed: %s", exc)
            return None
        finally:
            conn.close()

    def get_user_by_email(self, email: str) -> Optional[dict]:
        return self._query_one(f"SELECT * FROM users WHERE email = {self._ph()}", (email.strip().lower(),))

    def get_user_by_id(self, user_id: int) -> Optional[dict]:
        return self._query_one(f"SELECT * FROM users WHERE id = {self._ph()}", (int(user_id),))

    def list_users(self) -> list[dict]:
        return self._query(
            "SELECT id, email, role, is_active, created_at, last_login_at, "
            "(SELECT COUNT(*) FROM user_ads ua WHERE ua.user_id = users.id) AS saved_ads_count, "
            "(SELECT COUNT(*) FROM user_pages up WHERE up.user_id = users.id) AS tracked_pages_count, "
            "(SELECT COUNT(*) FROM security_events se WHERE se.event = 'api_register' "
            " AND se.user_id = users.id) AS extension_signup_count "
            "FROM users ORDER BY id ASC")

    # ── server-side sessions ──────────────────────────────────────────────
    @staticmethod
    def _sid_hash(sid: str) -> str:
        import hashlib
        return hashlib.sha256((sid or "").encode("utf-8")).hexdigest()

    def create_session(self, user_id: int, days: float = 7.0, ip: str = "", user_agent: str = "") -> str:
        """New session for a user; returns the raw id to put in the cookie."""
        import secrets
        sid = secrets.token_urlsafe(32)
        now = datetime.now(timezone.utc)
        p = self._ph()
        self._execute(
            f"INSERT INTO user_sessions (sid_hash, user_id, created_at, last_seen_at, expires_at, ip, user_agent) "
            f"VALUES ({p},{p},{p},{p},{p},{p},{p})",
            (self._sid_hash(sid), int(user_id), now.isoformat(), now.isoformat(),
             (now + timedelta(days=days)).isoformat(), (ip or "")[:64], (user_agent or "")[:255]))
        return sid

    def get_session_user(self, sid: str) -> Optional[dict]:
        """The user of a live session (not revoked, not expired, user still
        existing and active), with the session row under ``_session``."""
        if not sid:
            return None
        p = self._ph()
        row = self._query_one(f"SELECT * FROM user_sessions WHERE sid_hash={p}", (self._sid_hash(sid),))
        if not row or row.get("revoked_at"):
            return None
        if (row.get("expires_at") or "") <= _now():
            return None
        user = self.get_user_by_id(int(row["user_id"]))
        if not user or not user.get("is_active"):
            return None
        user["_session"] = row
        return user

    def touch_session(self, sid: str) -> None:
        self._execute(f"UPDATE user_sessions SET last_seen_at={self._ph()} WHERE sid_hash={self._ph()}",
                      (_now(), self._sid_hash(sid)))

    def revoke_session(self, sid: str) -> None:
        self._execute(f"UPDATE user_sessions SET revoked_at={self._ph()} WHERE sid_hash={self._ph()} "
                      f"AND revoked_at IS NULL", (_now(), self._sid_hash(sid)))

    def revoke_user_sessions(self, user_id: int) -> int:
        """Log a user out everywhere. Returns how many sessions were live."""
        p = self._ph()
        row = self._query_one(f"SELECT COUNT(*) AS c FROM user_sessions WHERE user_id={p} AND revoked_at IS NULL",
                              (int(user_id),))
        self._execute(f"UPDATE user_sessions SET revoked_at={p} WHERE user_id={p} AND revoked_at IS NULL",
                      (_now(), int(user_id)))
        return int(row["c"]) if row else 0

    def purge_old_sessions(self, keep_days: int = 30) -> None:
        cut = (datetime.now(timezone.utc) - timedelta(days=keep_days)).isoformat()
        self._execute(f"DELETE FROM user_sessions WHERE expires_at < {self._ph()}", (cut,))

    # ── brute-force throttling ────────────────────────────────────────────
    def record_auth_attempt(self, kind: str, email: str, ip: str, success: bool) -> None:
        p = self._ph()
        self._execute(f"INSERT INTO auth_attempts (kind, email, ip, success, created_at) VALUES ({p},{p},{p},{p},{p})",
                      (kind, (email or "")[:254], (ip or "")[:64], 1 if success else 0, _now()))

    def count_failed_attempts(self, kind: str, minutes: int, email: str = "", ip: str = "") -> int:
        p = self._ph()
        cut = (datetime.now(timezone.utc) - timedelta(minutes=minutes)).isoformat()
        where, vals = "", []
        for col, val in (("email", email), ("ip", ip)):
            if val:
                where += f" AND {col}={p}"
                vals.append(val)
        if not vals:
            return 0
        row = self._query_one(
            f"SELECT COUNT(*) AS c FROM auth_attempts WHERE kind={p} AND success=0{where} AND created_at > {p}",
            (kind, *vals, cut))
        return int(row["c"]) if row else 0

    def has_login_from(self, kind: str, email: str, ip: str) -> bool:
        p = self._ph()
        return self._query_one(f"SELECT 1 AS x FROM auth_attempts WHERE kind={p} AND success=1 AND email={p} "
                               f"AND ip={p} LIMIT 1", (kind, email, ip)) is not None

    def count_user_targets(self, user_id: int) -> int:
        row = self._query_one(f"SELECT COUNT(*) AS c FROM user_targets WHERE user_id={self._ph()}", (int(user_id),))
        return int(row["c"]) if row else 0

    def ad_exists(self, ad_id) -> bool:
        return self._query_one(f"SELECT 1 AS x FROM meta_ads WHERE ad_id={self._ph()}", (str(ad_id),)) is not None

    def tracked_page_exists(self, page_id) -> bool:
        return self._query_one(f"SELECT 1 AS x FROM tracked_pages WHERE page_id={self._ph()}",
                               (str(page_id),)) is not None

    def count_attempts(self, kind: str, minutes: int, ip: str) -> int:
        p = self._ph()
        cut = (datetime.now(timezone.utc) - timedelta(minutes=minutes)).isoformat()
        row = self._query_one(f"SELECT COUNT(*) AS c FROM auth_attempts WHERE kind={p} AND ip={p} AND created_at > {p}",
                              (kind, ip, cut))
        return int(row["c"]) if row else 0

    def purge_auth_attempts(self, keep_days: int = 7) -> None:
        cut = (datetime.now(timezone.utc) - timedelta(days=keep_days)).isoformat()
        self._execute(f"DELETE FROM auth_attempts WHERE created_at < {self._ph()}", (cut,))

    # ── security audit log ────────────────────────────────────────────────
    def log_security_event(self, event: str, user_id: Optional[int] = None, email: str = "",
                           ip: str = "", detail: str = "") -> None:
        p = self._ph()
        try:
            self._execute(f"INSERT INTO security_events (created_at, event, user_id, email, ip, detail) "
                          f"VALUES ({p},{p},{p},{p},{p},{p})",
                          (_now(), event, user_id, (email or "")[:254], (ip or "")[:64], (detail or "")[:500]))
        except Exception as exc:  # auditing must never break the request
            logger.warning("security event not logged: %s", exc)

    def list_security_events(self, limit: int = 200, event: str = "") -> list[dict]:
        p = self._ph()
        if event:
            return self._query(f"SELECT * FROM security_events WHERE event={p} ORDER BY id DESC LIMIT {int(limit)}", (event,))
        return self._query(f"SELECT * FROM security_events ORDER BY id DESC LIMIT {int(limit)}")

    # ── extension tokens (hashed, revocable) ──────────────────────────────
    def migrate_plain_api_tokens(self) -> int:
        """Move tokens stored in clear (users.api_token) to hashed rows, so
        installed extensions keep working but the database holds no token."""
        p = self._ph()
        moved = 0
        for u in self._query("SELECT id, api_token FROM users WHERE api_token IS NOT NULL AND api_token != ''"):
            h = self._sid_hash(u["api_token"])
            if not self._query_one(f"SELECT id FROM api_tokens WHERE token_hash={p}", (h,)):
                self._execute(f"INSERT INTO api_tokens (user_id, token_hash, created_at) VALUES ({p},{p},{p})",
                              (int(u["id"]), h, _now()))
            self._execute(f"UPDATE users SET api_token=NULL WHERE id={p}", (int(u["id"]),))
            moved += 1
        return moved

    def create_api_token(self, user_id: int) -> str:
        """A new extension token (shown once; only its hash is stored)."""
        import secrets
        token = "adra_" + secrets.token_urlsafe(32)
        p = self._ph()
        self._execute(f"INSERT INTO api_tokens (user_id, token_hash, created_at) VALUES ({p},{p},{p})",
                      (int(user_id), self._sid_hash(token), _now()))
        return token

    def revoke_api_tokens(self, user_id: int) -> int:
        p = self._ph()
        row = self._query_one(f"SELECT COUNT(*) AS c FROM api_tokens WHERE user_id={p} AND revoked_at IS NULL",
                              (int(user_id),))
        self._execute(f"UPDATE api_tokens SET revoked_at={p} WHERE user_id={p} AND revoked_at IS NULL",
                      (_now(), int(user_id)))
        return int(row["c"]) if row else 0

    def count_api_tokens(self, user_id: int) -> int:
        row = self._query_one(f"SELECT COUNT(*) AS c FROM api_tokens WHERE user_id={self._ph()} AND revoked_at IS NULL",
                              (int(user_id),))
        return int(row["c"]) if row else 0

    def get_or_create_api_token(self, user_id: int) -> str:
        """Kept for callers: tokens are no longer readable once issued, so this
        always issues a new one (only its hash is stored)."""
        return self.create_api_token(user_id)

    def get_user_by_token(self, token: str) -> Optional[dict]:
        tok = (token or "").strip()
        if not tok:
            return None
        p = self._ph()
        row = self._query_one(f"SELECT id, user_id, last_used_at FROM api_tokens WHERE token_hash={p} "
                              f"AND revoked_at IS NULL", (self._sid_hash(tok),))
        if not row:
            return None
        last = row.get("last_used_at") or ""
        if not last or last < (datetime.now(timezone.utc) - timedelta(minutes=10)).isoformat():
            self._execute(f"UPDATE api_tokens SET last_used_at={p} WHERE id={p}", (_now(), row["id"]))
        return self.get_user_by_id(int(row["user_id"]))

    def update_user_status(self, user_id: int, is_active: bool) -> None:
        self._execute(f"UPDATE users SET is_active = {self._ph()} WHERE id = {self._ph()}", (1 if is_active else 0, int(user_id)))
        if not is_active:
            self.revoke_user_sessions(user_id)
            self.revoke_api_tokens(user_id)

    def update_user_role(self, user_id: int, role: str) -> None:
        self._execute(f"UPDATE users SET role = {self._ph()} WHERE id = {self._ph()}", (role, int(user_id)))

    def update_user_login(self, user_id: int) -> None:
        self._execute(f"UPDATE users SET last_login_at = {self._ph()} WHERE id = {self._ph()}", (_now(), int(user_id)))

    @_invalidates_cache
    def delete_user(self, user_id: int) -> None:
        p = self._ph()
        self._execute(f"DELETE FROM user_ads WHERE user_id = {p}", (int(user_id),))
        for row in self._query(f"SELECT target_id FROM user_targets WHERE user_id = {p}", (int(user_id),)):
            self.remove_user_target(int(user_id), int(row["target_id"]))
        self._execute(f"DELETE FROM user_pages WHERE user_id = {p}", (int(user_id),))
        self._execute(f"DELETE FROM winning_products WHERE user_id = {p}", (int(user_id),))
        self._execute(f"DELETE FROM user_sessions WHERE user_id = {p}", (int(user_id),))
        self._execute(f"DELETE FROM api_tokens WHERE user_id = {p}", (int(user_id),))
        self._execute(f"DELETE FROM users WHERE id = {p}", (int(user_id),))

    def get_settings(self) -> dict:
        rows = self._query("SELECT key, value FROM settings")
        return {r["key"]: r["value"] for r in rows}

    @_invalidates_cache
    def set_setting(self, key: str, value: str) -> None:
        if key in ("cta_filter_enabled", "cta_allowlist"):
            self._cta_cache = (0.0, None)
            self.mark_groups_stale()  # the summary only counts allowed CTAs
        if key == "arabic_only":
            self._arabic_cache = (0.0, None)
        p = self._ph()
        conn = self._connect()
        try:
            cur = conn.cursor()
            if self.is_postgres:
                cur.execute(
                    f"INSERT INTO settings (key, value) VALUES ({p},{p}) "
                    f"ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value", (key, value))
            else:
                cur.execute(
                    f"INSERT INTO settings (key, value) VALUES ({p},{p}) "
                    f"ON CONFLICT(key) DO UPDATE SET value = excluded.value", (key, value))
            conn.commit()
        finally:
            conn.close()
        if key in ("cta_filter_enabled", "cta_allowlist"):
            self._cta_cache = (0.0, None)
            self.mark_groups_stale()  # again: a rebuild may have raced the write

    # ── AI competitor reports ─────────────────────────────────────────────
    # A report still "running" after this long died with its process.
    AI_REPORT_STALE_MIN = 20
    AI_AUDIT_STALE_MIN = 60  # an audit makes one model call per product

    def store_ads_for_analysis(self, domains: list[str], user_id: Optional[int] = None,
                               limit: int = 5000) -> list[dict]:
        """Every ad whose store_domain is one of ``domains`` (exact match),
        newest launch first. ``user_id`` limits it to what that user may see."""
        doms = [d for d in dict.fromkeys(str(x or "").strip().lower() for x in domains) if d]
        if not doms:
            return []
        p = self._ph()
        where = [f"store_domain IN ({', '.join([p] * len(doms))})"]
        params: list = list(doms)
        if user_id is not None:
            where.append(self._user_scope_sql())
            params.extend(self._user_scope_params(user_id))
        return self._query(
            "SELECT ad_id, page_id, page_name, store_domain, platform, link_url, body, cta_text, "
            "is_active, start_date, stopped_at, days_active, collation_count, publisher_platforms, "
            "product_key, primary_niche, first_seen "
            f"FROM meta_ads WHERE {' AND '.join(where)} "
            f"ORDER BY start_date DESC LIMIT {int(limit)}", tuple(params))

    def store_domains_under(self, host: str, limit: int = 50) -> list[dict]:
        """Distinct store domains equal to ``host`` or one of its subdomains,
        with their ad counts."""
        h = str(host or "").strip().lower()
        if not h:
            return []
        p = self._ph()
        return self._query(
            f"SELECT store_domain, COUNT(*) AS ads FROM meta_ads "
            f"WHERE store_domain = {p} OR store_domain LIKE {p} "
            f"GROUP BY store_domain ORDER BY ads DESC LIMIT {int(limit)}",
            (h, "%." + h.replace("%", "")))

    def similar_store_domains(self, label: str, limit: int = 8) -> list[dict]:
        """Store domains containing ``label`` (suggestions when nothing matched)."""
        lab = str(label or "").strip().lower().replace("%", "").replace("_", "")
        if len(lab) < 3:
            return []
        p = self._ph()
        return self._query(
            f"SELECT store_domain, COUNT(*) AS ads FROM meta_ads WHERE store_domain LIKE {p} "
            f"GROUP BY store_domain ORDER BY ads DESC LIMIT {int(limit)}", ("%" + lab + "%",))

    def create_ai_report(self, **fields) -> int:
        cols = ("user_id", "store_domain", "platform", "status", "provider", "model", "lang",
                "note", "ads_count", "unique_texts", "tokens_est", "dossier", "created_at", "kind")
        row = dict(fields, status="running", created_at=_now())
        row.setdefault("kind", "report")
        vals = tuple(row.get(c) for c in cols)
        p = self._ph()
        conn = self._connect()
        try:
            cur = conn.cursor()
            sql = f"INSERT INTO ai_reports ({', '.join(cols)}) VALUES ({', '.join([p] * len(cols))})"
            if self.is_postgres:
                cur.execute(sql + " RETURNING id", vals)
                new_id = cur.fetchone()[0]
            else:
                cur.execute(sql, vals)
                new_id = cur.lastrowid
            conn.commit()
            return int(new_id)
        finally:
            conn.close()

    def finish_ai_report(self, rid: int, report: str = "", error: str = "",
                         prompt_tokens: Optional[int] = None,
                         completion_tokens: Optional[int] = None,
                         cost: Optional[float] = None, audit: Optional[str] = None) -> None:
        p = self._ph()
        self._execute(
            f"UPDATE ai_reports SET status={p}, report={p}, error={p}, prompt_tokens={p}, "
            f"completion_tokens={p}, cost={p}, finished_at={p}, audit=COALESCE({p}, audit) WHERE id={p}",
            ("error" if error else "done", report or "", (error or "")[:2000],
             prompt_tokens, completion_tokens, cost, _now(), audit, int(rid)))

    def progress_ai_report(self, rid: int, report: str, audit: Optional[str] = None) -> None:
        """Partial result of a running report (status stays 'running')."""
        p = self._ph()
        self._execute(
            f"UPDATE ai_reports SET report={p}, audit=COALESCE({p}, audit) "
            f"WHERE id={p} AND status='running'", (report or "", audit, int(rid)))

    def _ai_report_fresh(self, row: Optional[dict]) -> Optional[dict]:
        """Mark a long-dead "running" report as failed (on read)."""
        if row and row.get("status") == "running":
            try:
                started = datetime.fromisoformat(str(row.get("created_at")))
                age_min = (datetime.now(timezone.utc) - started).total_seconds() / 60
            except Exception:
                age_min = 0
            limit = self.AI_AUDIT_STALE_MIN if row.get("kind") == "audit" else self.AI_REPORT_STALE_MIN
            if age_min > limit:
                self.finish_ai_report(int(row["id"]), error="interrupted (server restarted?)")
                row = dict(row, status="error", error="interrupted (server restarted?)")
        return row

    def get_ai_report(self, rid: int) -> Optional[dict]:
        row = self._query_one(f"SELECT * FROM ai_reports WHERE id={self._ph()}", (int(rid),))
        return self._ai_report_fresh(row)

    def list_ai_reports(self, user_id: Optional[int] = None, domain: str = "",
                        limit: int = 100) -> list[dict]:
        p = self._ph()
        where, params = [], []
        if user_id is not None:
            where.append(f"user_id={p}")
            params.append(int(user_id))
        if domain:
            where.append(f"store_domain={p}")
            params.append(domain)
        clause = ("WHERE " + " AND ".join(where)) if where else ""
        rows = self._query(
            "SELECT id, user_id, store_domain, platform, status, kind, provider, model, lang, note, "
            "ads_count, unique_texts, tokens_est, prompt_tokens, completion_tokens, cost, error, "
            f"created_at, finished_at FROM ai_reports {clause} ORDER BY id DESC LIMIT {int(limit)}",
            tuple(params))
        return [self._ai_report_fresh(r) for r in rows]

    def count_ai_reports_since(self, user_id: int, since_iso: str) -> int:
        p = self._ph()
        row = self._query_one(
            f"SELECT COUNT(*) AS n FROM ai_reports WHERE user_id={p} AND created_at >= {p} "
            "AND COALESCE(provider, '') <> 'manual'",  # pasted AI Studio answers are free
            (int(user_id), since_iso))
        return int((row or {}).get("n") or 0)

    def delete_ai_report(self, rid: int) -> None:
        self._execute(f"DELETE FROM ai_reports WHERE id={self._ph()}", (int(rid),))

    # ── LightFunnels sales tracker ────────────────────────────────────────
    LF_STORE_FIELDS = ("label", "product_url", "account_id", "account_uid", "account_name",
                       "funnel_id", "currency", "enabled", "interval_hours",
                       "last_probed_at", "last_probe_status", "last_error",
                       "last_order_number", "last_checked_at", "created_by")

    def list_lf_stores(self, enabled_only: bool = False, owner_id: Optional[int] = None) -> list[dict]:
        p = self._ph()
        where, params = [], []
        if enabled_only:
            where.append("enabled=1")
        if owner_id is not None:
            where.append(f"created_by={p}")
            params.append(int(owner_id))
        clause = ("WHERE " + " AND ".join(where)) if where else ""
        return self._query(f"SELECT * FROM lf_stores {clause} ORDER BY COALESCE(last_order_number,0) DESC, id",
                           tuple(params))

    def count_lf_stores(self, owner_id: Optional[int] = None) -> int:
        p = self._ph()
        sql = "SELECT COUNT(*) AS n FROM lf_stores"
        params: tuple = ()
        if owner_id is not None:
            sql += f" WHERE created_by={p}"
            params = (int(owner_id),)
        row = self._query_one(sql, params)
        return int((row or {}).get("n") or 0)

    def count_enabled_lf_stores(self, owner_id: int) -> int:
        row = self._query_one(
            f"SELECT COUNT(*) AS n FROM lf_stores WHERE enabled=1 AND created_by={self._ph()}",
            (int(owner_id),))
        return int((row or {}).get("n") or 0)

    def get_lf_store(self, store_id: int) -> Optional[dict]:
        return self._query_one(f"SELECT * FROM lf_stores WHERE id={self._ph()}", (int(store_id),))

    def get_lf_store_by_host(self, host: str) -> Optional[dict]:
        return self._query_one(f"SELECT * FROM lf_stores WHERE store_host={self._ph()}",
                               (str(host or "").strip().lower(),))

    def add_lf_store(self, *, store_host: str, product_url: str, label: str = "",
                     account_id: str = "", account_uid: str = "", account_name: str = "",
                     funnel_id: str = "", currency: str = "", interval_hours: float = 12.0,
                     created_by: Optional[int] = None, enabled: int = 1) -> Optional[int]:
        """Track a store. Returns None when another user already tracks this host."""
        host = str(store_host or "").strip().lower()
        existing = self.get_lf_store_by_host(host)
        p = self._ph()
        if existing:
            owner = existing.get("created_by")
            if owner is not None and created_by is not None and int(owner) != int(created_by):
                return None  # someone else already tracks this storefront
            if owner is None and created_by is not None:
                # legacy row with no owner: adopt it instead of returning a
                # store the caller cannot see in their own list
                self._execute(f"UPDATE lf_stores SET created_by={p} WHERE id={p}",
                              (int(created_by), int(existing["id"])))
            self._execute(
                f"UPDATE lf_stores SET product_url={p}, label={p}, account_id={p}, account_uid={p}, "
                f"account_name={p}, funnel_id={p}, currency={p}, interval_hours={p} WHERE id={p}",
                (product_url, label or existing.get("label") or "", account_id or existing.get("account_id") or "",
                 account_uid or existing.get("account_uid") or "", account_name or existing.get("account_name") or "",
                 funnel_id or existing.get("funnel_id") or "", currency or existing.get("currency") or "",
                 float(interval_hours or 12.0), int(existing["id"])))
            return int(existing["id"])
        self._execute(
            f"INSERT INTO lf_stores (store_host, product_url, label, account_id, account_uid, account_name, "
            f"funnel_id, currency, enabled, interval_hours, created_by, created_at) "
            f"VALUES ({p},{p},{p},{p},{p},{p},{p},{p},{p},{p},{p},{p})",
            (host, product_url, label or "", account_id, account_uid, account_name, funnel_id,
             currency, 1 if enabled else 0, float(interval_hours or 12.0), created_by, _now()))
        row = self.get_lf_store_by_host(host)
        return int(row["id"]) if row else 0

    def update_lf_store(self, store_id: int, **fields) -> None:
        sets, params = [], []
        p = self._ph()
        for key, val in fields.items():
            if key not in self.LF_STORE_FIELDS:
                continue
            sets.append(f"{key}={p}")
            params.append(val)
        if not sets:
            return
        params.append(int(store_id))
        self._execute(f"UPDATE lf_stores SET {', '.join(sets)} WHERE id={p}", tuple(params))

    def delete_lf_store(self, store_id: int) -> None:
        p = self._ph()
        self._execute(f"DELETE FROM lf_probes WHERE store_id={p}", (int(store_id),))
        self._execute(f"DELETE FROM lf_stores WHERE id={p}", (int(store_id),))

    def add_lf_probe(self, store_id: int, *, kind: str = "probe", store_host: str = "",
                     account_id: str = "", funnel_id: str = "", order_name: str = "",
                     order_number: Optional[int] = None, order_id: str = "", currency: str = "",
                     total=None, state: str = "", city: str = "", phone: str = "", ip: str = "",
                     error: str = "", probed_at: str = "") -> int:
        p = self._ph()
        at = probed_at or _now()
        self._execute(
            f"INSERT INTO lf_probes (store_id, store_host, account_id, funnel_id, order_name, order_number, "
            f"order_id, currency, total, state, city, phone, ip, kind, error, probed_at) "
            f"VALUES ({p},{p},{p},{p},{p},{p},{p},{p},{p},{p},{p},{p},{p},{p},{p},{p})",
            (int(store_id), store_host, account_id, funnel_id, order_name,
             int(order_number) if order_number is not None else None, order_id, currency,
             float(total) if total is not None else None, state, city, phone, ip, kind, error, at))
        if kind == "probe" and order_number is not None:
            self.update_lf_store(store_id, last_order_number=int(order_number), last_probe_status="ok",
                                 last_probed_at=at, last_checked_at=at, last_error="")
        else:
            self.update_lf_store(store_id, last_probe_status=kind, last_checked_at=at, last_error=(error or "")[:500])
        row = self._query_one("SELECT MAX(id) AS id FROM lf_probes")
        return int((row or {}).get("id") or 0)

    def lf_store_probes(self, store_id: int, days: int = 30) -> list[dict]:
        since = (datetime.now(timezone.utc) - timedelta(days=max(1, int(days)))).isoformat()
        return self._query(
            f"SELECT * FROM lf_probes WHERE store_id={self._ph()} AND probed_at>={self._ph()} "
            "ORDER BY probed_at ASC, id ASC", (int(store_id), since))

    @staticmethod
    def _lf_parse_points(probes: list[dict]) -> list[tuple]:
        """Successful probes as sorted (UTC datetime, order_number) points."""
        points = []
        for p in probes:
            if p.get("kind") != "probe" or p.get("order_number") is None:
                continue
            raw = str(p.get("probed_at") or "")
            try:
                dt = datetime.fromisoformat(raw)
            except (TypeError, ValueError):
                d = _to_algeria_date(raw)
                if not d:
                    continue
                dt = datetime.combine(d, datetime.min.time(), tzinfo=ALGERIA_TZ)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            points.append((dt.astimezone(timezone.utc), int(p["order_number"])))
        points.sort(key=lambda x: x[0])
        return points

    @staticmethod
    def _lf_distribute(points: list[tuple]) -> tuple[dict, set]:
        """Spread each gap across the Algeria days it covers, by time share.

        A probe interval is [t1, t2] with t2's order being our own probe, so the
        customers' orders are ``n2 - n1 - 1``. We split that number over the days
        the interval spans (largest-remainder rounding keeps the day totals equal
        to the real total). Returns ({date: orders}, covered_dates).
        """
        daily: dict = {}
        covered: set = set()
        for dt, _n in points:
            covered.add(dt.astimezone(ALGERIA_TZ).date())
        for (t1, n1), (t2, n2) in zip(points, points[1:]):
            if t2 <= t1:
                continue
            total = (t2 - t1).total_seconds()
            jump = int(n2) - int(n1) - 1
            shares = []
            cur = t1
            while cur < t2:
                local = cur.astimezone(ALGERIA_TZ)
                next_midnight = datetime.combine(local.date() + timedelta(days=1),
                                                 datetime.min.time(), tzinfo=ALGERIA_TZ)
                seg_end = min(t2, next_midnight.astimezone(timezone.utc))
                secs = (seg_end - cur).total_seconds()
                if secs > 0:
                    shares.append((local.date(), secs))
                    covered.add(local.date())
                cur = seg_end
            if jump <= 0 or total <= 0 or not shares:
                continue
            raw = [jump * (secs / total) for _d, secs in shares]
            ints = [int(x) for x in raw]
            remainder = jump - sum(ints)
            order = sorted(range(len(raw)), key=lambda i: raw[i] - ints[i], reverse=True)
            for i in order[:max(0, remainder)]:
                ints[i] += 1
            for (day, _secs), val in zip(shares, ints):
                if val:
                    daily[day] = daily.get(day, 0) + val
        return daily, covered

    @classmethod
    def lf_orders_by_day(cls, probes: list[dict]) -> dict[str, int]:
        daily, _covered = cls._lf_distribute(cls._lf_parse_points(probes))
        return {d.isoformat(): v for d, v in sorted(daily.items())}

    @classmethod
    def lf_daily_series(cls, probes: list[dict], days: int = 7,
                        today: Optional[date] = None) -> list[dict]:
        """One row per date: {date, orders, measured}. ``measured`` is False when
        no probe covers that day, so the UI can show '—' instead of a fake 0."""
        days = max(1, int(days))
        today = today or algeria_today()
        horizon = today - timedelta(days=days - 1)
        daily, covered = cls._lf_distribute(cls._lf_parse_points(probes))
        out = []
        for i in range(days):
            d = horizon + timedelta(days=i)
            out.append({"date": d.isoformat(), "orders": int(daily.get(d, 0)), "measured": d in covered})
        return out

    @staticmethod
    def _lf_local_str(value: str) -> str:
        """An ISO timestamp rendered in Algeria time (the browser shows it as-is)."""
        v = str(value or "").strip()
        if not v:
            return ""
        try:
            dt = datetime.fromisoformat(v)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.astimezone(ALGERIA_TZ).strftime("%Y-%m-%d %H:%M")
        except (TypeError, ValueError):
            return v[:16].replace("T", " ")

    def lf_sales_overview(self, days: int = 7, owner_id: Optional[int] = None) -> list[dict]:
        """Per-store totals for the dashboard."""
        days = max(1, int(days))
        today = algeria_today()
        stores = self.list_lf_stores(owner_id=owner_id)
        out = []
        for s in stores:
            probes = self.lf_store_probes(int(s["id"]), days=days + 2)
            series = self.lf_daily_series(probes, days, today)
            today_row = series[-1] if series else {"orders": 0, "measured": False}
            yesterday_row = series[-2] if len(series) >= 2 else {"orders": 0, "measured": False}
            by_day = {x["date"]: x["orders"] for x in series if x["orders"]}
            ok = [p for p in probes if p.get("kind") == "probe"]
            out.append(dict(
                s,
                orders_today=int(today_row["orders"]),
                today_measured=bool(today_row["measured"]),
                orders_yesterday=int(yesterday_row["orders"]),
                yesterday_measured=bool(yesterday_row["measured"]),
                orders_window=int(sum(x["orders"] for x in series)),
                window_days=days,
                probes_window=len(ok),
                days=by_day,
                daily=series,
                updated_at_local=self._lf_local_str(s.get("last_checked_at") or s.get("last_probed_at") or ""),
                last_error_short=(s.get("last_error") or "")[:160],
            ))
        return out

    # ── store pixels ──────────────────────────────────────────────────────
    _PIXEL_NETWORK_SQL = (
        "SELECT a.domain FROM store_pixels a "
        "JOIN store_pixels b ON b.kind = a.kind AND b.pixel_id = a.pixel_id AND b.domain <> a.domain "
        "JOIN pixel_scans pa ON pa.domain = a.domain AND pa.status = 'found' "
        "JOIN pixel_scans pb ON pb.domain = b.domain AND pb.status = 'found' "
        "WHERE a.kind IN ('fb', 'tt') AND a.pixel_id NOT IN ("
        "SELECT pixel_id FROM store_pixels GROUP BY pixel_id HAVING COUNT(*) > 20)")

    _PIXEL_DONE = ("found", "none", "shared")

    def pixel_scan_candidates(self, limit: int = 40, now: Optional[datetime] = None) -> list[str]:
        """Stores whose pixels are due: never read first (most active ads
        first), then reads older than 14 days, failed ones after 3 days."""
        import pixels as px
        p = self._ph()
        now = now or datetime.now(timezone.utc)
        recheck = (now - timedelta(days=px.RECHECK_DAYS)).isoformat()
        retry = (now - timedelta(days=px.RETRY_DAYS)).isoformat()
        done = ", ".join(f"'{x}'" for x in self._PIXEL_DONE)
        rows = self._query(
            f"SELECT m.store_domain AS d, SUM(m.is_active) AS act, MAX(ps.domain) AS seen "
            f"FROM meta_ads m LEFT JOIN pixel_scans ps ON ps.domain = m.store_domain "
            f"WHERE m.store_domain IS NOT NULL AND m.store_domain <> '' "
            f"AND (m.market IS NULL OR m.market = 'dz') "
            f"AND (ps.domain IS NULL OR (ps.status IN ({done}) AND ps.checked_at < {p}) "
            f"OR (ps.status NOT IN ({done}) AND ps.checked_at < {p})) "
            f"GROUP BY m.store_domain "
            f"ORDER BY CASE WHEN MAX(ps.domain) IS NULL THEN 0 ELSE 1 END, SUM(m.is_active) DESC "
            f"LIMIT {int(limit) * 2}", (recheck, retry))
        out = [r["d"] for r in rows if not is_big_marketplace(r["d"])]
        return out[:int(limit)]

    def pixel_scan_urls(self, domain: str, n: int = 2) -> list[str]:
        """Latest product links of a store, one per Facebook page (so a host
        shared by many merchants shows two different owners)."""
        from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
        p = self._ph()
        rows = self._query(
            f"SELECT page_id, link_url FROM meta_ads WHERE store_domain = {p} "
            f"AND link_url LIKE {p} ORDER BY is_active DESC, collected_at DESC LIMIT 60", (domain, "http%"))
        out, pages = [], set()
        for r in rows:
            pid = str(r.get("page_id") or "")
            if pid in pages:
                continue
            try:
                parts = urlsplit(str(r["link_url"]).strip())
                q = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True)
                     if not k.lower().startswith(("utm_", "fbclid", "gclid", "ttclid"))]
                url = urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(q), ""))
            except ValueError:
                continue
            pages.add(pid)
            out.append(url)
            if len(out) >= n:
                break
        return out

    def save_pixel_scan(self, domain: str, status: str, pixels: dict, url: str = "", detail: str = "",
                        platform: str = "") -> None:
        """Store one store's read. A failed read keeps the pixels known before,
        and the platform seen before (a read that found none keeps the old one)."""
        p = self._ph()
        now = _now()
        self._execute(
            f"INSERT INTO pixel_scans (domain, status, checked_at, url, detail, platform) "
            f"VALUES ({p},{p},{p},{p},{p},{p}) "
            f"ON CONFLICT (domain) DO UPDATE SET status = excluded.status, checked_at = excluded.checked_at, "
            f"url = excluded.url, detail = excluded.detail, "
            f"platform = CASE WHEN excluded.platform <> '' THEN excluded.platform ELSE pixel_scans.platform END",
            (domain, status, now, (url or "")[:500], (detail or "")[:200], (platform or "")[:60]))
        if status not in self._PIXEL_DONE:
            return
        keep = {(k, str(i)) for k, ids in (pixels or {}).items() for i in ids}
        for r in self._query(f"SELECT kind, pixel_id FROM store_pixels WHERE domain = {p}", (domain,)):
            if (r["kind"], r["pixel_id"]) not in keep:
                self._execute(f"DELETE FROM store_pixels WHERE domain = {p} AND kind = {p} AND pixel_id = {p}",
                              (domain, r["kind"], r["pixel_id"]))
        for kind, pid in sorted(keep):
            self._execute(
                f"INSERT INTO store_pixels (domain, kind, pixel_id, first_seen, last_seen) VALUES ({p},{p},{p},{p},{p}) "
                f"ON CONFLICT (domain, kind, pixel_id) DO UPDATE SET last_seen = excluded.last_seen",
                (domain, kind, pid, now, now))

    def _pixel_links(self) -> tuple[dict, dict]:
        """(pixel -> domains, domain -> pixels) for stores that may be linked
        (hosts shared by many merchants left out)."""
        rows = self._query(
            "SELECT sp.domain, sp.kind, sp.pixel_id FROM store_pixels sp "
            "JOIN pixel_scans ps ON ps.domain = sp.domain WHERE ps.status = 'found'")
        by_pixel: dict = {}
        by_domain: dict = {}
        import pixels as px
        for r in rows:
            key = (r["kind"], r["pixel_id"])
            if key[0] not in px.LINK_KINDS:
                continue
            by_pixel.setdefault(key, set()).add(r["domain"])
            by_domain.setdefault(r["domain"], set()).add(key)
        return by_pixel, by_domain

    @staticmethod
    def _pixel_is_platform(key: tuple, domains: set) -> bool:
        import pixels as px
        return len(domains) > px.PLATFORM_MAX.get(key[0], 20)

    def _store_stats(self, domains: list[str]) -> dict:
        if not domains:
            return {}
        p = self._ph()
        out = {}
        for i in range(0, len(domains), 200):
            chunk = domains[i:i + 200]
            rows = self._query(
                f"SELECT store_domain AS d, COUNT(*) AS ads, SUM(is_active) AS active, "
                f"MIN(first_seen) AS first_seen, MAX(collected_at) AS last_seen FROM meta_ads "
                f"WHERE store_domain IN ({', '.join([p] * len(chunk))}) "
                f"AND (market IS NULL OR market = 'dz') GROUP BY store_domain", tuple(chunk))
            for r in rows:
                out[r["d"]] = r
        pages: dict = {}
        for i in range(0, len(domains), 200):
            chunk = domains[i:i + 200]
            for r in self._query(
                    f"SELECT store_domain AS d, page_id, MAX(page_name) AS name, COUNT(*) AS c FROM meta_ads "
                    f"WHERE store_domain IN ({', '.join([p] * len(chunk))}) AND page_id IS NOT NULL "
                    f"AND page_id <> '' GROUP BY store_domain, page_id", tuple(chunk)):
                pages.setdefault(r["d"], []).append({"page_id": r["page_id"], "name": r["name"] or "", "ads": int(r["c"])})
        for d, ps in pages.items():
            out.setdefault(d, {"d": d})["pages"] = sorted(ps, key=lambda x: -x["ads"])[:5]
        return out

    def pixel_network(self, domain: str, max_stores: int = 60) -> dict:
        """The stores tied to ``domain`` by a shared pixel (following the
        chain: A-B by one pixel, B-C by another), with their ad counts."""
        domain = (domain or "").strip().lower()
        p = self._ph()
        scan = self._query_one(f"SELECT status, checked_at, url, detail FROM pixel_scans WHERE domain = {p}",
                               (domain,))
        by_pixel, by_domain = self._pixel_links()
        own = [{"kind": k, "pixel_id": i} for k, i in sorted(
            (r["kind"], r["pixel_id"]) for r in self._query(
                f"SELECT kind, pixel_id FROM store_pixels WHERE domain = {p}", (domain,)))]
        seen = {domain}
        via: dict = {}
        frontier = [domain] if (scan or {}).get("status") == "found" else []
        while frontier and len(seen) < max_stores:
            nxt = []
            for d in frontier:
                for key in by_domain.get(d, ()):
                    doms = by_pixel.get(key, set())
                    if self._pixel_is_platform(key, doms):
                        continue
                    for o in sorted(doms):
                        if o not in seen and len(seen) < max_stores:
                            seen.add(o)
                            via[o] = key
                            nxt.append(o)
            frontier = nxt
        import pixels as px
        keys = sorted({k for d in seen for k in by_domain.get(d, ())} | {(x["kind"], x["pixel_id"]) for x in own})
        pixels_out = []
        for key in keys:
            doms = by_pixel.get(key, set())
            pixels_out.append({"kind": key[0], "pixel_id": key[1], "count": len(doms), "links": key[0] in px.LINK_KINDS,
                               "platform": self._pixel_is_platform(key, doms),
                               "domains": sorted(doms & seen)})
        stats = self._store_stats(sorted(seen))
        scans = {}
        if seen:
            ss = sorted(seen)
            for r in self._query(f"SELECT domain, status, checked_at FROM pixel_scans "
                                 f"WHERE domain IN ({', '.join([p] * len(ss))})", tuple(ss)):
                scans[r["domain"]] = r
        stores = []
        for d in seen:
            st = stats.get(d, {})
            key = via.get(d)
            stores.append({"domain": d, "ads": int(st.get("ads") or 0), "active": int(st.get("active") or 0),
                           "first_seen": st.get("first_seen") or "", "last_seen": st.get("last_seen") or "",
                           "pages": st.get("pages", []), "self": d == domain,
                           "via": {"kind": key[0], "pixel_id": key[1]} if key else None,
                           "scan_status": (scans.get(d) or {}).get("status", "")})
        stores.sort(key=lambda x: (not x["self"], -x["active"], -x["ads"]))
        return {"domain": domain, "scan": scan, "pixels": pixels_out, "stores": stores}

    def pixel_networks(self, limit: int = 50, min_stores: int = 2) -> dict:
        """Advertiser networks: groups of stores joined by shared pixels,
        biggest (active ads) first, plus scan coverage counters."""
        by_pixel, by_domain = self._pixel_links()
        parent: dict = {}

        def find(x):
            while parent.get(x, x) != x:
                parent[x] = parent.get(parent[x], parent[x])
                x = parent[x]
            return x

        for key, doms in by_pixel.items():
            if len(doms) < 2 or self._pixel_is_platform(key, doms):
                continue
            ds = sorted(doms)
            for d in ds:
                parent.setdefault(d, d)
            for o in ds[1:]:
                a, b = find(ds[0]), find(o)
                if a != b:
                    parent[b] = a
        groups: dict = {}
        for d in parent:
            groups.setdefault(find(d), set()).add(d)
        clusters = [sorted(g) for g in groups.values() if len(g) >= min_stores]
        all_doms = sorted({d for g in clusters for d in g})
        stats = self._store_stats(all_doms)
        out = []
        for g in clusters:
            keys = sorted({k for d in g for k in by_domain.get(d, ())
                           if len(by_pixel.get(k, set()) & set(g)) >= 2})
            stores = sorted(({"domain": d, "ads": int((stats.get(d) or {}).get("ads") or 0),
                              "active": int((stats.get(d) or {}).get("active") or 0),
                              "first_seen": (stats.get(d) or {}).get("first_seen") or "",
                              "pages": (stats.get(d) or {}).get("pages", [])[:2]} for d in g),
                            key=lambda x: (-x["active"], -x["ads"]))
            out.append({"stores": stores, "pixels": [{"kind": k, "pixel_id": i} for k, i in keys],
                        "ads": sum(s["ads"] for s in stores), "active": sum(s["active"] for s in stores),
                        "newest": max((s["first_seen"] for s in stores), default="")})
        out.sort(key=lambda c: (-c["active"], -len(c["stores"]), -c["ads"]))
        cov = {r["status"]: int(r["c"]) for r in self._query(
            "SELECT status, COUNT(*) AS c FROM pixel_scans GROUP BY status")}
        total = self._query_one(
            "SELECT COUNT(DISTINCT store_domain) AS c FROM meta_ads WHERE store_domain IS NOT NULL "
            "AND store_domain <> '' AND (market IS NULL OR market = 'dz')") or {}
        return {"networks": out[:int(limit)], "count": len(out),
                "coverage": {"stores": int(total.get("c") or 0), "scanned": sum(cov.values()), **cov}}

    def stores_by_pixel(self, pixel_id: str) -> dict:
        """Every store carrying one exact pixel / tag id, with its ad counts."""
        pid = str(pixel_id or "").strip()
        p = self._ph()
        rows = self._query(
            f"SELECT sp.domain, sp.kind, sp.first_seen, sp.last_seen, ps.status, ps.checked_at "
            f"FROM store_pixels sp LEFT JOIN pixel_scans ps ON ps.domain = sp.domain "
            f"WHERE sp.pixel_id = {p} ORDER BY sp.domain", (pid,))
        stats = self._store_stats(sorted({r["domain"] for r in rows}))
        stores = []
        for r in rows:
            st = stats.get(r["domain"], {})
            stores.append({"domain": r["domain"], "kind": r["kind"], "scan_status": r.get("status") or "",
                           "pixel_seen": r.get("last_seen") or "", "ads": int(st.get("ads") or 0),
                           "active": int(st.get("active") or 0), "first_seen": st.get("first_seen") or "",
                           "pages": st.get("pages", [])})
        stores.sort(key=lambda x: (-x["active"], -x["ads"]))
        import pixels as px
        kind = stores[0]["kind"] if stores else ""
        return {"pixel_id": pid, "kind": kind, "stores": stores,
                "platform": bool(kind) and len(stores) > px.PLATFORM_MAX.get(kind, 20)}

    def competitor_store_domains(self) -> dict:
        """{store domain: competitor label} of the admin's followed competitors
        (store competitors, and the stores page competitors advertise)."""
        p = self._ph()
        out: dict = {}
        for c in self.alert_competitors():
            if c["type"] == "domain":
                out[c["value"]] = c["label"]
            else:
                for r in self._query(f"SELECT DISTINCT store_domain FROM meta_ads WHERE page_id = {p} "
                                     f"AND store_domain IS NOT NULL AND store_domain <> ''", (c["value"],)):
                    out.setdefault(r["store_domain"], c["label"])
        return out

    def pixel_neighbors(self, domain: str) -> set:
        """Stores sharing a Facebook / TikTok pixel with ``domain`` directly
        (one small query; the full chain is ``pixel_network``)."""
        p = self._ph()
        rows = self._query(
            f"SELECT DISTINCT o.domain FROM store_pixels me JOIN store_pixels o "
            f"ON o.kind = me.kind AND o.pixel_id = me.pixel_id AND o.domain <> me.domain "
            f"JOIN pixel_scans ps ON ps.domain = o.domain AND ps.status = 'found' "
            f"WHERE me.domain = {p} AND me.kind IN ('fb', 'tt')", (domain,))
        return {r["domain"] for r in rows}

    def count_pixel_platforms(self) -> int:
        """Stores whose platform is known from their page or domain."""
        row = self._query_one("SELECT COUNT(*) AS c FROM pixel_scans WHERE platform IS NOT NULL AND platform <> ''")
        return int((row or {}).get("c") or 0)

    def requeue_all_pixel_scans(self) -> int:
        """Make every store due now: the scan loop re-reads them in its batches."""
        row = self._query_one("SELECT COUNT(*) AS c FROM pixel_scans")
        n = int((row or {}).get("c") or 0)
        self._execute("UPDATE pixel_scans SET checked_at = ''")
        return n

    def requeue_shared_pixel_scans(self) -> int:
        """Read again the stores the old shared-host rule set aside (it only
        ever caught single merchants using a pixel per product). Once."""
        if self.get_settings().get("pixel_shared_rule") == "3":
            return 0
        rows = self._query("SELECT COUNT(*) AS c FROM pixel_scans WHERE status = 'shared'")
        self._execute("UPDATE pixel_scans SET checked_at = '' WHERE status = 'shared'")
        self.set_setting("pixel_shared_rule", "3")
        return int((rows[0] if rows else {}).get("c") or 0)

    def store_first_seen(self, domain: str) -> str:
        row = self._query_one(f"SELECT MIN(first_seen) AS f FROM meta_ads WHERE store_domain = {self._ph()}",
                              (domain,))
        return str((row or {}).get("f") or "")

    def lf_due_stores(self, now: Optional[datetime] = None) -> list[dict]:
        """Enabled stores whose interval elapsed (auto-probe scheduler).

        A failed attempt (cooldown / HTTP block) is retried after
        ``LF_RETRY_MINUTES`` instead of the full interval, so one block does
        not freeze a storefront for a whole day."""
        now = now or datetime.now(timezone.utc)
        due = []
        for s in self.list_lf_stores(enabled_only=True):
            try:
                last = datetime.fromisoformat(s["last_checked_at"]) if s.get("last_checked_at") else None
            except (TypeError, ValueError):
                last = None
            if last is not None and last.tzinfo is None:
                last = last.replace(tzinfo=timezone.utc)
            hours = float(s.get("interval_hours") or 12.0)
            status = s.get("last_probe_status") or ""
            if status == "otp":
                hours = min(hours, LF_OTP_RETRY_HOURS)
            elif status not in ("", "ok", "running"):
                hours = min(hours, LF_RETRY_MINUTES / 60.0)
            if last is None or (now - last).total_seconds() >= hours * 3600:
                due.append(s)
        return due

    def reset_stale_lf_running(self) -> int:
        """Clear 'running' markers left by a previous process (a probe that was
        in flight when the app restarted). Without this the card stays on
        'updating…' forever and the probe button stays disabled."""
        p = self._ph()
        rows = self._query(
            f"SELECT id FROM lf_stores WHERE last_probe_status={p}", ("running",))
        if rows:
            self._execute(
                f"UPDATE lf_stores SET last_probe_status='error', "
                f"last_error={p} WHERE last_probe_status={p}",
                ("probe interrupted by a restart", "running"))
        return len(rows)


db = Database()

