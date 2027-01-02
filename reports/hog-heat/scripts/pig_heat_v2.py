#!/usr/bin/env python3
"""AlphaNotes Pig-Heat V2 Backend Engine.

Features:
- Private SQLite WAL database (6 core tables) outside the public git repository
- Append-only immutable raw response archive (raw/<source>/dt=YYYY-MM-DD/*.json.gz)
- Multi-source collectors:
  * Xiaohongshu PGY (TikHub, $0.02/call, 91-day sliding history)
  * Douyin Index (TikHub, $0.003/batch, auto-batched <= 4 keywords/call)
  * EastMoney A-share (366d) & HK (120d) hot rank (free direct HTTP)
  * Validated raw bars + dated QFQ factors (Sina, Tencent HK) & 10m intraday (Tencent)
- 4:4:2 Robust Composite Engine:
  * XHS geometric blend with automatic sparse fallback (e.g. Dekang HK)
  * Trading-day vs non-trading-day stratified 60-day robust z (zero lookahead)
  * Correlation-matrix variance correction for missing-source entities (e.g. Dongrui 2/3 sources)
  * Cross-market A/HK percentile normalization for EastMoney rank
- Lean public static export: fixed data/heat-v2.json + data/manifest.json (cache-busted by sha256)
- Online SQLite hot backup + GFS rotation + automated empty-directory restore verification
"""

from __future__ import annotations

import argparse
import datetime as dt
import fcntl
import gzip
import hashlib
import http.client
import json
import math
import os
import shutil
import sqlite3
import ssl
import sys
import tarfile
import tempfile
import time
import uuid
from pathlib import Path
from typing import Any
from urllib.parse import urlencode, urlsplit

import numpy as np
import pandas as pd
import requests

import market_quality as quality
import trading_calendar

CST = dt.timezone(dt.timedelta(hours=8))
SCRIPT_DIR = Path(__file__).resolve().parent
REPORT_DIR = SCRIPT_DIR.parent
DEFAULT_CONFIG_PATH = REPORT_DIR / "config" / "entities_v2.json"
DEFAULT_EXPORT_DIR = REPORT_DIR / "data"

TIKHUB_PGY_URL = "https://api.tikhub.io/api/v1/xiaohongshu/pgy/get_keyword_daily"
TIKHUB_DY_TREND_URL = "https://api.tikhub.io/api/v1/douyin/index/fetch_multi_keyword_hot_trend"
TIKHUB_USER_INFO_URL = "https://api.tikhub.io/api/v1/tikhub/user/get_user_info"
EM_A_HIS_URL = "https://emappdata.eastmoney.com/stockrank/getHisList"
EM_A_LATEST_URL = "https://emappdata.eastmoney.com/stockrank/getCurrentLatest"
EM_HK_HIS_URL = "https://emappdata.eastmoney.com/stockrank/getHisHkUsList"
EM_HK_LATEST_URL = "https://emappdata.eastmoney.com/stockrank/getCurrentHkUsLatest"
TX_QT_URL = "https://qt.gtimg.cn/q="
TX_KLINE_URL = "https://web.ifzq.gtimg.cn/appstock/app/fqkline/get"
TX_RAW_KLINE_URL = "https://web.ifzq.gtimg.cn/appstock/app/kline/kline"

EM_APP_ID = "appId01"
EM_GLOBAL_ID = "786e4c21-70dc-435a-93bb-38"

# Composite constants (fixed a priori — never tuned on returns)
ROLL_WIN = 60
MIN_BASE_TOTAL = 20
MIN_STRAT_OBS = 8
TANH_CAP = 3.0
SIGMA_FLOOR = 0.05
KAPPA = 10.0
CORR_WIN = 120
XHS_MODE_OBS = 30
# A day is a real-time first release when computed by the next morning run (weekends included).
FIRST_RELEASE_GRACE_DAYS = 2
COST_STALE_DAYS = 90
DEFAULT_RHO = 0.30
CALL_GAP_S = 1.0


def now_cst() -> dt.datetime:
    return dt.datetime.now(CST)


def iso_now() -> str:
    return now_cst().isoformat(timespec="seconds")


def new_run_id(job_type: str) -> str:
    return f"{now_cst().strftime('%Y%m%d-%H%M%S')}-{job_type}-{uuid.uuid4().hex[:6]}"


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def norm_cdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def _to_float(v: Any) -> float | None:
    if v is None or v == "":
        return None
    try:
        x = float(v)
        return x if math.isfinite(x) else None
    except (TypeError, ValueError):
        return None


def _r(v: float | None, digits: int = 2) -> float | None:
    if v is None or not math.isfinite(v):
        return None
    return round(float(v), digits)


def direct_session() -> requests.Session:
    """HTTP session bypassing any local proxy for direct CN/API access."""
    s = requests.Session()
    s.trust_env = False
    s.headers.update({"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36"})
    return s


def load_tikhub_key(env_path: Path | None = None) -> str | None:
    if os.environ.get("TIKHUB_API_KEY"):
        return os.environ["TIKHUB_API_KEY"].strip()
    raw = env_path or (Path(os.environ["TIKHUB_ENV_PATH"]) if os.environ.get("TIKHUB_ENV_PATH") else None)
    if raw is None or not raw.is_file():
        return None
    for line in raw.read_text(encoding="utf-8").splitlines():
        s = line.strip()
        if not s or s.startswith("#") or "=" not in s:
            continue
        k, v = s.split("=", 1)
        if k.strip() == "TIKHUB_API_KEY":
            return v.strip().strip('"').strip("'")
    return None


def get_data_dir(cli_dir: str | None = None) -> Path:
    val = cli_dir or os.environ.get("PIG_HEAT_DATA_DIR")
    if not val:
        raise RuntimeError("PIG_HEAT_DATA_DIR env var or --data-dir is required.")
    p = Path(val).expanduser().resolve()
    for sub in ("db", "raw", "exports", "backups/daily", "backups/weekly", "backups/monthly", "manifests"):
        (p / sub).mkdir(parents=True, exist_ok=True)
    return p


def atomic_write_bytes(target: Path, data: bytes) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(target.parent), prefix=".tmp_")
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp_path, 0o644)
        os.replace(tmp_path, target)
    except Exception:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        raise


def archive_raw(data_dir: Path, source: str, key: str, run_id: str, payload: Any) -> tuple[Path, str]:
    raw_bytes = json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
    digest = sha256_bytes(raw_bytes)
    dt_str = now_cst().strftime("%Y-%m-%d")
    safe_key = "".join(c if c.isalnum() or c in "-_." else "_" for c in key)
    out = data_dir / "raw" / source / f"dt={dt_str}" / f"{safe_key}__{run_id}.json.gz"
    if not out.exists():
        atomic_write_bytes(out, gzip.compress(raw_bytes, compresslevel=6))
    return out, digest


# ===================== SQLite WAL Schema (6 Core Tables) =====================

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS dim_entities (
    entity_id         TEXT PRIMARY KEY,
    tier              INTEGER NOT NULL CHECK(tier IN (1, 2, 0)),
    display_order     INTEGER NOT NULL,
    entity_type       TEXT NOT NULL CHECK(entity_type IN ('stock', 'sector_kw', 'index')),
    name              TEXT NOT NULL,
    tagline           TEXT NOT NULL,
    symbol            TEXT,
    tx_quote_code     TEXT,
    em_code           TEXT,
    em_pool_type      TEXT,
    exchange          TEXT,
    currency          TEXT NOT NULL DEFAULT 'CNY',
    search_keyword    TEXT NOT NULL,
    source_mask_json  TEXT NOT NULL,
    fundamentals_json TEXT,
    is_active         INTEGER NOT NULL DEFAULT 1,
    effective_from    TEXT NOT NULL,
    effective_to      TEXT,
    updated_at        TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS meta_sync_log (
    run_id              TEXT PRIMARY KEY,
    job_type            TEXT NOT NULL,
    started_at          TEXT NOT NULL,
    finished_at         TEXT,
    status              TEXT NOT NULL,
    source              TEXT,
    requests_count      INTEGER NOT NULL DEFAULT 0,
    estimated_cost_usd  REAL NOT NULL DEFAULT 0.0,
    actual_cost_usd     REAL NOT NULL DEFAULT 0.0,
    balance_after_usd   REAL,
    rows_written        INTEGER NOT NULL DEFAULT 0,
    rows_quarantined    INTEGER NOT NULL DEFAULT 0,
    published_manifest  TEXT,
    manifest_sha256     TEXT,
    error_summary       TEXT
);
CREATE INDEX IF NOT EXISTS idx_sync_log_month ON meta_sync_log(started_at, job_type);

CREATE TABLE IF NOT EXISTS fact_heat_daily (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    entity_id       TEXT NOT NULL REFERENCES dim_entities(entity_id),
    source          TEXT NOT NULL CHECK(source IN ('xhs_pgy', 'douyin_idx', 'em_rank', 'em_guba')),
    metric          TEXT NOT NULL,
    obs_date        TEXT NOT NULL,
    value           REAL,
    note_text       TEXT,
    quality_flag    TEXT NOT NULL DEFAULT 'ok',
    schema_tag      TEXT NOT NULL DEFAULT 'v2',
    fetched_at      TEXT NOT NULL,
    available_at    TEXT NOT NULL,
    is_first_seen   INTEGER NOT NULL DEFAULT 0,
    is_latest       INTEGER NOT NULL DEFAULT 1,
    run_id          TEXT NOT NULL REFERENCES meta_sync_log(run_id),
    raw_sha256      TEXT NOT NULL,
    UNIQUE(entity_id, source, metric, obs_date, schema_tag, raw_sha256)
);
CREATE INDEX IF NOT EXISTS idx_heat_daily_latest ON fact_heat_daily(entity_id, source, obs_date) WHERE is_latest = 1;
CREATE INDEX IF NOT EXISTS idx_heat_daily_obs ON fact_heat_daily(obs_date, source);

CREATE TABLE IF NOT EXISTS fact_heat_composite (
    entity_id            TEXT NOT NULL REFERENCES dim_entities(entity_id),
    obs_date             TEXT NOT NULL,
    algo_version         TEXT NOT NULL,
    xhs_level            REAL,
    xhs_idx              REAL,
    xhs_mode             TEXT,
    xhs_z                REAL,
    dy_level             REAL,
    dy_z                 REAL,
    em_rank              INTEGER,
    em_pool_size         INTEGER,
    em_pct_rank          REAL,
    em_post_cnt          INTEGER,
    em_z                 REAL,
    composite_h          REAL,
    composite_score      REAL,
    source_coverage      REAL NOT NULL,
    coverage_badge       TEXT NOT NULL,
    contrib_xhs          REAL,
    contrib_dy           REAL,
    contrib_em           REAL,
    missing_reasons_json TEXT,
    peak_note            TEXT,
    computed_at          TEXT NOT NULL,
    PRIMARY KEY (entity_id, obs_date, algo_version)
);
CREATE INDEX IF NOT EXISTS idx_heat_comp_date ON fact_heat_composite(obs_date, algo_version);

-- First value ever published for a (entity, day). Later recomputations never overwrite it.
CREATE TABLE IF NOT EXISTS fact_heat_first_release (
    entity_id         TEXT NOT NULL REFERENCES dim_entities(entity_id),
    obs_date          TEXT NOT NULL,
    algo_version      TEXT NOT NULL,
    composite_h       REAL NOT NULL,
    composite_score   REAL NOT NULL,
    source_coverage   REAL NOT NULL,
    coverage_mask     INTEGER NOT NULL,
    contrib_xhs       REAL,
    contrib_dy        REAL,
    contrib_em        REAL,
    first_computed_at TEXT NOT NULL,
    backfilled        INTEGER NOT NULL,
    PRIMARY KEY (entity_id, obs_date, algo_version)
);

CREATE TABLE IF NOT EXISTS fact_market_daily (
    symbol          TEXT NOT NULL,
    trade_date      TEXT NOT NULL,
    open            REAL,
    high            REAL,
    low             REAL,
    close           REAL NOT NULL,
    adj_close       REAL NOT NULL,
    pct_chg         REAL,
    amount_yi       REAL,
    volume_shares   INTEGER,
    pb_mrq          REAL,
    total_mcap_yi   REAL,
    fx_rate_cny     REAL NOT NULL DEFAULT 1.0,
    data_source     TEXT NOT NULL,
    updated_at      TEXT NOT NULL,
    PRIMARY KEY (symbol, trade_date)
);

CREATE TABLE IF NOT EXISTS fact_market_intraday (
    symbol          TEXT NOT NULL,
    trade_date      TEXT NOT NULL,
    slot_time       TEXT NOT NULL,
    price           REAL NOT NULL,
    prev_close      REAL,
    pct_chg         REAL,
    pe_ttm          REAL,
    pb_live         REAL,
    mcap_yi_cny     REAL,
    fx_rate_cny     REAL NOT NULL DEFAULT 1.0,
    data_source     TEXT NOT NULL DEFAULT 'tencent_qt',
    captured_at     TEXT NOT NULL,
    PRIMARY KEY (symbol, trade_date, slot_time)
);
CREATE INDEX IF NOT EXISTS idx_intraday_date ON fact_market_intraday(trade_date, slot_time);
"""


def open_db(db_path: Path, *, migrate: bool = True) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path), timeout=30.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode = WAL;")
    conn.execute("PRAGMA synchronous = NORMAL;")
    conn.execute("PRAGMA foreign_keys = ON;")
    conn.execute("PRAGMA busy_timeout = 10000;")
    if migrate:
        conn.executescript(SCHEMA_SQL)
        if "volume_shares" not in {row["name"] for row in conn.execute("PRAGMA table_info(fact_market_daily)")}:
            conn.execute("ALTER TABLE fact_market_daily ADD COLUMN volume_shares INTEGER")
        if "coverage_mask" not in {row["name"] for row in conn.execute("PRAGMA table_info(fact_heat_composite)")}:
            conn.execute("ALTER TABLE fact_heat_composite ADD COLUMN coverage_mask INTEGER")
    return conn


def sync_dim_entities(conn: sqlite3.Connection, cfg: dict[str, Any]) -> None:
    ts = iso_now()
    today = now_cst().strftime("%Y-%m-%d")
    with conn:
        for ent in cfg["entities"]:
            conn.execute(
                """
                INSERT INTO dim_entities (
                    entity_id, tier, display_order, entity_type, name, tagline,
                    symbol, tx_quote_code, em_code, em_pool_type, exchange, currency,
                    search_keyword, source_mask_json, fundamentals_json,
                    is_active, effective_from, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?)
                ON CONFLICT(entity_id) DO UPDATE SET
                    tier=excluded.tier,
                    display_order=excluded.display_order,
                    entity_type=excluded.entity_type,
                    name=excluded.name,
                    tagline=excluded.tagline,
                    symbol=excluded.symbol,
                    tx_quote_code=excluded.tx_quote_code,
                    em_code=excluded.em_code,
                    em_pool_type=excluded.em_pool_type,
                    exchange=excluded.exchange,
                    currency=excluded.currency,
                    search_keyword=excluded.search_keyword,
                    source_mask_json=excluded.source_mask_json,
                    fundamentals_json=excluded.fundamentals_json,
                    is_active=1,
                    updated_at=excluded.updated_at
                """,
                (
                    ent["entity_id"],
                    ent["tier"],
                    ent["display_order"],
                    ent["entity_type"],
                    ent["name"],
                    ent["tagline"],
                    ent.get("symbol"),
                    ent.get("tx_quote_code"),
                    ent.get("em_code"),
                    ent.get("em_pool_type"),
                    ent.get("exchange"),
                    ent.get("currency", "CNY"),
                    ent["search_keyword"],
                    json.dumps(ent["source_mask"], ensure_ascii=False),
                    json.dumps(ent["fundamentals"], ensure_ascii=False) if ent.get("fundamentals") else None,
                    today,
                    ts,
                ),
            )


def start_sync_log(
    conn: sqlite3.Connection,
    run_id: str,
    job_type: str,
    source: str,
    estimated_cost: float = 0.0,
) -> None:
    with conn:
        conn.execute(
            """
            INSERT INTO meta_sync_log (run_id, job_type, started_at, status, source, estimated_cost_usd)
            VALUES (?, ?, ?, 'running', ?, ?)
            """,
            (run_id, job_type, iso_now(), source, estimated_cost),
        )


def finish_sync_log(
    conn: sqlite3.Connection,
    run_id: str,
    status: str,
    requests_count: int = 0,
    actual_cost_usd: float = 0.0,
    balance_after_usd: float | None = None,
    rows_written: int = 0,
    rows_quarantined: int = 0,
    published_manifest: str | None = None,
    manifest_sha256: str | None = None,
    error_summary: str | None = None,
) -> None:
    with conn:
        conn.execute(
            """
            UPDATE meta_sync_log
            SET finished_at=?, status=?, requests_count=?, actual_cost_usd=?,
                balance_after_usd=?, rows_written=?, rows_quarantined=?,
                published_manifest=?, manifest_sha256=?, error_summary=?
            WHERE run_id=?
            """,
            (
                iso_now(),
                status,
                requests_count,
                actual_cost_usd,
                balance_after_usd,
                rows_written,
                rows_quarantined,
                published_manifest,
                manifest_sha256,
                error_summary,
                run_id,
            ),
        )


def month_spent_usd(conn: sqlite3.Connection, month_prefix: str | None = None) -> float:
    mp = month_prefix or now_cst().strftime("%Y-%m")
    row = conn.execute(
        """
        SELECT COALESCE(SUM(CASE WHEN status='running' THEN estimated_cost_usd ELSE actual_cost_usd END), 0.0) AS s
        FROM meta_sync_log
        WHERE started_at LIKE ? AND job_type IN ('heat_daily', 'douyin_backfill', 'probe')
        """,
        (f"{mp}%",),
    ).fetchone()
    return float(row["s"] if row else 0.0)


def insert_heat_records(
    conn: sqlite3.Connection,
    records: list[dict[str, Any]],
    run_id: str,
    raw_sha256: str,
    fetched_at: str,
    available_at: str | None = None,
    quarantine_if_all_empty: bool = True,
) -> tuple[int, int]:
    """Versioned append-only insert into fact_heat_daily.

    Never overwrites a verified `is_latest=1` record with empty/quarantined values.
    Returns (written_ok, quarantined).
    """
    if not records:
        return 0, 0
    avail = available_at or fetched_at
    settled_before = dt.datetime.fromisoformat(fetched_at).astimezone(CST).date()
    pools = {(r["entity_id"], r["obs_date"]): _to_float(r.get("value"))
             for r in records if r["source"] == "em_rank" and r["metric"] == "pool_size"}
    ranks = {(r["entity_id"], r["obs_date"]): _to_float(r.get("value"))
             for r in records if r["source"] == "em_rank" and r["metric"] == "rank"}
    dy_days = {}
    for r in records:
        if r["source"] == "douyin_idx" and r["metric"] == "hot_index":
            dy_days.setdefault(r["obs_date"], []).append(_to_float(r.get("value")))
    # The last batch may contain only one keyword. Do not treat its zero
    # endpoint as a confirmed collapse while the upstream index is settling.
    suspect = {d for d, values in dy_days.items()
               if not any(values) and (len(values) > 1 or d == max(dy_days))}
    non_null = sum(1 for r in records if r.get("value") is not None)
    is_quarantined_batch = quarantine_if_all_empty and non_null == 0

    written = 0
    quarantined = 0
    with conn:
        for r in records:
            ent_id = r["entity_id"]
            src = r["source"]
            metric = r["metric"]
            obs_date = r["obs_date"]
            val = _to_float(r.get("value"))
            note_text = r.get("note_text")
            schema_tag = r.get("schema_tag", "v2")
            qflag = "quarantined" if is_quarantined_batch else r.get("quality_flag", "ok" if val is not None else "missing")
            try:
                day = dt.date.fromisoformat(obs_date)
                valid = day.isoformat() == obs_date and day < settled_before
            except (ValueError, TypeError):
                valid = False
            if src == "em_rank":
                pool = pools.get((ent_id, obs_date))
                rank = ranks.get((ent_id, obs_date))
                valid = valid and pool and pool.is_integer() and 500 < pool < 100000 and (
                    rank and rank.is_integer() and 1 <= rank <= pool)
            if not valid or val is None or not 0 <= val <= 1e12 or (
                    src == "douyin_idx" and metric == "hot_index" and obs_date in suspect):
                qflag = "quarantined"

            # Check existing identical hash (idempotent)
            dup = conn.execute(
                """
                SELECT 1 FROM fact_heat_daily
                WHERE entity_id=? AND source=? AND metric=? AND obs_date=? AND schema_tag=? AND raw_sha256=?
                """,
                (ent_id, src, metric, obs_date, schema_tag, raw_sha256),
            ).fetchone()
            if dup:
                continue

            # Check if this business key has ever been seen with valid data
            prev = conn.execute(
                """
                SELECT id, value, quality_flag FROM fact_heat_daily
                WHERE entity_id=? AND source=? AND metric=? AND obs_date=? AND schema_tag=? AND is_latest=1
                """,
                (ent_id, src, metric, obs_date, schema_tag),
            ).fetchone()

            # Protect good historical data from being wiped out by late empty/null payloads
            if prev is not None and prev["value"] is not None and (val is None or qflag == "quarantined"):
                conn.execute(
                    """
                    INSERT INTO fact_heat_daily (
                        entity_id, source, metric, obs_date, value, note_text, quality_flag,
                        schema_tag, fetched_at, available_at, is_first_seen, is_latest, run_id, raw_sha256
                    ) VALUES (?, ?, ?, ?, ?, ?, 'quarantined', ?, ?, ?, 0, 0, ?, ?)
                    """,
                    (ent_id, src, metric, obs_date, val, note_text, schema_tag, fetched_at, avail, run_id, raw_sha256),
                )
                quarantined += 1
                continue

            is_first = 1 if prev is None else 0
            make_latest = 0 if qflag == "quarantined" else 1
            if make_latest and prev is not None:
                conn.execute(
                    """
                    UPDATE fact_heat_daily SET is_latest=0
                    WHERE entity_id=? AND source=? AND metric=? AND obs_date=? AND schema_tag=? AND is_latest=1
                    """,
                    (ent_id, src, metric, obs_date, schema_tag),
                )

            conn.execute(
                """
                INSERT INTO fact_heat_daily (
                    entity_id, source, metric, obs_date, value, note_text, quality_flag,
                    schema_tag, fetched_at, available_at, is_first_seen, is_latest, run_id, raw_sha256
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    ent_id, src, metric, obs_date, val, note_text, qflag,
                    schema_tag, fetched_at, avail, is_first, make_latest, run_id, raw_sha256,
                ),
            )
            if qflag == "quarantined":
                quarantined += 1
            else:
                written += 1
    return written, quarantined


def quarantine_unsettled_heat(conn):
    """Repair pre-gate all-zero dates in place without deleting any source versions."""
    with conn:
        invalid = conn.execute("""
            SELECT id,entity_id,obs_date FROM fact_heat_daily
            WHERE is_latest=1 AND source='douyin_idx' AND metric='hot_index' AND obs_date IN (
                SELECT obs_date FROM fact_heat_daily
                WHERE is_latest=1 AND source='douyin_idx' AND metric='hot_index'
                GROUP BY obs_date HAVING COUNT(*)>=2 AND MAX(value)=0 AND MIN(value)=0)
        """).fetchall()
        for r in invalid:
            conn.execute("UPDATE fact_heat_daily SET is_latest=0,quality_flag='quarantined' WHERE id=?", (r["id"],))
            conn.execute("""
                UPDATE fact_heat_daily SET is_latest=1 WHERE id=(
                    SELECT id FROM fact_heat_daily WHERE source='douyin_idx' AND metric='hot_index'
                    AND entity_id=? AND obs_date=? AND quality_flag='ok' AND value>0
                    ORDER BY fetched_at DESC,id DESC LIMIT 1)
            """, (r["entity_id"], r["obs_date"]))
    if invalid:
        print(f"[quality] quarantined {len(invalid)} all-zero Douyin points", file=sys.stderr)
    return len(invalid)


# ===================== Data Collectors =====================

class PaidTransportError(Exception):
    """No response. Post-handshake failures may have been billed."""

    def __init__(self, exc, *, sent):
        self.sent = sent
        stage = "possibly billed, not replayed" if sent else "before POST"
        super().__init__(f"{type(exc).__name__}: {stage}")


def paid_post(url, api_key, *, body=None, params=None):
    """Retry only TCP/TLS setup. Never replay a POST, including on redirects."""
    endpoint = urlsplit(url)
    quality.check(endpoint.scheme == "https" and endpoint.netloc == "api.tikhub.io", "paid endpoint")
    target = endpoint.path + ("?" + urlencode(params) if params else "")
    headers = {"Authorization": f"Bearer {api_key}", "Accept": "application/json"}
    if body is not None:
        headers["Content-Type"] = "application/json"
        body = json.dumps(body, ensure_ascii=False).encode()
    context = ssl.create_default_context(cafile=requests.certs.where())
    for attempt in range(3):
        conn = http.client.HTTPSConnection(endpoint.hostname, timeout=10, context=context)
        try:
            conn.connect()
            break
        except ssl.SSLCertVerificationError:
            conn.close()
            raise
        except OSError as exc:
            conn.close()
            if attempt == 2:
                raise PaidTransportError(exc, sent=False) from exc
            print(f"[heat] {type(exc).__name__} before POST; retrying connection", file=sys.stderr)
            time.sleep(2 ** attempt)
    try:
        conn.sock.settimeout(30)
        conn.request("POST", target, body=body, headers=headers)
        with conn.getresponse() as response:
            return response.status, response.read()
    except (OSError, http.client.HTTPException) as exc:
        raise PaidTransportError(exc, sent=True) from exc
    finally:
        conn.close()


def get_tikhub_balance(api_key: str) -> tuple[float | None, float | None]:
    try:
        r = direct_session().get(
            TIKHUB_USER_INFO_URL,
            headers={"Authorization": f"Bearer {api_key}"},
            timeout=15,
        )
        if r.status_code != 200:
            return None, None
        u = r.json().get("user_data") or r.json().get("data", {}).get("user_data") or {}
        return _to_float(u.get("balance")), _to_float(u.get("free_credit"))
    except Exception:
        return None, None


def parse_xhs_pgy_payload(entity_id: str, payload: dict[str, Any]) -> list[dict[str, Any]]:
    inner = payload.get("data", {})
    if isinstance(inner, dict) and "data" in inner and isinstance(inner["data"], dict):
        inner = inner["data"]
    daily = inner.get("dailyData") if isinstance(inner, dict) else None
    if not isinstance(daily, list):
        return []
    out: list[dict[str, Any]] = []
    field_map = {
        "searchScore": "search_score",
        "userNum": "user_num",
        "engageNum": "engage_num",
        "readNum": "read_num",
        "noteNum": "note_num",
    }
    for row in daily:
        d = row.get("dateKey") or row.get("date")
        if not d:
            continue
        obs_date = str(d)[:10]
        for raw_k, metric in field_map.items():
            out.append({
                "entity_id": entity_id,
                "source": "xhs_pgy",
                "metric": metric,
                "obs_date": obs_date,
                "value": _to_float(row.get(raw_k)),
            })
    return out


def parse_douyin_trend_payload(kw_to_entity: dict[str, str], payload: dict[str, Any]) -> list[dict[str, Any]]:
    data = payload.get("data") or {}
    hot_items = data.get("hot_list") or []
    out: list[dict[str, Any]] = []
    for item in hot_items:
        kw = item.get("keyword")
        ent_id = kw_to_entity.get(kw)
        if not ent_id:
            continue
        # Extract peak date notes (video titles + hot search terms)
        peak_notes: dict[str, str] = {}
        for tp in item.get("top_point_list") or []:
            raw_d = str(tp.get("date") or "")
            if len(raw_d) == 8:
                d_iso = f"{raw_d[:4]}-{raw_d[4:6]}-{raw_d[6:8]}"
                bits = []
                sp = tp.get("search_point_list") or []
                if sp:
                    bits.append("热搜：" + " / ".join(str(x) for x in sp[:3]))
                cl = tp.get("content_list") or []
                if cl and isinstance(cl[0], dict) and cl[0].get("title"):
                    bits.append("热门视频：" + str(cl[0]["title"])[:60])
                if bits:
                    peak_notes[d_iso] = "；".join(bits)

        for row in item.get("hot_list") or []:
            raw_d = str(row.get("datetime") or "")
            if len(raw_d) == 8:
                d_iso = f"{raw_d[:4]}-{raw_d[4:6]}-{raw_d[6:8]}"
                out.append({
                    "entity_id": ent_id,
                    "source": "douyin_idx",
                    "metric": "hot_index",
                    "obs_date": d_iso,
                    "value": _to_float(row.get("index")),
                    "note_text": peak_notes.get(d_iso),
                })
        for row in item.get("search_hot_list") or []:
            raw_d = str(row.get("datetime") or "")
            if len(raw_d) == 8:
                d_iso = f"{raw_d[:4]}-{raw_d[4:6]}-{raw_d[6:8]}"
                out.append({
                    "entity_id": ent_id,
                    "source": "douyin_idx",
                    "metric": "search_index",
                    "obs_date": d_iso,
                    "value": _to_float(row.get("index")),
                })
    return out


def fetch_em_rank(sess: requests.Session, ent: dict[str, Any]) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    em_code = quality.em_rank_code(ent) if ent.get("em_code") else None
    pool_type = ent.get("em_pool_type")
    if not em_code or not pool_type:
        return {}, []
    headers = {"Content-Type": "application/json"}
    if pool_type == "cn_a":
        r_his = sess.post(
            EM_A_HIS_URL,
            json={"appId": EM_APP_ID, "globalId": EM_GLOBAL_ID, "marketType": "", "srcSecurityCode": em_code, "yearType": "5"},
            headers=headers,
            timeout=15,
        )
        r_his.raise_for_status()
        his_json = r_his.json()
        pool_size = None
        try:
            r_lat = sess.post(
                EM_A_LATEST_URL,
                json={"appId": EM_APP_ID, "globalId": EM_GLOBAL_ID, "marketType": "", "srcSecurityCode": em_code},
                headers=headers,
                timeout=10,
            )
            if r_lat.status_code == 200:
                lat_d = r_lat.json().get("data") or {}
                ps = _to_float(lat_d.get("marketAllCount") or lat_d.get("allCount"))
                if ps and ps > 1000:
                    pool_size = ps
        except Exception:
            pass
    else:
        r_his = sess.post(
            EM_HK_HIS_URL,
            json={"appId": EM_APP_ID, "globalId": EM_GLOBAL_ID, "marketType": "000003", "srcSecurityCode": em_code},
            headers=headers,
            timeout=15,
        )
        r_his.raise_for_status()
        his_json = r_his.json()
        pool_size = None
        try:
            r_lat = sess.post(
                EM_HK_LATEST_URL,
                json={"appId": EM_APP_ID, "globalId": EM_GLOBAL_ID, "marketType": "000003", "srcSecurityCode": em_code},
                headers=headers,
                timeout=10,
            )
            if r_lat.status_code == 200:
                lat_d = r_lat.json().get("data") or {}
                ps = _to_float(lat_d.get("marketAllCount") or lat_d.get("allCount"))
                if ps and ps > 500:
                    pool_size = ps
        except Exception:
            pass

    quality.check(pool_size and pool_size.is_integer(), f"{em_code}: missing rank pool")
    rows = his_json.get("data") or []
    today_iso = now_cst().strftime("%Y-%m-%d")
    recs: list[dict[str, Any]] = []
    for row in rows:
        obs_date = str(row.get("calcTime") or "")[:10]
        rk = _to_float(row.get("rank"))
        # Exclude unsettled current-day partial rank so daily series stays strictly settled (<= T-1)
        if not obs_date or obs_date >= today_iso or rk is None or rk <= 0:
            continue
        recs.append({"entity_id": ent["entity_id"], "source": "em_rank", "metric": "rank", "obs_date": obs_date, "value": rk})
        recs.append({"entity_id": ent["entity_id"], "source": "em_rank", "metric": "pool_size", "obs_date": obs_date, "value": pool_size})
    quality.check(recs, f"{em_code}: empty rank history")
    return {"pool_size": pool_size, "data": rows}, recs


def volume_shares(value: Any, multiplier: int = 1) -> int | None:
    """BaoStock and Tencent HK report shares; Tencent SH/SZ/BJ volume is in 100-share lots."""
    if value is pd.NA or isinstance(value, bool):
        return None
    v = _to_float(value)
    if v is None or v < 0:
        return None
    shares = v * multiplier
    if shares > 2**53 - 1 or abs(shares - round(shares)) > 1e-6:
        return None
    return round(shares)


def tx_volume_shares(code: str, value: Any) -> int | None:
    if code.startswith("hk"):
        return volume_shares(value)
    if code.startswith(("sz", "sh", "bj")):
        return volume_shares(value, 100)
    return None


def fetch_tx_daily_kline(sess: requests.Session, tx_code: str, n_days: int = 400) -> pd.DataFrame:
    """Optional Tencent QFQ frame for volume backfills only. Never splice HFQ or raw bars."""
    def _pull(adj: str) -> list[list[Any]]:
        url = f"{TX_KLINE_URL}?param={tx_code},day,,,{n_days},{adj}"
        r = sess.get(url, timeout=15)
        r.raise_for_status()
        j = r.json()
        node = (j.get("data") or {}).get(tx_code) or {}
        return node.get(f"{adj}day") or []

    raw_rows = _pull("qfq")
    if not raw_rows:
        raise ValueError(f"{tx_code}: missing QFQ bars")

    records = []
    prev_adj = None
    for row in raw_rows:
        if len(row) < 6:
            continue
        d = str(row[0])[:10]
        o, c, h, low = _to_float(row[1]), _to_float(row[2]), _to_float(row[3]), _to_float(row[4])
        if c is None or c <= 0:
            continue
        adj_c = c
        pct = ((adj_c / prev_adj) - 1.0) * 100.0 if prev_adj and prev_adj > 0 else None
        prev_adj = adj_c
        records.append({
            "trade_date": d,
            "open": o,
            "high": h,
            "low": low,
            "close": c,
            "adj_close": adj_c,
            "pct_chg": pct,
            "amount_yi": None,
            "volume_shares": tx_volume_shares(tx_code, row[5]),
        })
    return pd.DataFrame(records)


def sync_stock_volumes(
    conn: sqlite3.Connection, cfg: dict[str, Any], baostock_dir: Path | None,
    tx_frames: dict[str, pd.DataFrame] | None = None,
) -> int:
    """Only update volumes on existing stock candles, never create or reprice daily rows."""
    sess = direct_session()
    updated = 0
    for ent in cfg["entities"]:
        if ent["entity_type"] != "stock":
            continue
        sym, code = ent["symbol"], ent["tx_quote_code"]
        volumes: dict[str, int] = {}
        frame = (tx_frames or {}).get(sym)
        has_daily = frame is not None and not frame.empty and {"trade_date", "volume_shares"} <= set(frame)
        if has_daily:
            # Normalized data (including Sina A-shares) is already in shares, never lots.
            for d, value in zip(frame["trade_date"], frame["volume_shares"]):
                vol = volume_shares(value)
                if vol is not None:
                    volumes[str(d)[:10]] = vol
        else:
            # A failed adjusted feed must not prevent backfilling existing candles.
            if not conn.execute(
                "SELECT 1 FROM fact_market_daily WHERE symbol=? AND volume_shares IS NULL LIMIT 1", (sym,)
            ).fetchone():
                continue
            try:
                resp = sess.get(TX_RAW_KLINE_URL, params={"param": f"{code},day,,,420,"}, timeout=15)
                resp.raise_for_status()
                for row in resp.json()["data"][code]["day"]:
                    if not isinstance(row, list) or len(row) < 6:
                        continue
                    vol = tx_volume_shares(code, row[5])
                    if vol is not None:
                        volumes[str(row[0])[:10]] = vol
            except (requests.RequestException, ValueError, TypeError, KeyError) as exc:
                print(f"[volume] tx fetch error for {sym}: {exc}", file=sys.stderr)

        # Prefer exact share counts where available (Tencent rounds A-share lots).
        if baostock_dir and not code.startswith("hk"):
            path = baostock_dir / f"{sym}.parquet"
            if path.is_file():
                try:
                    bs = pd.read_parquet(path, columns=["date", "volume"])
                    for d, value in zip(pd.to_datetime(bs["date"]).dt.strftime("%Y-%m-%d"), bs["volume"]):
                        vol = volume_shares(value)
                        if vol is not None and (d not in volumes or abs(vol - volumes[d]) <= 100):
                            volumes[d] = vol
                except (OSError, ValueError, TypeError, KeyError, ImportError) as exc:
                    print(f"[volume] BaoStock read error for {sym}: {exc}", file=sys.stderr)

        # Raw fallback / standalone backfill can never replace a verified observation.
        with conn:
            updated += conn.executemany(
                """UPDATE fact_market_daily SET volume_shares=?
                   WHERE symbol=? AND trade_date=? AND (volume_shares IS NULL OR (? AND volume_shares IS NOT ?))""",
                ((vol, sym, day, has_daily, vol) for day, vol in volumes.items()),
            ).rowcount
    return updated


def fetch_tx_realtime(sess: requests.Session, tx_codes: list[str]) -> dict[str, dict[str, Any]]:
    url = TX_QT_URL + ",".join(tx_codes)
    r = sess.get(url, timeout=12)
    r.raise_for_status()
    txt = r.content.decode("gbk", errors="replace")
    out: dict[str, dict[str, Any]] = {}
    for line in txt.strip().splitlines():
        if "=" not in line or "~" not in line:
            continue
        lhs, rhs = line.split("=", 1)
        code = lhs.replace("v_", "").strip()
        parts = rhs.strip().strip(';').strip('"').split("~")
        is_hk = code.startswith("hk")
        is_fx = code.startswith("wh")
        if len(parts) < (6 if is_fx else 33):
            continue
        if code not in tx_codes or code[2:] != parts[2]:
            continue
        if is_fx:
            out[code] = {"name": parts[1], "price": _to_float(parts[3]), "time_str": parts[5]}
            continue
        out[code] = {
            "name": parts[1],
            "price": _to_float(parts[3]),
            "volume_shares": tx_volume_shares(code, parts[6]),
            "prev_close": _to_float(parts[4]),
            "time_str": parts[30] if len(parts) > 30 else "",
            "chg": _to_float(parts[31]) if len(parts) > 31 else None,
            "pct_chg": _to_float(parts[32]) if len(parts) > 32 else None,
            "pe_ttm": _to_float(parts[39]) if len(parts) > 39 else None,
            "mcap_local_yi": _to_float(parts[45]) if len(parts) > 45 else None,
            "pb": None if (is_hk or code.startswith(("sh000", "sz159"))) else (_to_float(parts[46]) if len(parts) > 46 else None),
        }
    return out


def sync_market_daily(conn: sqlite3.Connection, cfg: dict[str, Any], baostock_dir: Path | None,
                      *, require_close: bool = False) -> int:
    """Rebuild one coherent window; network and validation precede all price writes."""
    run_id = new_run_id("market_daily")
    start_sync_log(conn, run_id, "market_daily", "sina_qfq+tencent_raw_hk")
    try:
        n = _sync_market_daily(conn, cfg, baostock_dir, run_id, require_close=require_close)
    except Exception as exc:
        finish_sync_log(conn, run_id, "failed", error_summary=str(exc)[:500])
        raise
    finish_sync_log(conn, run_id, "success", rows_written=n)
    return n


def _sync_market_daily(conn, cfg, baostock_dir, run_id, *, require_close=False):
    quality.validate_config(cfg)
    sess = direct_session()
    now = now_cst()
    data_dir = Path(conn.execute("PRAGMA database_list").fetchone()[2]).parent.parent
    targets = {b["tx_code"]: b["symbol"] for b in cfg["benchmarks"]}
    targets.update({e["tx_quote_code"]: e["symbol"] for e in cfg["entities"] if quality.is_core(e)})
    ext_targets = {e["tx_quote_code"]: e["symbol"] for e in cfg["entities"] if not quality.is_core(e)}

    def archive(code, payload):
        archive_raw(data_dir, "market_daily", code, run_id, payload)

    quotes = fetch_tx_realtime(sess, ["whHKDCNY", *targets, *ext_targets])
    archive("quotes", quotes)
    quality.validate_quote("whHKDCNY", quotes["whHKDCNY"], now)
    frames = {code: quality.fetch_history(sess, code, now, archive) for code in targets}
    snapshot = {code: frame.to_dict("records") for code, frame in frames.items()}
    quality.verify_batch(snapshot, quotes, now, require_close=require_close)
    ext_rejected = {}
    for code, sym in ext_targets.items():
        try:
            frame = quality.fetch_history(sess, code, now, archive, min_bars=quality.MIN_EXT_BARS)
            rows = frame.to_dict("records")
            quality.verify_batch({"sh000300": snapshot["sh000300"], code: rows}, quotes, now,
                                 require_close=require_close, ext_codes=frozenset([code]))
        except (quality.ClosingPending, ValueError, KeyError, TypeError, requests.RequestException) as exc:
            ext_rejected[code] = f"{type(exc).__name__}: {exc}"[:200]
            continue
        frames[code], snapshot[code], targets[code] = frame, rows, sym
    if ext_rejected:
        print(f"[market] extended pool kept previous rows for {sorted(ext_rejected)}: {ext_rejected}", file=sys.stderr)
    ts = iso_now()
    rows = []
    for code, sym in targets.items():
        bars = snapshot[code]
        previous = conn.execute(
            "SELECT MAX(trade_date) FROM fact_market_daily WHERE symbol=?", (sym,)
        ).fetchone()[0]
        quality.check(not previous or bars[-1]["trade_date"] >= previous, f"{sym}: regressing history")
        source = "tencent_raw+sina_qfq" if code.startswith("hk") else (
            "sina_index" if code.startswith("sh000") else "sina_raw+sina_qfq")
        fx = quotes["whHKDCNY"]["price"] if code.startswith("hk") else 1.
        for b in bars:
            rows.append((sym, b["trade_date"], b["open"], b["high"], b["low"], b["close"],
                         b["adj_close"], _to_float(b["pct_chg"]), int(b["volume_shares"]), fx, source, ts))
    with conn:
        conn.executemany("""
            INSERT INTO fact_market_daily
                (symbol,trade_date,open,high,low,close,adj_close,pct_chg,volume_shares,fx_rate_cny,data_source,updated_at)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(symbol,trade_date) DO UPDATE SET
                open=excluded.open, high=excluded.high, low=excluded.low, close=excluded.close,
                adj_close=excluded.adj_close, pct_chg=excluded.pct_chg, volume_shares=excluded.volume_shares,
                amount_yi=CASE WHEN fact_market_daily.data_source!='tencent' THEN fact_market_daily.amount_yi END,
                data_source=excluded.data_source, updated_at=excluded.updated_at
        """, rows)
    # These two raw providers already carry exact share counts. Never replace
    # them with a coarser or stale cache while supplementing missing volumes.
    sync_stock_volumes(conn, cfg, None, {targets[k]: v for k, v in frames.items()})
    return len(rows)


def sync_market_intraday(conn: sqlite3.Connection, data_dir: Path, cfg: dict[str, Any], force: bool = False) -> dict[str, Any]:
    now = now_cst()
    cal = trading_calendar.load_calendar()
    hk_session = cal.hk_session(now.date())
    hk_live = hk_session.kind == "full" or (hk_session.kind == "half" and now.time() <= dt.time(12, 10))
    # Skip outside trading hours unless forced (manual smoke test)
    if not force:
        closure = cal.cn_closure_reason(now)
        if closure:
            return {"skipped": "cn_market_closed", "reason": closure}
        hm = now.hour * 60 + now.minute
        in_am = 9 * 60 + 25 <= hm <= 11 * 60 + 35
        in_pm = 12 * 60 + 58 <= hm <= 15 * 60 + 10
        hk_only = 15 * 60 + 10 < hm <= 16 * 60 + 12  # HKEX continuous session + closing auction
        if not (in_am or in_pm or hk_only):
            return {"skipped": "outside_trading_hours"}
    else:
        hk_only = False
    if hk_only and not hk_live:
        return {"skipped": "hk_market_closed", "reason": hk_session.name or hk_session.kind}

    run_id = new_run_id("market_intraday")
    start_sync_log(conn, run_id, "market_intraday", "tencent_qt", 0.0)
    try:
        sess = direct_session()
        code_map: dict[str, tuple[str, dict[str, Any] | None, str]] = {}
        for b in cfg["benchmarks"]:
            code_map[b["tx_code"]] = (b["symbol"], None, "CNY")
        for e in cfg["entities"]:
            if e["entity_type"] == "stock" and quality.is_core(e):
                code_map[e["tx_quote_code"]] = (e["symbol"], e.get("fundamentals"), e.get("currency", "CNY"))
        if hk_only:
            code_map = {k: v for k, v in code_map.items() if v[2] == "HKD"}
        elif not hk_live:
            hk_state = "半日市已收盘" if hk_session.kind == "half" else "休市"
            print(f"[intraday] 港股{hk_state}（{now.date()} {hk_session.name}），本档不采集港股", file=sys.stderr)
            code_map = {k: v for k, v in code_map.items() if v[2] != "HKD"}

        quotes = fetch_tx_realtime(sess, ["whHKDCNY"] + list(code_map.keys()))
        archive_raw(data_dir, "market", "intraday_qt", run_id, quotes)
        hkd_cny = None
        rejected = {}

        # Round slot_time to nearest 10-minute mark
        slot_min = (now.minute // 10) * 10
        slot_time = f"{now.hour:02d}:{slot_min:02d}"
        cap_at = iso_now()

        written = 0
        with conn:
            for tx_code, (sym, fund, ccy) in code_map.items():
                try:
                    q = quotes[tx_code]
                    stamp = quality.validate_quote(tx_code, q, now, intraday=True)
                    if ccy == "HKD":
                        quality.validate_quote("whHKDCNY", quotes["whHKDCNY"], now)
                        hkd_cny = quotes["whHKDCNY"]["price"]
                except (KeyError, TypeError, ValueError) as exc:
                    # Reject the individual tick, never reuse a previous tick or FX.
                    # Database/configuration failures still abort the transaction.
                    rejected[tx_code] = str(exc)
                    continue
                q_date = stamp.date().isoformat()
                fx = hkd_cny if ccy == "HKD" else 1.0
                px = q["price"]
                # Keep PB and market cap on the same disclosed statement basis as the page.
                pb_live = px * fx / (fund.get("bvps_cny") or fund["bvps_local"]) if fund else None
                mcap = px * fund["total_shares_yi"] * fx if fund else None
                conn.execute(
                    """
                    INSERT INTO fact_market_intraday (
                        symbol, trade_date, slot_time, price, prev_close, pct_chg,
                        pe_ttm, pb_live, mcap_yi_cny, fx_rate_cny, data_source, captured_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'tencent_qt', ?)
                    ON CONFLICT(symbol, trade_date, slot_time) DO UPDATE SET
                        price=excluded.price, prev_close=excluded.prev_close, pct_chg=excluded.pct_chg,
                        pe_ttm=excluded.pe_ttm, pb_live=excluded.pb_live, mcap_yi_cny=excluded.mcap_yi_cny,
                        fx_rate_cny=excluded.fx_rate_cny, captured_at=excluded.captured_at
                    """,
                    (sym, q_date, slot_time, px, q.get("prev_close"), q.get("pct_chg"), q.get("pe_ttm"), pb_live, mcap, fx, cap_at),
                )
                written += 1

        quality.check(written > 0, f"no usable intraday quotes: {rejected}")
        status = "partial" if rejected else "success"
        finish_sync_log(conn, run_id, status, requests_count=1, rows_written=written,
                        rows_quarantined=len(rejected), error_summary=json.dumps(rejected) if rejected else None)
        return {"run_id": run_id, "slot_time": slot_time, "written": written, "hkd_cny": hkd_cny,
                "status": status, "rejected": rejected}
    except Exception as exc:
        finish_sync_log(conn, run_id, "failed", error_summary=str(exc))
        raise


# ===================== 4:4:2 Robust Composite Engine =====================

def compute_stratified_robust_z(
    y: pd.Series,
    is_trading_day: pd.Series,
    win: int = ROLL_WIN,
    min_total: int = MIN_BASE_TOTAL,
    min_strat: int = MIN_STRAT_OBS,
    cap: float = TANH_CAP,
    sigma_floor: float = SIGMA_FLOOR,
) -> pd.Series:
    """Zero-lookahead stratified robust z-score with soft tanh clipping.

    Splits the rolling [t-win, t-1] baseline into trading-day and non-trading-day pools
    so weekend search dips do not generate false crash signals.
    """
    vals = y.to_numpy(dtype=float)
    td = is_trading_day.to_numpy(dtype=bool)
    n = len(vals)
    out = np.full(n, np.nan, dtype=float)
    for i in range(n):
        if not np.isfinite(vals[i]):
            continue
        lo = max(0, i - win)
        hist_v = vals[lo:i]
        hist_td = td[lo:i]
        valid_mask = np.isfinite(hist_v)
        if valid_mask.sum() < min_total:
            continue
        same_mask = valid_mask & (hist_td == td[i])
        base = hist_v[same_mask] if same_mask.sum() >= min_strat else hist_v[valid_mask]
        med = float(np.median(base))
        mad = float(np.median(np.abs(base - med)))
        scale = max(1.4826 * mad, sigma_floor)
        z = (vals[i] - med) / scale
        out[i] = cap * math.tanh(z / cap)
    return pd.Series(out, index=y.index)


def compute_xhs_level(
    s_score: pd.Series,
    u_num: pd.Series,
    e_num: pd.Series,
    mode: str = "auto",
    decide_obs: int = XHS_MODE_OBS,
) -> tuple[pd.Series, str]:
    """Blend XHS PGY sub-metrics into a single positive level with sparse-keyword protection.

    In auto mode the sparse/normal decision is frozen on the first `decide_obs` valid days
    and the level is withheld for those days, so later data never rewrites earlier levels.
    """
    valid_s = s_score.dropna()
    use_sparse = mode == "sparse"
    decided_from = None
    first = valid_s.index[:decide_obs]
    if len(first) and mode in ("auto", "sparse"):
        decided_from = first[-1]
    if mode == "auto" and len(first):
        u_zero_rate = float((u_num.reindex(first).fillna(0.0) <= 0).mean())
        e_zero_rate = float((e_num.reindex(first).fillna(0.0) <= 0).mean())
        if u_zero_rate > 0.40 or e_zero_rate > 0.40:
            use_sparse = True

    def _withhold(lvl: pd.Series) -> pd.Series:
        if decided_from is None or len(valid_s) <= decide_obs:
            return lvl
        return lvl.where(lvl.index > decided_from)

    if use_sparse:
        # Sparse fallback (e.g. Dekang HK): prioritize searchScore, keep userNum lightly if present
        u_clean = u_num.fillna(0.0).clip(lower=0.0)
        s_clean = s_score.clip(lower=0.0)
        if float((u_clean.reindex(first) <= 0).mean()) > 0.60 if len(first) else True:
            lvl = s_clean + KAPPA
        else:
            lvl = np.exp(0.85 * np.log(s_clean + KAPPA) + 0.15 * np.log(u_clean + KAPPA))
        lvl = lvl.where(s_score.notna())
        return _withhold(lvl), "sparse"

    # Normal geometric blend: 0.50 searchScore + 0.30 userNum + 0.20 engageNum
    both_ok = s_score.notna() & u_num.notna() & e_num.notna()
    log_sum = (
        0.50 * np.log(s_score.clip(lower=0.0) + KAPPA)
        + 0.30 * np.log(u_num.clip(lower=0.0) + KAPPA)
        + 0.20 * np.log(e_num.clip(lower=0.0) + KAPPA)
    )
    lvl = np.exp(log_sum).where(both_ok)
    return _withhold(lvl), "normal"


def estimate_corr_matrix(z_df: pd.DataFrame, default_rho: float = DEFAULT_RHO) -> np.ndarray:
    """Correlation of the last CORR_WIN rows given. Callers pass only rows before the target day."""
    cols = ["xhs", "douyin", "em"]
    R = np.full((3, 3), default_rho, dtype=float)
    np.fill_diagonal(R, 1.0)
    tail = z_df[cols].tail(CORR_WIN)
    for i in range(3):
        for j in range(i + 1, 3):
            pair = tail[[cols[i], cols[j]]].dropna()
            if len(pair) >= 25:
                c = float(pair.iloc[:, 0].corr(pair.iloc[:, 1]))
                if math.isfinite(c):
                    c = max(-0.2, min(0.85, c))
                    R[i, j] = R[j, i] = c
    # Ensure positive definiteness
    eigvals = np.linalg.eigvalsh(R)
    if eigvals.min() <= 0.05:
        R = np.full((3, 3), default_rho, dtype=float)
        np.fill_diagonal(R, 1.0)
    return R


def rolling_corr_matrices(z_df: pd.DataFrame, default_rho: float = DEFAULT_RHO) -> list[np.ndarray]:
    """R_t from rows [t-CORR_WIN, t): a day's composite never depends on itself or later days."""
    return [estimate_corr_matrix(z_df.iloc[max(0, i - CORR_WIN):i], default_rho) for i in range(len(z_df))]


def coverage_mask(valid: np.ndarray) -> int:
    return int(valid[0]) * 1 + int(valid[1]) * 2 + int(valid[2]) * 4


def combine_442(
    z_df: pd.DataFrame,
    source_mask: dict[str, Any],
    weights: tuple[float, float, float] = (0.4, 0.4, 0.2),
    R: np.ndarray | list[np.ndarray] | None = None,
    entity_type: str = "stock",
) -> pd.DataFrame:
    """Compute 4:4:2 composite H, Score, coverage, badge, and per-source contributions.

    `R` may be one matrix or one matrix per row (see rolling_corr_matrices).
    """
    w_base = np.array(weights, dtype=float)
    if R is None:
        R = rolling_corr_matrices(z_df)
    R_rows = R if isinstance(R, list) else [R] * len(z_df)
    src_keys = ["xhs", "douyin", "em"]
    label_map = {"xhs": "小红书", "douyin": "抖音", "em": "东财"}

    rows = []
    for (idx, row), R in zip(z_df[src_keys].iterrows(), R_rows):
        v = np.array([row["xhs"], row["douyin"], row["em"]], dtype=float)
        allowed = np.array([bool(source_mask.get(k, 1)) for k in src_keys], dtype=bool)
        valid = np.isfinite(v) & allowed

        missing_reasons = {}
        for k, ok, al in zip(src_keys, valid, allowed):
            if not al:
                missing_reasons[k] = "unsupported" if entity_type == "stock" else "not_applicable"
            elif not ok:
                missing_reasons[k] = "missing_or_warmup"

        if valid.sum() < 2:
            # One source is a raw indicator, not a composite (especially after
            # quarantining an unsettled Douyin endpoint).
            rows.append((np.nan, np.nan, float(w_base[valid].sum()), "不足两源", np.nan, np.nan, np.nan,
                         json.dumps(missing_reasons, ensure_ascii=False), coverage_mask(valid)))
            continue

        wt = np.where(valid, w_base, 0.0)
        cov = float(wt.sum())
        wt = wt / cov
        denom = float(math.sqrt(max(float(wt @ R @ wt), 1e-6)))
        h_val = float(np.nansum(wt * np.where(valid, v, 0.0)) / denom)
        score = 100.0 * norm_cdf(h_val)
        contribs = [(float(wt[i] * v[i] / denom) if valid[i] else np.nan) for i in range(3)]

        # Build honest coverage badge
        if entity_type == "sector_kw":
            n_ok = int(valid[0]) + int(valid[1])
            badge = "2/2 社媒源" if n_ok == 2 else f"{n_ok}/2 社媒源"
        else:
            n_ok = int(valid.sum())
            if n_ok == 3:
                badge = "3/3 源"
            else:
                miss_lbl = "、".join(label_map[k] for k, ok in zip(src_keys, valid) if not ok)
                badge = f"{n_ok}/3 源 · 缺{miss_lbl}"

        rows.append((h_val, score, cov, badge, contribs[0], contribs[1], contribs[2],
                     json.dumps(missing_reasons, ensure_ascii=False), coverage_mask(valid)))

    return pd.DataFrame(
        rows,
        index=z_df.index,
        columns=["composite_h", "composite_score", "source_coverage", "coverage_badge", "contrib_xhs", "contrib_dy",
                 "contrib_em", "missing_reasons_json", "coverage_mask"],
    )


def recompute_all_composites(conn: sqlite3.Connection, cfg: dict[str, Any]) -> int:
    quarantine_unsettled_heat(conn)
    algo_ver = cfg["algo_version"]
    weights = (cfg["weights"]["xhs"], cfg["weights"]["douyin"], cfg["weights"]["em"])

    # Trading calendar from HS300 daily market records
    td_rows = conn.execute("SELECT trade_date FROM fact_market_daily WHERE symbol='sh.000300'").fetchall()
    trading_dates = {r["trade_date"] for r in td_rows}

    ts = iso_now()
    total_written = 0
    for ent in cfg["entities"]:
        if not quality.is_core(ent):
            continue  # the extended pool publishes raw EM ranks only, never a composite
        ent_id = ent["entity_id"]
        src_mask = ent["source_mask"]
        q = conn.execute(
            """
            SELECT source, metric, obs_date, value, note_text
            FROM fact_heat_daily
            WHERE entity_id=? AND is_latest=1 AND quality_flag IN ('ok', 'carried_over')
              AND obs_date < ?
            ORDER BY obs_date
            """,
            (ent_id, now_cst().strftime("%Y-%m-%d")),
        ).fetchall()
        if not q:
            raise ValueError(f"{ent_id}: missing heat history")

        raw_df = pd.DataFrame([dict(r) for r in q])
        min_d = raw_df["obs_date"].min()
        max_d = raw_df["obs_date"].max()
        dates = pd.date_range(min_d, max_d, freq="D").strftime("%Y-%m-%d")
        idx = pd.Index(dates, name="obs_date")
        is_td = pd.Series(
            [(d in trading_dates) if trading_dates else (dt.date.fromisoformat(d).weekday() < 5) for d in dates],
            index=idx,
        )

        def _series(src: str, metric: str) -> pd.Series:
            sub = raw_df[(raw_df["source"] == src) & (raw_df["metric"] == metric)]
            if sub.empty:
                return pd.Series(np.nan, index=idx, dtype=float)
            s = sub.drop_duplicates("obs_date", keep="last").set_index("obs_date")["value"].astype(float)
            return s.reindex(idx)

        # Peak notes from Douyin top_point_list
        note_sub = raw_df[raw_df["note_text"].notna() & (raw_df["note_text"] != "")]
        note_map = dict(zip(note_sub["obs_date"], note_sub["note_text"])) if not note_sub.empty else {}

        # 1) XHS level & z
        s_score = _series("xhs_pgy", "search_score")
        u_num = _series("xhs_pgy", "user_num")
        e_num = _series("xhs_pgy", "engage_num")
        xhs_lvl, xhs_mode = compute_xhs_level(s_score, u_num, e_num, mode=src_mask.get("xhs_mode", "auto"))
        xhs_med = xhs_lvl.shift(1).rolling(ROLL_WIN, min_periods=MIN_BASE_TOTAL).median()
        xhs_idx = 100.0 * xhs_lvl / xhs_med
        xhs_z = compute_stratified_robust_z(np.log(xhs_lvl), is_td)

        # 2) Douyin level & z
        dy_raw = _series("douyin_idx", "hot_index")
        dy_lvl = (dy_raw.clip(lower=0.0) + KAPPA).where(dy_raw.notna())
        dy_z = compute_stratified_robust_z(np.log(dy_lvl), is_td)

        # 3) EastMoney rank (cross-market pool normalized) & z
        em_rank = _series("em_rank", "rank")
        # The endpoint only reports today's pool; every fetch stamps it onto the whole history.
        # Keep the pool first recorded for each day instead of rewriting the past.
        em_pool = first_seen_series(conn, ent_id, "em_rank", "pool_size", idx)
        # Do not invent missing ranks or backfill pool sizes from the future.
        valid_rank = (em_pool > 500) & (em_rank >= 1) & (em_rank <= em_pool)
        em_rank = em_rank.where(valid_rank)
        em_pool = em_pool.where(valid_rank)
        em_pct_rank = em_rank / em_pool
        y_em = (-np.log(em_pct_rank.clip(lower=1e-6))).where(em_pct_rank.notna())
        em_z = compute_stratified_robust_z(y_em, is_td)

        z_df = pd.DataFrame({"xhs": xhs_z, "douyin": dy_z, "em": em_z}, index=idx)
        comp = combine_442(z_df, src_mask, weights=weights, R=rolling_corr_matrices(z_df),
                           entity_type=ent["entity_type"])

        with conn:
            conn.execute(
                "DELETE FROM fact_heat_composite WHERE entity_id=? AND algo_version=?",
                (ent_id, algo_ver),
            )
            for d in dates:
                c_row = comp.loc[d]
                conn.execute(
                    """
                    INSERT INTO fact_heat_composite (
                        entity_id, obs_date, algo_version,
                        xhs_level, xhs_idx, xhs_mode, xhs_z,
                        dy_level, dy_z,
                        em_rank, em_pool_size, em_pct_rank, em_post_cnt, em_z,
                        composite_h, composite_score, source_coverage, coverage_badge,
                        contrib_xhs, contrib_dy, contrib_em, missing_reasons_json, peak_note, computed_at,
                        coverage_mask
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        ent_id, d, algo_ver,
                        _to_float(xhs_lvl.loc[d]), _to_float(xhs_idx.loc[d]), xhs_mode, _to_float(xhs_z.loc[d]),
                        _to_float(dy_lvl.loc[d]), _to_float(dy_z.loc[d]),
                        int(em_rank.loc[d]) if pd.notna(em_rank.loc[d]) else None,
                        int(em_pool.loc[d]) if pd.notna(em_pool.loc[d]) else None,
                        _to_float(em_pct_rank.loc[d]),
                        _to_float(em_z.loc[d]),
                        _to_float(c_row["composite_h"]), _to_float(c_row["composite_score"]),
                        float(c_row["source_coverage"]), str(c_row["coverage_badge"]),
                        _to_float(c_row["contrib_xhs"]), _to_float(c_row["contrib_dy"]), _to_float(c_row["contrib_em"]),
                        str(c_row["missing_reasons_json"]), note_map.get(d), ts,
                        int(c_row["coverage_mask"]),
                    ),
                )
                total_written += 1
                if pd.notna(c_row["composite_h"]):
                    computed = dt.datetime.fromisoformat(ts).date()
                    conn.execute(
                        """
                        INSERT OR IGNORE INTO fact_heat_first_release (
                            entity_id, obs_date, algo_version, composite_h, composite_score, source_coverage,
                            coverage_mask, contrib_xhs, contrib_dy, contrib_em, first_computed_at, backfilled
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            ent_id, d, algo_ver, float(c_row["composite_h"]), float(c_row["composite_score"]),
                            float(c_row["source_coverage"]), int(c_row["coverage_mask"]),
                            _to_float(c_row["contrib_xhs"]), _to_float(c_row["contrib_dy"]),
                            _to_float(c_row["contrib_em"]), ts,
                            int((computed - dt.date.fromisoformat(d)).days > FIRST_RELEASE_GRACE_DAYS),
                        ),
                    )
    return total_written


def first_seen_series(conn: sqlite3.Connection, ent_id: str, source: str, metric: str, idx: pd.Index) -> pd.Series:
    rows = conn.execute(
        """
        SELECT obs_date, value FROM fact_heat_daily
        WHERE entity_id=? AND source=? AND metric=? AND quality_flag='ok' AND value IS NOT NULL
        ORDER BY obs_date, fetched_at, id
        """,
        (ent_id, source, metric),
    ).fetchall()
    first: dict[str, float] = {}
    for r in rows:
        first.setdefault(r["obs_date"], float(r["value"]))
    return pd.Series(first, dtype=float).reindex(idx)


# ===================== Static Lean Export (heat-v2.json + manifest.json) =====================

STRESS_TEST_DISCLAIMER = (
    "条件压力测试（不计新增授信、再融资、资本开支及非生猪业务现金流）："
    "按当期全国外三元现货均价（加计区域溢价）与未过期完全成本（含折旧）静态测算货币资金可覆盖月数；"
    "A 股货币资金为三季报含受限资金口径，缺可靠未过期成本标的严格留空。"
)


def compute_safety_metrics(
    fund: dict[str, Any],
    spot_latest_price: float | None,
    cost_stale: bool,
) -> dict[str, Any]:
    """Compute cycle-bottom survival safety margin & conditional cash runway."""
    cash = _to_float(fund.get("cash_yi"))
    unres_cash = _to_float(fund.get("unrestricted_cash_yi"))
    sdebt = _to_float(fund.get("short_debt_yi"))
    ratio = _r(cash / sdebt, 2) if (cash is not None and sdebt is not None and sdebt > 0) else None
    unres_ratio = (
        _r(unres_cash / sdebt, 2)
        if (unres_cash is not None and sdebt is not None and sdebt > 0)
        else None
    )

    cost = _to_float(fund.get("cost_latest_kg"))
    heads = _to_float(fund.get("run_rate_heads_wan"))
    weight = _to_float(fund.get("weight_kg")) or 120.0
    prem = _to_float(fund.get("regional_premium_kg")) or 0.0

    stress_eff_px = None
    stress_margin_kg = None
    stress_burn_yi = None
    stress_runway_m = None
    stress_status = "missing_cost"
    stress_reason: str | None = None

    if cash is None or heads is None or heads <= 0:
        stress_status = "missing_inputs"
        stress_reason = "缺少现金或出栏基数，不予测算"
    elif cost is None or cost_stale:
        stress_status = "missing_cost"
        stress_reason = "缺少有效未过期完全成本，按口径严格留空"
    elif spot_latest_price is None or spot_latest_price <= 0:
        stress_status = "missing_spot"
        stress_reason = "当期现货报价缺失，暂不测算"
    else:
        stress_eff_px = _r(spot_latest_price + prem, 2)
        margin_kg = (spot_latest_price + prem) - cost
        stress_margin_kg = _r(margin_kg, 2)
        if margin_kg >= 0:
            stress_status = "cash_positive"
            stress_burn_yi = 0.0
            stress_runway_m = None
            stress_reason = "当期现货价高于完全成本（静态无经营失血）"
        else:
            # 1 万头 * weight_kg * 1 元/kg = weight_kg 万元 = weight_kg / 1e4 亿元
            monthly_burn = (heads / 12.0) * weight * abs(margin_kg) / 1e4
            stress_burn_yi = _r(monthly_burn, 2)
            stress_status = "burning"
            stress_runway_m = _r(cash / monthly_burn, 1) if monthly_burn > 1e-6 else None

    return {
        "cash_yi": _r(cash, 2) if cash is not None else None,
        "unrestricted_cash_yi": _r(unres_cash, 2) if unres_cash is not None else None,
        "short_debt_yi": _r(sdebt, 2) if sdebt is not None else None,
        "short_debt_breakdown": fund.get("short_debt_breakdown"),
        "cash_short_debt_ratio": ratio,
        "unrestricted_cash_short_debt_ratio": unres_ratio,
        "cash_basis": fund.get("cash_basis"),
        "short_debt_basis": fund.get("short_debt_basis"),
        "ocf_q_yi": _r(_to_float(fund.get("ocf_q_yi")), 2) if fund.get("ocf_q_yi") is not None else None,
        "ocf_period": fund.get("ocf_period"),
        "safety_lag_note": fund.get("safety_lag_note"),
        "stress_spot_kg": _r(spot_latest_price, 2) if spot_latest_price is not None else None,
        "stress_effective_price_kg": stress_eff_px,
        "stress_margin_kg": stress_margin_kg,
        "stress_monthly_burn_yi": stress_burn_yi,
        "stress_runway_months": stress_runway_m,
        "stress_status": stress_status,
        "stress_reason": stress_reason,
        "stress_disclaimer": STRESS_TEST_DISCLAIMER,
    }


def build_universe(conn: sqlite3.Connection, cfg: dict[str, Any], market_date: str, hkd_cny: float,
                   basket_cfg: dict[str, Any], sessions_cn: list[str], member_adj: dict[str, dict[str, float]],
                   flows: dict[str, Any] | None = None,
                   spot_latest_price: float | None = None,
                   ) -> list[dict[str, Any]]:
    """One row per listed stock (core + 885573 extended pool) for the screening table.

    Nothing is interpolated: a stock without a verified daily bar, rank or revenue split
    shows the field as missing with the reason it carries in the config."""
    import hog_flows

    turnover_latest = (flows or {}).get("universe_turnover_latest") or {}
    basket_full_all, _ = build_hog_basket(
        basket_cfg["members"], sessions_cn, member_adj, basket_cfg["min_members"]
    )
    rows = []
    for ent in sorted(cfg["entities"], key=lambda x: x["display_order"]):
        if ent["entity_type"] != "stock":
            continue
        f, rev = ent["fundamentals"], ent.get("hog_revenue") or {}
        hk = ent["currency"] == "HKD"
        fx = hkd_cny if hk else 1.0
        # Load 35 bars so HK stocks (whose holidays differ from mainland) still share >= 21 common days with the basket.
        bars = conn.execute(
            "SELECT trade_date, close, adj_close, pct_chg FROM fact_market_daily WHERE symbol=? "
            "ORDER BY trade_date DESC LIMIT 35", (ent["symbol"],)).fetchall()[::-1]
        last = bars[-1] if bars else None
        ret_20d = rs_basket = start = None
        if len(bars) >= 21:
            b21 = bars[-21:]
            start = b21[0]["trade_date"]
            ret_20d = b21[-1]["adj_close"] / b21[0]["adj_close"] - 1
            if ent["entity_id"] in basket_cfg["members"]:
                level, _ = build_hog_basket(
                    basket_cfg["members"], sessions_cn, member_adj, basket_cfg["min_members"],
                    exclude=ent["entity_id"],
                )
            else:
                level = basket_full_all
            bar_adj = {b["trade_date"]: float(b["adj_close"]) for b in bars}
            common_bk = [b["trade_date"] for b in bars if b["trade_date"] in level]
            if len(common_bk) >= 21:
                d0, d1 = common_bk[-21], common_bk[-1]
                rs_basket = (bar_adj[d1] / bar_adj[d0]) / (level[d1] / level[d0]) - 1
        rank = {r["metric"]: (r["obs_date"], r["value"]) for r in conn.execute(
            """SELECT metric, obs_date, value FROM fact_heat_daily h
               WHERE entity_id=? AND source='em_rank' AND is_latest=1 AND quality_flag='ok'
                 AND obs_date=(SELECT MAX(obs_date) FROM fact_heat_daily WHERE entity_id=h.entity_id
                               AND source='em_rank' AND metric='rank' AND is_latest=1 AND quality_flag='ok')""",
            (ent["entity_id"],))}
        em_ok = "rank" in rank and "pool_size" in rank and rank["rank"][0] == rank["pool_size"][0]
        bvps = f.get("bvps_cny") if hk else f["bvps_local"]
        close = float(last["close"]) if last else None
        ts_code = hog_flows._to_ts_code(ent["symbol"]) if ent.get("symbol") else None
        t_info = turnover_latest.get(ts_code) if ts_code else None
        mcap_cny = (close * fx * f["total_shares_yi"]) if close else None
        net_debt = _to_float(f.get("net_debt_yi"))
        ev_cny = (mcap_cny + net_debt) if (mcap_cny is not None and net_debt is not None) else None
        heads = _to_float(f.get("run_rate_heads_wan"))
        ev_per_head = (ev_cny * 1e4 / heads) if (ev_cny is not None and heads and heads > 0) else None
        mcap_per_head = (mcap_cny * 1e4 / heads) if (mcap_cny is not None and heads and heads > 0) else None
        c_stale = cost_is_stale(f, market_date)
        safety = compute_safety_metrics(f, spot_latest_price, c_stale)
        rows.append({
            "entity_id": ent["entity_id"],
            "name": ent["name"],
            "pool": ent.get("pool", "core"),
            "valuation_ext_compare": bool(ent.get("valuation_ext_compare")),
            "exchange": ent["exchange"],
            "currency": ent["currency"],
            "ths_885573": bool(ent.get("ths_885573")),
            "in_hog_basket": ent["entity_id"] in basket_cfg["members"],
            "price_date": last["trade_date"] if last else None,
            "price_stale": bool(last) and last["trade_date"] < (market_date if not hk else last["trade_date"]),
            "close": _r(close, 3),
            "pct_1d": _r(_to_float(last["pct_chg"]), 2) if last else None,
            "ret_20d": _r(ret_20d, 6),
            "ret_start": start,
            "rs_20d_basket": _r(rs_basket, 6),
            "pb": _r(close * fx / bvps, 3) if close else None,
            "mcap_yi_cny": _r(mcap_cny, 2) if mcap_cny is not None else None,
            "ev_yi_cny": _r(ev_cny, 2) if ev_cny is not None else None,
            "mcap_per_head_yuan": _r(mcap_per_head, 0) if mcap_per_head is not None else None,
            "ev_per_head_yuan": _r(ev_per_head, 0) if ev_per_head is not None else None,
            "run_rate_heads_wan": _r(heads, 2) if heads is not None else None,
            "run_rate_basis": f.get("run_rate_basis"),
            "cost_latest_kg": f.get("cost_latest_kg"),
            "cost_month": f.get("cost_month"),
            "cost_stale": c_stale,
            "cost_basis": f.get("cost_basis"),
            "amount_cny_yi": _r(_to_float(t_info.get("amount_cny_yi")), 3) if t_info else None,
            "turnover_pct": _r(_to_float(t_info.get("turnover_pct")), 2) if t_info else None,
            "turnover_date": t_info.get("date") if t_info else None,
            "em_rank": int(rank["rank"][1]) if em_ok else None,
            "em_pool_size": int(rank["pool_size"][1]) if em_ok else None,
            "em_pct": _r(rank["rank"][1] / rank["pool_size"][1], 4) if em_ok else None,
            "em_date": rank["rank"][0] if em_ok else None,
            "em_pool_type": ent.get("em_pool_type"),
            "report_period": f["report_period"],
            "report_date": f.get("report_date"),
            "notice_date": f["notice_date"],
            "audit_status": f.get("audit_status"),
            "source_title": f.get("source_title"),
            "verify_source": f.get("verify_source"),
            "parent_equity_yi": f.get("parent_equity_yi"),
            "other_equity_tools_yi": f.get("other_equity_tools_yi"),
            "bvps": _r(bvps, 4),
            "debt_ratio": f["debt_ratio"],
            "net_debt_yi": f.get("net_debt_yi"),
            **safety,
            "hog_rev_share": rev.get("share"),
            "hog_rev_period": rev.get("period"),
            "hog_rev_label": rev.get("label"),
            "hog_rev_source": rev.get("source"),
            "hog_rev_reason": rev.get("reason"),
            "hog_rev_reference_label": rev.get("reference_label"),
            "hog_rev_reference_share": rev.get("reference_share"),
            "hog_rev_basis": rev.get("basis"),
        })
    return rows


def cost_age_days(cost_month: str | None, as_of: str) -> int | None:
    """Days from the end of the cost month to the market date."""
    if not cost_month:
        return None
    y, m = map(int, cost_month.split("-"))
    month_end = dt.date(y + m // 12, m % 12 + 1, 1) - dt.timedelta(days=1)
    return (dt.date.fromisoformat(as_of) - month_end).days


def cost_is_stale(fund: dict[str, Any], as_of: str) -> bool:
    if fund.get("cost_latest_kg") is None:
        return False
    age = cost_age_days(fund.get("cost_month"), as_of)
    return age is None or age > COST_STALE_DAYS

def _trailing_pct(closes: list[float | None], lookback: int) -> float | None:
    valid = [c for c in closes if c is not None and c > 0]
    if len(valid) <= lookback:
        return None
    return (valid[-1] / valid[-1 - lookback] - 1.0) * 100.0


def _relative_strength(stock_s: pd.Series, bench_s: pd.Series, lookback: int = 20) -> float | None:
    both = pd.DataFrame({"s": stock_s, "b": bench_s}).dropna()
    if len(both) <= lookback:
        return None
    s0, s1 = float(both["s"].iloc[-1 - lookback]), float(both["s"].iloc[-1])
    b0, b1 = float(both["b"].iloc[-1 - lookback]), float(both["b"].iloc[-1])
    if s0 <= 0 or b0 <= 0:
        return None
    return (s1 / s0) / (b1 / b0) - 1.0


def _period_return(adj: dict[str, float], days: list[str], start: int, end: int) -> float | None:
    """Close of days[start-1] to close of days[end]; None if any endpoint is missing."""
    if start < 1 or end >= len(days):
        return None
    p0, p1 = adj.get(days[start - 1]), adj.get(days[end])
    return (p1 / p0 - 1.0) if (p0 and p1) else None


def _detect_peaks(
    dates: list[str],
    h_vals: list[float | None],
    score_vals: list[float | None],
    notes: list[str | None],
    masks: list[int | None],
    first_avail: list[str | None],
    sessions: list[str],
    own_adj: dict[str, float],
    benchmarks: dict[str, dict[str, float]],
    full_mask: int,
    max_peaks: int = 3,
    min_h: float = 1.6,
    min_gap: int = 5,
) -> list[dict[str, Any]]:
    """Heat peaks with explicit timing: observation day, first availability, next tradable session.

    Only days with the entity's full source mask compete, so 2-source and 3-source absolute
    scores are never ranked against each other. A peak on a closed day has no same-day return.
    Post-peak returns start from the last close before the next tradable session.
    """
    n = len(dates)

    def eligible(i: int) -> bool:
        return 0 <= i < n and h_vals[i] is not None and masks[i] == full_mask

    cands = []
    for i in range(n):
        if not eligible(i) or h_vals[i] < min_h:
            continue
        left = h_vals[i - 1] if eligible(i - 1) else -99.0
        right = h_vals[i + 1] if eligible(i + 1) else -99.0
        if h_vals[i] >= left and h_vals[i] >= right:
            cands.append((h_vals[i], i))
    cands.sort(reverse=True)
    chosen: list[int] = []
    for _, i in cands:
        if all(abs(i - j) >= min_gap for j in chosen):
            chosen.append(i)
        if len(chosen) >= max_peaks:
            break
    chosen.sort()

    session_set = set(sessions)
    peaks = []
    for i in chosen:
        d = dates[i]
        nxt = next((k for k, s in enumerate(sessions) if s > d), None)
        same = sessions.index(d) if d in session_set else None

        def leg(start: int | None, end: int | None) -> dict[str, Any] | None:
            if start is None or end is None or end >= len(sessions):
                return None
            own = _period_return(own_adj, sessions, start, end)
            if own is None:
                return None
            excess = {}
            for key, b in benchmarks.items():
                br = _period_return(b, sessions, start, end)
                excess[key] = _r((1 + own) / (1 + br) - 1.0, 4) if (own is not None and br is not None) else None
            return {"own": _r(own, 4), "excess": excess}

        avail = first_avail[i]
        peaks.append({
            "obs_date": d,
            "h_sigma": _r(h_vals[i], 2),
            "score": _r(score_vals[i], 1),
            "mask": masks[i],
            "note": notes[i],
            "first_available_at": avail,
            "is_session": same is not None,
            "next_session": sessions[nxt] if nxt is not None else None,
            "same_day": leg(same, same),
            "next_day": leg(nxt, nxt),
            "post_5d": leg(nxt, nxt + 4 if nxt is not None else None),
        })
    return peaks


def _missing_sources_for_mask(full_mask: int, actual_mask: int | None) -> list[str]:
    if actual_mask is None:
        return []
    miss = []
    for bit, lbl in ((1, "小红书"), (2, "抖音"), (4, "东财")):
        if (full_mask & bit) and not (actual_mask & bit):
            miss.append(lbl)
    return miss


def _detect_partial_peaks(
    dates: list[str],
    h_vals: list[float | None],
    score_vals: list[float | None],
    notes: list[str | None],
    masks: list[int | None],
    first_avail: list[str | None],
    sessions: list[str],
    own_adj: dict[str, float],
    benchmarks: dict[str, dict[str, float]],
    full_mask: int,
    max_peaks: int = 3,
    min_h: float = 1.6,
    min_gap: int = 5,
) -> list[dict[str, Any]]:
    """Detect strong composite surges (>= min_h, >= 2 sources) on partial-coverage first-release days.

    Kept strictly separate from full-mask `peaks` so apples-to-apples primary peak validation
    stays pure, while ensuring sudden surges on late-source days (e.g. Douyin lag) are never
    silently swallowed.
    """
    n = len(dates)

    def is_partial_multi(i: int) -> bool:
        if not (0 <= i < n):
            return False
        m = masks[i]
        return h_vals[i] is not None and m is not None and m != full_mask and bin(m).count("1") >= 2

    cands = []
    for i in range(n):
        if not is_partial_multi(i) or h_vals[i] < min_h:
            continue
        left = h_vals[i - 1] if (i - 1 >= 0 and h_vals[i - 1] is not None) else -99.0
        right = h_vals[i + 1] if (i + 1 < n and h_vals[i + 1] is not None) else -99.0
        if h_vals[i] >= left and h_vals[i] >= right:
            cands.append((h_vals[i], i))
    cands.sort(reverse=True)
    chosen: list[int] = []
    for _, i in cands:
        if all(abs(i - j) >= min_gap for j in chosen):
            chosen.append(i)
        if len(chosen) >= max_peaks:
            break
    chosen.sort()

    session_set = set(sessions)
    out = []
    for i in chosen:
        d = dates[i]
        nxt = next((k for k, s in enumerate(sessions) if s > d), None)
        same = sessions.index(d) if d in session_set else None

        def leg(start: int | None, end: int | None) -> dict[str, Any] | None:
            if start is None or end is None or end >= len(sessions):
                return None
            own = _period_return(own_adj, sessions, start, end)
            if own is None:
                return None
            excess = {}
            for key, b in benchmarks.items():
                br = _period_return(b, sessions, start, end)
                excess[key] = _r((1 + own) / (1 + br) - 1.0, 4) if (own is not None and br is not None) else None
            return {"own": _r(own, 4), "excess": excess}

        out.append({
            "obs_date": d,
            "h_sigma": _r(h_vals[i], 2),
            "score": _r(score_vals[i], 1),
            "mask": masks[i],
            "missing_sources": _missing_sources_for_mask(full_mask, masks[i]),
            "note": notes[i],
            "first_available_at": first_avail[i],
            "is_session": same is not None,
            "next_session": sessions[nxt] if nxt is not None else None,
            "same_day": leg(same, same),
            "next_day": leg(nxt, nxt),
            "post_5d": leg(nxt, nxt + 4 if nxt is not None else None),
        })
    return out


def build_hog_basket(
    members: list[str], sessions: list[str], adj: dict[str, dict[str, float]], min_members: int,
    exclude: str | None = None,
) -> tuple[dict[str, float], dict[str, int]]:
    """Equal-weight, daily rebalanced basket level on mainland sessions.

    A suspended member drops out for the day and its gap return is taken on resumption.
    If fewer than `min_members` contribute, the chain stops instead of inventing a value.
    """
    names = [m for m in members if m != exclude]
    need = min(min_members, len(names))
    level, last = 100.0, {}
    out: dict[str, float] = {}
    counts: dict[str, int] = {}
    started = False
    for d in sessions:
        rets = []
        for m in names:
            p = adj.get(m, {}).get(d)
            if p:
                if m in last:
                    rets.append(p / last[m] - 1.0)
                last[m] = p
        if not started:
            if sum(1 for m in names if m in last) >= need:
                started = True
                out[d], counts[d] = level, len(rets) or need
            continue
        if len(rets) < need:
            break
        level *= 1.0 + sum(rets) / len(rets)
        out[d], counts[d] = level, len(rets)
    return out, counts


def export_volumes(entity_type, dates, volumes):
    if entity_type != "stock":
        return {}
    return {"volume_shares": [volume_shares(volumes.get(d)) for d in dates]}


def default_macro_builder(conn: sqlite3.Connection, cfg: dict[str, Any]) -> dict[str, Any]:
    import hog_macro

    data_dir = Path(conn.execute("PRAGMA database_list").fetchone()[2]).parent.parent
    return hog_macro.build_macro(cache_dir=data_dir / "macro_cache", now=now_cst())


def default_flows_builder(
    conn: sqlite3.Connection, cfg: dict[str, Any], hkd_cny: float, asof: str | None = None
) -> dict[str, Any]:
    import hog_flows

    data_dir = Path(conn.execute("PRAGMA database_list").fetchone()[2]).parent.parent
    core_stocks = [
        {
            "entity_id": e["entity_id"],
            "ts_code": hog_flows._to_ts_code(e["symbol"]),
            "name": e["name"],
        }
        for e in sorted(cfg["entities"], key=lambda x: x["display_order"])
        if e["entity_type"] == "stock" and quality.is_core(e) and e.get("symbol")
    ]
    ent_by_id = {e["entity_id"]: e for e in cfg["entities"]}
    basket_codes = [
        hog_flows._to_ts_code(ent_by_id[m]["symbol"])
        for m in cfg["hog_basket"]["members"]
        if m in ent_by_id and ent_by_id[m].get("symbol")
    ]
    universe_a_codes = [
        hog_flows._to_ts_code(e["symbol"])
        for e in sorted(cfg["entities"], key=lambda x: x["display_order"])
        if e["entity_type"] == "stock" and e.get("currency") != "HKD" and e.get("symbol")
    ]
    return hog_flows.build_flows(
        core_stocks=core_stocks,
        basket_codes=basket_codes,
        universe_a_codes=universe_a_codes,
        asof=asof,
        hkd_cny=hkd_cny,
        cache_dir=data_dir / "flows_cache",
    )


def default_announcements_builder(
    conn: sqlite3.Connection, cfg: dict[str, Any], asof: str | None = None
) -> dict[str, Any]:
    import hog_announcements

    data_dir = Path(conn.execute("PRAGMA database_list").fetchone()[2]).parent.parent
    core_stocks = [
        e for e in sorted(cfg["entities"], key=lambda x: x["display_order"])
        if e["entity_type"] == "stock" and quality.is_core(e)
    ]
    asof_d = dt.date.fromisoformat(asof) if asof else now_cst().date()
    return hog_announcements.build_announcements(
        core_stocks,
        asof_d,
        cache_dir=data_dir / "announcements_cache",
    )


def build_auto_research_note(
    cfg: dict[str, Any],
    market_date: str,
    macro: dict[str, Any] | None,
    flows: dict[str, Any] | None,
    entities_out: list[dict[str, Any]],
    announcements: dict[str, Any] | None,
) -> dict[str, Any]:
    """Build an objective, data-driven summary from the current export (replaces stale manual note)."""
    tpl = cfg.get("research_note") or {}
    points: list[str] = []
    sources: list[dict[str, str]] = []

    if macro:
        sow_hist = macro.get("sow_history") or []
        sow_pts = sow_hist if sow_hist else (
            macro["sow"]["points"] if isinstance(macro.get("sow"), dict) else (macro.get("sow") or [])
        )
        off_pts = [p for p in sow_pts if p.get("kind") == "official"]
        est_pts = [p for p in sow_pts if p.get("kind") == "estimate"]
        if off_pts:
            lo = off_pts[-1]
            yoy_txt = f"、同比 {lo['yoy_pct']:+.1f}%" if lo.get("yoy_pct") is not None else ""
            est_txt = ""
            if est_pts:
                le = est_pts[-1]
                est_txt = f"；上海钢联样本 {le['month']} 环比锚定推算 {le['value_wan']:.1f} 万头（样本环比推算，非全国实数）"
            points.append(
                f"产能锚（农业农村部）：{lo['month']} 全国能繁母猪 {lo['value_wan']:.0f} 万头{yoy_txt}（正常保有量 3,900 万头基准）{est_txt}"
            )
            sources.append({
                "label": f"农业农村部 {lo['month']} 能繁母猪",
                "url": lo.get("source_url") or "https://www.moa.gov.cn/ztzl/szcpxx/jdsj/",
            })

        spot = macro.get("spot") or []
        fut = macro.get("futures") or {}
        anchor = fut.get("anchor_2027")
        basis_lat = fut.get("basis_latest")
        if spot:
            sp = spot[-1]
            fut_txt = ""
            if anchor:
                fut_txt = f"；大商所 2027 合约持仓加权均价 {anchor['price_kg']:.2f} 元/kg（{len(anchor.get('contracts') or [])} 个远月合约）"
            if basis_lat:
                fut_txt += f"，现货−主力基差 {basis_lat['basis_kg']:+.2f} 元/kg"
            points.append(f"期现价格（{sp['date']}）：全国外三元出栏现货 {sp['price']:.2f} 元/kg{fut_txt}")
            sources.append({
                "label": "农信网全国生猪现货",
                "url": (macro.get("meta") or {}).get("spot", {}).get("primary_url") or "https://hqb.nxin.com/",
            })
            sources.append({
                "label": "新浪期货大商所生猪 LH",
                "url": "https://finance.sina.com.cn/futures/quotes/LH0.shtml",
            })

        hg = macro.get("hog_grain") or {}
        feed = macro.get("feed") or {}
        feed_parts: list[str] = []
        if hg.get("status") in ("ok", "degraded_cache", "stale") and hg.get("latest_ratio") is not None:
            zone_txt = "低于 5:1 一级预警线" if hg["latest_ratio"] < 5.0 else (
                "低于 6:1 盈亏平衡线" if hg["latest_ratio"] < 6.0 else "高于 6:1 盈亏平衡线"
            )
            feed_parts.append(
                f"发改委 {hg['latest_date']} 周报猪粮比价 {hg['latest_ratio']:.2f}:1（{zone_txt}，出场猪价 {hg['latest_hog_price_kg']:.2f} / 玉米 {hg['latest_corn_price_kg']:.2f} 元/kg）"
            )
            sources.append({
                "label": "发改委价格监测中心猪粮比价",
                "url": hg.get("latest_url") or hg.get("source_url") or "https://www.jgjcndrc.org.cn/",
            })
        corn = feed.get("corn") or {}
        meal = feed.get("meal") or {}
        if corn.get("latest_close") and meal.get("latest_close"):
            feed_parts.append(
                f"饲料主连代理（{corn['latest_date']}）：玉米 C0 {corn['latest_close']:.0f}、豆粕 M0 {meal['latest_close']:.0f} 元/吨"
            )
        if feed_parts:
            points.append("成本与预警：" + "；".join(feed_parts))

    # Sector crowding + balance-sheet safety summary
    cr = ((flows or {}).get("crowding") or {}).get("latest") if flows else None
    core_vals = [e["valuation"] for e in entities_out if e.get("entity_type") == "stock" and e.get("valuation")]
    ratios = [v["cash_short_debt_ratio"] for v in core_vals if v.get("cash_short_debt_ratio") is not None]
    stat_parts: list[str] = []
    if cr and cr.get("sector_pct") is not None:
        pct_rank = f"（近1年 {cr['sector_pct_rank_1y']:.0f}% 分位）" if cr.get("sector_pct_rank_1y") is not None else ""
        stat_parts.append(f"板块拥挤度（{cr['date']}）：生猪板块占全 A 成交 {cr['sector_pct']:.2f}%{pct_rank}")
    if ratios:
        low_cnt = sum(r < 0.5 for r in ratios)
        stat_parts.append(
            f"核心 8 股安全边际（2026Q3 / 德康 2026H1）：现金短债比中位 {sorted(ratios)[len(ratios)//2]:.2f}x，低于 0.5x 共 {low_cnt} 家"
        )
    if announcements and announcements.get("total_events"):
        stat_parts.append(
            f"近 6 个月核心 7 家 A 股巨潮白名单公告自动收录 {announcements['total_events']} 条（最新 {announcements['latest_date']}）"
        )
        sources.append({"label": "巨潮资讯网官方公告", "url": "http://www.cninfo.com.cn/"})
    if stat_parts:
        points.append("资金与财务：" + "；".join(stat_parts))

    if not points:
        points = list(tpl.get("points") or ["客观数据摘要待免费源加载后更新。"])
    if not sources:
        sources = list(tpl.get("sources") or [{"label": "农业农村部能繁母猪", "url": "https://www.moa.gov.cn/"}])

    title = "周期底部实时数据摘要"
    if macro and macro.get("spot"):
        sp_px = macro["spot"][-1]["price"]
        hg_r = (macro.get("hog_grain") or {}).get("latest_ratio")
        if hg_r is not None and hg_r < 5.0:
            title = f"猪粮比 {hg_r:.2f}:1 处一级预警区间 · 现货 {sp_px:.2f} 元/kg 仍在成本线下"
        else:
            title = f"现货 {sp_px:.2f} 元/kg · 产能去化与财务安全边际实时追踪"

    return {
        "as_of": market_date,
        "title": title,
        "is_auto_summary": True,
        "points": points,
        "sources": sources,
        "invalidation": tpl.get("invalidation")
        or "若官方/机构能繁环比连续两月转正或远月期货持续跌破主流成本，则去化逻辑需重估。",
        "disclaimer": tpl.get("disclaimer")
        or "系统基于免费权威公开数据自动生成的客观摘要，不构成投资建议。",
    }


def build_auto_events(
    macro: dict[str, Any] | None,
    announcements: dict[str, Any] | None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Build live timeline events from CNINFO whitelist announcements + official macro releases."""
    events: list[dict[str, Any]] = []
    source_tag = "macro_auto"
    if announcements and announcements.get("all_events"):
        source_tag = "cninfo_auto"
        for ev in announcements["all_events"]:
            events.append({
                "date": ev["date"],
                "type": ev["category"],
                "category_label": ev["category_label"],
                "entity_id": ev["entity_id"],
                "entity_name": ev["entity_name"],
                "title": f"{ev['entity_name']} · {ev['title']}",
                "short_title": ev["title"],
                "summary": f"{ev['category_label']}（巨潮资讯网）",
                "url": ev["url"],
            })

    # Always append official MOA quarter-end sow publication milestones when available
    if macro:
        sow_meta = (macro.get("meta") or {}).get("sow") or {}
        pub = sow_meta.get("latest_official_published_at")
        mon = sow_meta.get("latest_official_month")
        if pub and mon:
            events.append({
                "date": pub,
                "type": "macro",
                "category_label": "官方产能",
                "entity_id": None,
                "entity_name": "行业宏观",
                "title": f"农业农村部公布 {mon} 全国能繁母猪数据",
                "short_title": f"{mon} 官方能繁公布",
                "summary": f"官方季末产能锚点发布（{sow_meta.get('scope_official') or '农业农村部'}）",
                "url": (sow_meta.get("sources") or {}).get("official") or "https://www.moa.gov.cn/",
            })

    events.sort(key=lambda e: (e["date"], e.get("entity_id") or ""), reverse=True)
    latest_date = events[0]["date"] if events else None
    return events, {"source": source_tag, "count": len(events), "latest_date": latest_date}


def load_company_sales(cfg: dict[str, Any]) -> dict[str, list[dict[str, Any]]]:
    path = REPORT_DIR / "config" / "company_sales_monthly.json"
    if not path.is_file():
        return {}
    data = json.loads(path.read_text(encoding="utf-8"))
    return data.get("companies", {})


def _prev_ym(ym: str) -> str:
    y, m = int(ym[:4]), int(ym[5:7])
    return f"{y - 1}-12" if m == 1 else f"{y}-{m - 1:02d}"


def _yoy_ym(ym: str) -> str:
    return f"{int(ym[:4]) - 1}-{ym[5:7]}"


def _ym_mid_date(ym: str) -> dt.date:
    return dt.date(int(ym[:4]), int(ym[5:7]), 15)


def enrich_monthly_sales(
    rows: list[dict[str, Any]],
    fund: dict[str, Any] | None,
    val_block: dict[str, Any] | None,
    spot_rows: list[dict[str, Any]] | None,
) -> list[dict[str, Any]]:
    """Enrich monthly sales rows with strictly-verified derived metrics.

    - Implied average weight = revenue_yi * 1e8 / (price_kg * heads_wan * 1e4),
      bounded to [50, 220] kg with scope caveat for non-commercial-hog scopes.
    - MoM & YoY heads growth, MoM price change (only vs exact calendar prev/yoy month).
    - Spread vs national spot monthly average (only when >= 15 daily spot obs exist in that month).
    - Estimated head profit ONLY when the company has a fresh verified `cost_latest_kg`
      (`not cost_stale`) AND the sales month is within 95 days of `cost_month`.
      Never uses stale costs or target costs.
    """
    if not rows:
        return []
    spot_by_ym: dict[str, list[float]] = {}
    for s in spot_rows or []:
        d, p = s.get("date"), _to_float(s.get("price"))
        if d and len(d) >= 7 and p is not None:
            spot_by_ym.setdefault(d[:7], []).append(p)
    spot_avg = {
        ym: round(sum(vals) / len(vals), 2)
        for ym, vals in spot_by_ym.items()
        if len(vals) >= 15
    }

    sorted_rows = sorted(rows, key=lambda r: r.get("month", ""))
    by_ym = {r["month"]: r for r in sorted_rows if r.get("month")}

    cost_kg = None
    cost_month = None
    if val_block and val_block.get("cost_latest_kg") is not None and not val_block.get("cost_stale"):
        cost_kg = _to_float(val_block.get("cost_latest_kg"))
        cost_month = val_block.get("cost_month")
    default_wt = _to_float((fund or {}).get("weight_kg")) or 120.0

    out = []
    for r in sorted_rows:
        ym = r["month"]
        heads = _to_float(r.get("heads_wan"))
        rev = _to_float(r.get("revenue_yi"))
        px = _to_float(r.get("price_kg"))
        scope = str(r.get("scope") or "")

        imp_w = None
        imp_w_caveat = None
        if heads and heads > 0 and rev and rev > 0 and px and px > 0:
            w = (rev * 1e8) / (px * heads * 1e4)
            if 50.0 <= w <= 220.0:
                imp_w = round(w, 1)
                if scope != "商品猪":
                    imp_w_caveat = f"口径为「{scope or '未注明'}」，含仔猪/鲜品等，仅作环比趋势参考"

        prev_r = by_ym.get(_prev_ym(ym))
        yoy_r = by_ym.get(_yoy_ym(ym))
        heads_mom = None
        if heads is not None and prev_r and _to_float(prev_r.get("heads_wan")):
            ph = float(prev_r["heads_wan"])
            if ph > 0:
                heads_mom = round((heads / ph - 1.0) * 100.0, 1)
        heads_yoy = None
        if heads is not None and yoy_r and _to_float(yoy_r.get("heads_wan")):
            yh = float(yoy_r["heads_wan"])
            if yh > 0:
                heads_yoy = round((heads / yh - 1.0) * 100.0, 1)
        price_mom = None
        if px is not None and prev_r and _to_float(prev_r.get("price_kg")):
            pp = float(prev_r["price_kg"])
            if pp > 0:
                price_mom = round((px / pp - 1.0) * 100.0, 1)

        sp_m = spot_avg.get(ym)
        spread_spot = round(px - sp_m, 2) if (px is not None and sp_m is not None) else None

        est_profit = None
        profit_note = None
        if px is None:
            profit_note = "缺少当月销售均价，不估算"
        elif cost_kg is None or not cost_month:
            profit_note = "缺近期有效完全成本，不估算"
        else:
            gap_days = abs((_ym_mid_date(ym) - _ym_mid_date(cost_month)).days)
            if gap_days <= 95:
                wt_used = (
                    imp_w if (scope == "商品猪" and imp_w is not None and 90.0 <= imp_w <= 155.0)
                    else default_wt
                )
                est_profit = round((px - cost_kg) * wt_used, 0)
                wt_src = f"隐含均重{wt_used}kg" if wt_used == imp_w else f"标准均重{wt_used:.0f}kg"
                profit_note = f"({px:.2f}−{cost_kg:.2f})×{wt_src}（锚定{cost_month}完全成本）"
            else:
                profit_note = f"距最新成本披露月({cost_month})超95天，历史月不反推"

        out.append({
            **r,
            "implied_weight_kg": imp_w,
            "implied_weight_caveat": imp_w_caveat,
            "heads_mom_pct": heads_mom,
            "heads_yoy_pct": heads_yoy,
            "price_mom_pct": price_mom,
            "spot_month_avg_kg": sp_m,
            "spread_vs_spot_kg": spread_spot,
            "est_head_profit_yuan": est_profit,
            "est_head_profit_note": profit_note,
        })
    return out


def export_static_v2(conn: sqlite3.Connection, cfg: dict[str, Any], export_dir: Path,
                     macro_builder=default_macro_builder,
                     flows_builder=default_flows_builder,
                     announcements_builder=default_announcements_builder) -> dict[str, Any]:
    algo_ver = cfg["algo_version"]
    # Build unified 370-day calendar ending at latest available heat or market date
    max_h = conn.execute("SELECT MAX(obs_date) FROM fact_heat_composite WHERE algo_version=?", (algo_ver,)).fetchone()[0]
    max_m = conn.execute("SELECT MAX(trade_date) FROM fact_market_daily").fetchone()[0]
    end_d = max(d for d in (max_h, max_m) if d)
    start_d = (dt.date.fromisoformat(end_d) - dt.timedelta(days=365)).isoformat()
    cal = pd.date_range(start_d, end_d, freq="D").strftime("%Y-%m-%d").tolist()

    def _load_mkt(sym: str) -> pd.DataFrame:
        rows = conn.execute(
            "SELECT trade_date, open, high, low, close, adj_close, pct_chg, volume_shares, data_source, updated_at FROM fact_market_daily WHERE symbol=? AND trade_date>=? ORDER BY trade_date",
            (sym, start_d),
        ).fetchall()
        records = [dict(r) for r in rows]
        quality.validate_bars(sym.replace(".", ""), records, now_cst())
        quality.check(all(r["data_source"] in {"sina_index", "sina_raw+sina_qfq", "tencent_raw+sina_qfq"}
                          for r in records), f"{sym}: unverified legacy rows; run rebuild-market")
        return pd.DataFrame(records)

    # Benchmarks
    hs300_df = _load_mkt("sh.000300")
    trading_set = set(hs300_df["trade_date"]) if not hs300_df.empty else set()
    hk_set = {r[0] for r in conn.execute(
        "SELECT trade_date FROM fact_market_daily WHERE symbol LIKE 'hk.%' AND trade_date>=?", (start_d,))}
    bench_out: dict[str, Any] = {
        "dates": cal,
        "is_trading_day": [d in trading_set for d in cal],
        "is_trading_day_hk": [d in hk_set for d in cal],
    }
    sessions_cn = [d for d in cal if d in trading_set]
    sessions_hk = [d for d in cal if d in hk_set]
    bench_adj_series: dict[str, pd.Series] = {}
    for b in cfg["benchmarks"]:
        bdf = _load_mkt(b["symbol"])
        cmap = dict(zip(bdf["trade_date"], bdf["close"])) if not bdf.empty else {}
        amap = dict(zip(bdf["trade_date"], bdf["adj_close"])) if not bdf.empty else {}
        closes = [_r(cmap.get(d), 3) for d in cal]
        adjs = [_r(amap.get(d), 3) for d in cal]
        bench_adj_series[b["key"]] = pd.Series([amap.get(d) for d in cal], index=cal, dtype=float)
        latest_row = bdf.iloc[-1] if not bdf.empty else None
        bench_out[b["key"]] = {
            "name": b["name"],
            "symbol": b["symbol"],
            "tx_code": b["tx_code"],
            "basis_note": b["basis_note"],
            "latest_date": str(latest_row["trade_date"]) if latest_row is not None else None,
            "latest_close": _r(_to_float(latest_row["close"]), 3) if latest_row is not None else None,
            "pct_1d": _r(_to_float(latest_row["pct_chg"]), 2) if latest_row is not None else None,
            "pct_5d": _r(_trailing_pct(adjs, 5), 2),
            "pct_20d": _r(_trailing_pct(adjs, 20), 2),
            "close": closes,
            "adj_close": adjs,
        }

    fx_row = conn.execute("""
        SELECT fx_rate_cny,trade_date FROM fact_market_intraday WHERE symbol='hk.02419'
        ORDER BY trade_date DESC, slot_time DESC LIMIT 1
    """).fetchone()
    quality.check(fx_row and quality.valid_fx(fx_row["fx_rate_cny"]) and
                  0 <= (now_cst().date()-dt.date.fromisoformat(fx_row["trade_date"])).days <= 12, "missing/stale HKD/CNY")
    hkd_cny = float(fx_row["fx_rate_cny"])

    # Source watermarks
    def _wm(src: str) -> str | None:
        metric = {"xhs_pgy": "search_score", "douyin_idx": "hot_index", "em_rank": "rank"}[src]
        r = conn.execute("""
            SELECT MAX(obs_date) FROM fact_heat_daily
            WHERE source=? AND metric=? AND is_latest=1 AND quality_flag='ok' AND obs_date < ?
        """, (src, metric, now_cst().date().isoformat())).fetchone()
        return r[0] if r else None

    wm_xhs, wm_dy, wm_em = _wm("xhs_pgy"), _wm("douyin_idx"), _wm("em_rank")
    wm_intra_row = conn.execute("SELECT trade_date, slot_time FROM fact_market_intraday ORDER BY trade_date DESC, slot_time DESC LIMIT 1").fetchone()
    wm_intra = f"{wm_intra_row['trade_date']} {wm_intra_row['slot_time']} CST" if wm_intra_row else None

    # Pure hog-farming basket (equal weight, ex-self for constituents)
    basket_cfg = cfg["hog_basket"]
    ent_by_id = {e["entity_id"]: e for e in cfg["entities"]}
    member_adj: dict[str, dict[str, float]] = {}
    for m in basket_cfg["members"]:
        rows = conn.execute(
            "SELECT trade_date, adj_close FROM fact_market_daily WHERE symbol=? AND trade_date>=?",
            (ent_by_id[m]["symbol"], start_d),
        ).fetchall()
        member_adj[m] = {r["trade_date"]: float(r["adj_close"]) for r in rows}
    basket_full, basket_n = build_hog_basket(basket_cfg["members"], sessions_cn, member_adj, basket_cfg["min_members"])
    quality.check(basket_full and max(basket_full) == sessions_cn[-1], "hog basket: incomplete chain")
    basket_levels = [_r(basket_full.get(d), 4) for d in cal]
    basket_days = [i for i, v in enumerate(basket_levels) if v is not None]
    bench_out["hog_basket"] = {
        "name": basket_cfg["name"],
        "method": basket_cfg["method"],
        "members": basket_cfg["members"],
        "excluded": basket_cfg["excluded"],
        "rule": basket_cfg["rule"],
        "latest_date": cal[basket_days[-1]],
        "level": basket_levels,
        "n_members": [basket_n.get(d) for d in cal],
        "pct_1d": _r(_trailing_pct(basket_levels, 1), 2),
        "pct_5d": _r(_trailing_pct(basket_levels, 5), 2),
        "pct_20d": _r(_trailing_pct(basket_levels, 20), 2),
    }
    bench_adj_series["hog_basket"] = pd.Series([basket_full.get(d) for d in cal], index=cal, dtype=float)
    company_sales = load_company_sales(cfg)

    # Build macro & free capital-flows BEFORE entities so monthly_sales and entity snapshots can use them.
    # Both degrade independently to None + error string without ever blocking core heat/market publication.
    try:
        macro = macro_builder(conn, cfg) if macro_builder else None
        macro_error = None
    except Exception as exc:
        macro, macro_error = None, f"{type(exc).__name__}: {exc}"[:300]
    if macro is not None:
        macro_check = quality.validate_macro(macro, now_cst())
        if macro_check:
            macro, macro_error = None, "; ".join(macro_check)[:300]

    try:
        flows = flows_builder(conn, cfg, hkd_cny, end_d) if flows_builder else None
        flows_error = None
    except Exception as exc:
        flows, flows_error = None, f"{type(exc).__name__}: {exc}"[:300]
    if flows is not None:
        flows_check = quality.validate_flows(flows, cfg)
        if flows_check:
            flows, flows_error = None, "; ".join(flows_check)[:300]

    try:
        announcements = announcements_builder(conn, cfg, end_d) if announcements_builder else None
        announcements_error = None
    except Exception as exc:
        announcements, announcements_error = None, f"{type(exc).__name__}: {exc}"[:300]

    import hog_flows as _hog_flows

    spot_rows_for_sales = (macro or {}).get("spot") or []
    spot_latest_price = (
        _to_float(spot_rows_for_sales[-1].get("price")) if spot_rows_for_sales else None
    )
    flows_core_turn = (flows or {}).get("core_turnover") or {}
    flows_margin_map = ((flows or {}).get("margin") or {}).get("by_stock") or {}
    flows_southbound = (flows or {}).get("southbound") or {}
    ann_by_entity = (announcements or {}).get("by_entity") or {}

    # Entities payload
    entities_out = []
    sector_adj_map = {d: float(v) for d, v in bench_adj_series["hog_sector"].dropna().items()}
    hs300_adj_map = {d: float(v) for d, v in bench_adj_series["hs300"].dropna().items()}
    for ent in sorted(cfg["entities"], key=lambda x: x["display_order"]):
        if not quality.is_core(ent):
            continue
        ent_id = ent["entity_id"]
        c_rows = conn.execute(
            """
            SELECT * FROM fact_heat_composite
            WHERE entity_id=? AND algo_version=? AND obs_date>=?
            ORDER BY obs_date
            """,
            (ent_id, algo_ver, start_d),
        ).fetchall()
        cmap = {r["obs_date"]: dict(r) for r in c_rows}

        # Raw per-source native metrics for single-source views (XHS / Douyin / EM)
        raw_metric_rows = conn.execute(
            """
            SELECT source, metric, obs_date, value FROM fact_heat_daily
            WHERE entity_id=? AND is_latest=1 AND quality_flag='ok' AND obs_date>=?
              AND (
                (source='xhs_pgy' AND metric IN ('search_score', 'user_num', 'engage_num'))
                OR (source='douyin_idx' AND metric='search_index')
              )
            """,
            (ent_id, start_d),
        ).fetchall()
        xhs_raw_map: dict[str, float | None] = {}
        xhs_user_map: dict[str, float | None] = {}
        xhs_engage_map: dict[str, float | None] = {}
        dy_search_map: dict[str, float | None] = {}
        for rr in raw_metric_rows:
            s_nm, m_nm, od, val = rr["source"], rr["metric"], rr["obs_date"], _to_float(rr["value"])
            if s_nm == "xhs_pgy":
                if m_nm == "search_score":
                    xhs_raw_map[od] = val
                elif m_nm == "user_num":
                    xhs_user_map[od] = val
                elif m_nm == "engage_num":
                    xhs_engage_map[od] = val
            elif s_nm == "douyin_idx" and m_nm == "search_index":
                dy_search_map[od] = val

        mdf = _load_mkt(ent["symbol"]) if ent.get("symbol") else pd.DataFrame()
        m_close_map = dict(zip(mdf["trade_date"], mdf["close"])) if not mdf.empty else {}
        m_adj_map = dict(zip(mdf["trade_date"], mdf["adj_close"])) if not mdf.empty else {}
        m_pct_map = dict(zip(mdf["trade_date"], mdf["pct_chg"])) if not mdf.empty else {}
        m_vol_map = dict(zip(mdf["trade_date"], mdf["volume_shares"])) if not mdf.empty else {}
        # adj_close already is QFQ; apply the same dated factor to raw OHLC.
        factors = mdf["adj_close"] / mdf["close"]
        def adjusted(field):
            prices = dict(zip(mdf["trade_date"], mdf[field] * factors))
            return [_r(prices.get(d), 4) for d in cal]

        # Charts and cards show the first value ever published for each day; later revisions
        # (late source data, quarantines) are exported separately and never replace it.
        fr = {r["obs_date"]: dict(r) for r in conn.execute(
            "SELECT * FROM fact_heat_first_release WHERE entity_id=? AND algo_version=? AND obs_date>=?",
            (ent_id, algo_ver, start_d))}
        s_score = [_r(fr[d]["composite_score"], 1) if d in fr else None for d in cal]
        s_h = [_r(fr[d]["composite_h"], 2) if d in fr else None for d in cal]
        s_cov = [_r(fr[d]["source_coverage"], 2) if d in fr else (
            _r(cmap[d]["source_coverage"], 2) if d in cmap else None) for d in cal]
        s_mask = [fr[d]["coverage_mask"] if d in fr else (cmap[d].get("coverage_mask") if d in cmap else None)
                  for d in cal]
        s_contrib = {k: [_r(fr[d][f"contrib_{k}"], 2) if d in fr else None for d in cal] for k in ("xhs", "dy", "em")}
        s_release = [(2 if fr[d]["backfilled"] else 1) if d in fr else None for d in cal]
        # When the day's signal could first be known: the latest first arrival among its sources.
        arrivals: dict[str, dict[int, str]] = {}
        for r in conn.execute(
            """SELECT obs_date, source, MIN(available_at) AS t FROM fact_heat_daily
               WHERE entity_id=? AND quality_flag='ok' AND obs_date>=?
                 AND ((source='xhs_pgy' AND metric='search_score') OR (source='douyin_idx' AND metric='hot_index')
                      OR (source='em_rank' AND metric='rank'))
               GROUP BY obs_date, source""", (ent_id, start_d)):
            bit = {"xhs_pgy": 1, "douyin_idx": 2, "em_rank": 4}[r["source"]]
            arrivals.setdefault(r["obs_date"], {})[bit] = (
                dt.datetime.fromisoformat(r["t"]).astimezone(CST).strftime("%Y-%m-%d %H:%M"))
        s_first_avail = [
            max(arrivals[d][b] for b in (1, 2, 4) if fr[d]["coverage_mask"] & b and b in arrivals.get(d, {}))
            if d in fr and any(fr[d]["coverage_mask"] & b and b in arrivals.get(d, {}) for b in (1, 2, 4)) else None
            for d in cal
        ]
        s_h_revised = [
            _r(cmap[d]["composite_h"], 2)
            if d in fr and d in cmap and cmap[d]["composite_h"] is not None
            and abs(cmap[d]["composite_h"] - fr[d]["composite_h"]) >= 0.01 else None
            for d in cal
        ]
        s_xhs_z = [_r(cmap[d]["xhs_z"], 2) if d in cmap else None for d in cal]
        s_dy_z = [_r(cmap[d]["dy_z"], 2) if d in cmap else None for d in cal]
        s_em_z = [_r(cmap[d]["em_z"], 2) if d in cmap else None for d in cal]
        s_xhs_idx = [_r(cmap[d]["xhs_idx"], 1) if d in cmap else None for d in cal]
        s_xhs_search = [_r(xhs_raw_map.get(d), 0) for d in cal]
        s_xhs_user = [_r(xhs_user_map.get(d), 0) for d in cal]
        s_xhs_engage = [_r(xhs_engage_map.get(d), 0) for d in cal]
        s_dy_lvl = [_r(cmap[d]["dy_level"] - KAPPA, 0) if (d in cmap and cmap[d]["dy_level"] is not None) else None for d in cal]
        s_dy_search = [_r(dy_search_map.get(d), 0) for d in cal]
        s_em_rank = [cmap[d]["em_rank"] if d in cmap else None for d in cal]
        s_em_pct = [_r(cmap[d]["em_pct_rank"], 4) if d in cmap else None for d in cal]
        s_notes = [cmap[d]["peak_note"] if d in cmap else None for d in cal]
        s_adj = [_r(m_adj_map.get(d), 4) for d in cal]
        s_close = [_r(m_close_map.get(d), 3) for d in cal]
        s_open, s_high, s_low = map(adjusted, ("open", "high", "low"))
        s_qfq_close = s_adj
        s_pct = [_r(m_pct_map.get(d), 2) for d in cal]

        # Latest settled composite observation: ALWAYS pick the newest valid first-release composite day
        # (never retreat days back to an older full-coverage day when e.g. Douyin lagged at 09:15).
        # Full-coverage reference and any post-arrival revision are exported transparently alongside.
        sm = ent["source_mask"]
        exp_cov = (
            (cfg["weights"]["xhs"] if sm.get("xhs") else 0.0)
            + (cfg["weights"]["douyin"] if sm.get("douyin") else 0.0)
            + (cfg["weights"]["em"] if sm.get("em") else 0.0)
        )
        full_mask = int(bool(sm.get("xhs"))) + 2 * int(bool(sm.get("douyin"))) + 4 * int(bool(sm.get("em")))
        valid_c = [{**cmap[d], **fr[d]} for d in cal if d in fr and d in cmap]
        full_c = [c for c in valid_c if c["source_coverage"] >= exp_cov - 1e-6]
        lat_c = valid_c[-1] if valid_c else None
        lat_full_c = full_c[-1] if full_c else None
        if lat_c is None:
            # Single-source names (e.g. Wens, EM only) still show their component, never a composite.
            partial = [cmap[d] for d in cal if d in cmap and cmap[d].get("coverage_mask")]
            lat_c = partial[-1] if partial else None
        lat_m = mdf.iloc[-1] if not mdf.empty else None

        lat_mask = int(lat_c["coverage_mask"]) if (lat_c and lat_c.get("coverage_mask") is not None) else None
        is_partial_latest = bool(
            lat_c and lat_c.get("composite_h") is not None and lat_mask is not None and lat_mask != full_mask
        )
        lat_missing_sources = _missing_sources_for_mask(full_mask, lat_mask) if is_partial_latest else []
        h_rev_latest = None
        rev_mask_latest = None
        if lat_c and lat_c.get("composite_h") is not None:
            ld = lat_c["obs_date"]
            if ld in fr and ld in cmap and cmap[ld]["composite_h"] is not None:
                if abs(cmap[ld]["composite_h"] - fr[ld]["composite_h"]) >= 0.01:
                    h_rev_latest = _r(cmap[ld]["composite_h"], 2)
                    rev_mask_latest = cmap[ld].get("coverage_mask")

        # Relative strength (20 trading days)
        stock_adj_s = pd.Series([m_adj_map.get(d) for d in cal], index=cal, dtype=float)
        rs_sec = _relative_strength(stock_adj_s, bench_adj_series["hog_sector"], 20) if ent["entity_type"] == "stock" else None
        rs_hs = _relative_strength(stock_adj_s, bench_adj_series["hs300"], 20) if ent["entity_type"] == "stock" else None
        in_basket = ent_id in basket_cfg["members"]
        basket_self = basket_full
        if in_basket:
            basket_self, _ = build_hog_basket(basket_cfg["members"], sessions_cn, member_adj,
                                              basket_cfg["min_members"], exclude=ent_id)
        basket_self_s = pd.Series([basket_self.get(d) for d in cal], index=cal, dtype=float)
        rs_bk = _relative_strength(stock_adj_s, basket_self_s, 20) if ent["entity_type"] == "stock" else None
        bk_common = stock_adj_s[stock_adj_s.notna() & basket_self_s.notna()].index
        common = stock_adj_s[stock_adj_s.notna() & bench_adj_series["hog_sector"].notna()].index
        rs_start = common[-21] if rs_sec is not None else None
        rs_end = common[-1] if rs_sec is not None else None

        # Descriptive heat vs excess-return divergence
        # Allow natural T-1 heat vs T EOD price (or weekend gap up to 3 calendar days).
        div_tag = None
        div_date = None
        if lat_c and rs_end and lat_c.get("composite_h") is not None and rs_bk is not None:
            gap_days = (dt.date.fromisoformat(rs_end) - dt.date.fromisoformat(lat_c["obs_date"])).days
            if 0 <= gap_days <= 3:
                if lat_c["composite_h"] >= 1.5 and rs_bk < 0:
                    div_tag = "有热无价"
                    div_date = lat_c["obs_date"]
                elif lat_c["composite_h"] <= 0.0 and rs_bk > 0.05:
                    div_tag = "无热有价"
                    div_date = lat_c["obs_date"]

        # Previous day EM rank change
        em_chg = None
        if lat_c and lat_c["em_rank"]:
            prev = (dt.date.fromisoformat(lat_c["obs_date"]) - dt.timedelta(days=1)).isoformat()
            if cmap.get(prev, {}).get("em_rank"):
                em_chg = int(cmap[prev]["em_rank"] - lat_c["em_rank"])

        # Valuation block (live recalculated from latest close + audited fundamentals)
        val_block = None
        fund = ent.get("fundamentals")
        if fund:
            fx = hkd_cny if ent.get("currency") == "HKD" else 1.0
            px_now = _to_float(lat_m["close"]) if lat_m is not None else None
            bvps_local = fund.get("bvps_local") or ((fund.get("bvps_cny") / fx) if fund.get("bvps_cny") else None)
            pb_now = (px_now / bvps_local) if (px_now and bvps_local and bvps_local > 0) else None
            mcap_cny = (px_now * fund["total_shares_yi"] * fx) if (px_now and fund.get("total_shares_yi")) else None
            ev_cny = (mcap_cny + fund["net_debt_yi"]) if (mcap_cny is not None and fund.get("net_debt_yi") is not None) else None
            heads = fund.get("run_rate_heads_wan")
            ev_per_head = (ev_cny * 1e4 / heads) if (ev_cny and heads) else None
            mcap_per_head = (mcap_cny * 1e4 / heads) if (mcap_cny and heads) else None
            c_stale = cost_is_stale(fund, end_d)
            safety = compute_safety_metrics(fund, spot_latest_price, c_stale)
            val_block = {
                **fund,
                "bvps_local": _r(bvps_local, 2),
                "pb_latest": _r(pb_now, 2),
                "mcap_yi_cny": _r(mcap_cny, 2),
                "ev_yi_cny": _r(ev_cny, 2),
                "mcap_per_head_yuan": _r(mcap_per_head, 0),
                "ev_per_head_yuan": _r(ev_per_head, 0),
                "price_date": str(lat_m["trade_date"]) if lat_m is not None else None,
                "cost_age_days": cost_age_days(fund.get("cost_month"), end_d),
                "cost_stale": c_stale,
                **safety,
            }

        # Latest intraday trajectory stored in SQLite
        intra_rows = conn.execute(
            """
            SELECT trade_date, slot_time, price, pct_chg FROM fact_market_intraday
            WHERE symbol=? AND trade_date=(SELECT MAX(trade_date) FROM fact_market_intraday WHERE symbol=?)
            ORDER BY slot_time
            """,
            (ent.get("symbol") or "", ent.get("symbol") or ""),
        ).fetchall()
        intra_block = {
            "trade_date": intra_rows[0]["trade_date"],
            "slots": [r["slot_time"] for r in intra_rows],
            "prices": [_r(r["price"], 3) for r in intra_rows],
            "pct_chg": [_r(r["pct_chg"], 2) for r in intra_rows],
        } if intra_rows else None

        # Peaks in last 180 days (the page re-detects them inside the visible window)
        own_adj = {d: float(v) for d, v in m_adj_map.items() if v}
        if ent["entity_type"] == "stock":
            peak_bench = {"basket": {d: v for d, v in basket_self.items()}, "hog_sector": sector_adj_map}
        else:
            peak_bench = {"hs300": hs300_adj_map}
        sessions = sessions_hk if ent.get("currency") == "HKD" else sessions_cn
        peaks = _detect_peaks(
            cal[-180:], s_h[-180:], s_score[-180:], s_notes[-180:], s_mask[-180:], s_first_avail[-180:],
            sessions, own_adj, peak_bench, full_mask,
        )
        partial_peaks = _detect_partial_peaks(
            cal[-180:], s_h[-180:], s_score[-180:], s_notes[-180:], s_mask[-180:], s_first_avail[-180:],
            sessions, own_adj, peak_bench, full_mask,
        )

        # Coverage badge for entity
        sm = ent["source_mask"]
        if ent["entity_type"] == "sector_kw":
            static_badge = "2/2 社媒源"
        elif sm.get("xhs") and sm.get("douyin") and sm.get("em"):
            static_badge = "3/3 源"
        else:
            miss = [lbl for k, lbl in (("xhs", "小红书"), ("douyin", "抖音"), ("em", "东财")) if not sm.get(k)]
            static_badge = f"{3 - len(miss)}/3 源 · 缺{'、'.join(miss)}"

        if lat_c is None:
            lat_cov_badge = "暂无数据"
        elif is_partial_latest and lat_mask is not None:
            n_act = bin(lat_mask).count("1")
            n_exp = bin(full_mask).count("1")
            lat_cov_badge = f"{n_act}/{n_exp} 源 · 首发缺{'、'.join(lat_missing_sources)}"
        else:
            lat_cov_badge = lat_c["coverage_badge"]

        # Free capital-flow snapshot for this stock (from hog_flows, None if unavailable)
        ts_code_ent = _hog_flows._to_ts_code(ent["symbol"]) if ent.get("symbol") else None
        ft_ent = flows_core_turn.get(ts_code_ent) if ts_code_ent else None
        ft_lat = (ft_ent or {}).get("latest") or {}
        ft_series_map = {
            r["date"]: r for r in ((ft_ent or {}).get("series") or [])
        }
        fm_ent = flows_margin_map.get(ts_code_ent) if ts_code_ent else None
        fm_lat = (fm_ent or {}).get("latest") or {}
        is_sb_ent = bool(ts_code_ent and flows_southbound.get("ts_code") == ts_code_ent)
        sb_lat = (flows_southbound.get("latest") or {}) if is_sb_ent else {}

        enriched_sales = enrich_monthly_sales(
            company_sales.get(ent_id, []),
            fund,
            val_block,
            spot_rows_for_sales,
        )

        entities_out.append({
            "entity_id": ent_id,
            "tier": ent["tier"],
            "display_order": ent["display_order"],
            "entity_type": ent["entity_type"],
            "name": ent["name"],
            "tagline": ent["tagline"],
            "symbol": ent.get("symbol"),
            "tx_quote_code": ent.get("tx_quote_code"),
            "currency": ent.get("currency", "CNY"),
            "em_pool_type": ent.get("em_pool_type"),
            "pool": ent.get("pool", "core"),
            "in_hog_basket": in_basket,
            "full_mask": full_mask,
            "source_mask": sm,
            "static_badge": static_badge,
            "coverage": _r(lat_c["source_coverage"], 2) if lat_c else 0.0,
            "coverage_badge": lat_cov_badge,
            "latest": {
                "heat_date": lat_c["obs_date"] if lat_c else None,
                "score": _r(lat_c["composite_score"], 1) if lat_c else None,
                "h_sigma": _r(lat_c["composite_h"], 2) if lat_c else None,
                "latest_mask": lat_mask,
                "is_partial_latest": is_partial_latest,
                "latest_missing_sources": lat_missing_sources,
                "latest_full_date": lat_full_c["obs_date"] if lat_full_c else None,
                "latest_full_h_sigma": _r(lat_full_c["composite_h"], 2) if lat_full_c else None,
                "latest_full_score": _r(lat_full_c["composite_score"], 1) if lat_full_c else None,
                "h_revised_latest": h_rev_latest,
                "revised_mask_latest": rev_mask_latest,
                "xhs_idx": _r(lat_c["xhs_idx"], 1) if lat_c else None,
                "xhs_raw_score": _r(xhs_raw_map.get(lat_c["obs_date"]), 0) if lat_c else None,
                "xhs_mode": lat_c["xhs_mode"] if lat_c else None,
                "xhs_z": _r(lat_c["xhs_z"], 2) if lat_c else None,
                "dy_idx": _r(lat_c["dy_level"] - KAPPA, 0) if (lat_c and lat_c["dy_level"] is not None) else None,
                "dy_z": _r(lat_c["dy_z"], 2) if lat_c else None,
                "em_rank": lat_c["em_rank"] if lat_c else None,
                "em_pool_size": lat_c["em_pool_size"] if lat_c else None,
                "em_pct_rank": _r(lat_c["em_pct_rank"], 4) if lat_c else None,
                "em_rank_chg_1d": em_chg,
                "em_z": _r(lat_c["em_z"], 2) if lat_c else None,
                "contrib_xhs": _r(lat_c["contrib_xhs"], 2) if lat_c else None,
                "contrib_dy": _r(lat_c["contrib_dy"], 2) if lat_c else None,
                "contrib_em": _r(lat_c["contrib_em"], 2) if lat_c else None,
                "price_date": str(lat_m["trade_date"]) if lat_m is not None else None,
                "price_source": lat_m["data_source"],
                "rs_start": rs_start,
                "rs_end": rs_end,
                "close": _r(_to_float(lat_m["close"]), 3) if lat_m is not None else None,
                "pct_1d": _r(_to_float(lat_m["pct_chg"]), 2) if lat_m is not None else None,
                "rs_20d_sector": _r(rs_sec, 8),
                "rs_20d_hs300": _r(rs_hs, 8),
                "rs_20d_basket": _r(rs_bk, 8),
                "rs_basket_start": bk_common[-21] if rs_bk is not None else None,
                "rs_basket_end": bk_common[-1] if rs_bk is not None else None,
                "divergence_tag": div_tag,
                "divergence_date": div_date,
                "amount_cny_yi": _r(_to_float(ft_lat.get("amount_cny_yi")), 3),
                "turnover_pct": _r(_to_float(ft_lat.get("turnover_pct")), 2),
                "turnover_date": ft_lat.get("date"),
                "margin_status": (fm_ent or {}).get("status"),
                "margin_date": fm_lat.get("date"),
                "margin_rzye_yi": _r(_to_float(fm_lat.get("rzye_yi")), 3),
                "margin_rzjme_5d_yi": _r(_to_float(fm_lat.get("rzjme_5d_yi")), 4),
                "southbound_date": sb_lat.get("date") if is_sb_ent else None,
                "southbound_ratio_pct": _r(_to_float(sb_lat.get("hold_ratio_pct")), 2) if is_sb_ent else None,
                "southbound_chg_5d_pp": _r(_to_float(sb_lat.get("chg_ratio_5d_pp")), 2) if is_sb_ent else None,
            },
            "valuation": val_block,
            "peaks": peaks,
            "partial_peaks": partial_peaks,
            "series": {
                "dates": cal,
                "score": s_score,
                "h": s_h,
                "coverage": s_cov,
                "mask": s_mask,
                "release": s_release,
                "first_avail": s_first_avail,
                "h_revised": s_h_revised,
                "contrib_xhs": s_contrib["xhs"],
                "contrib_dy": s_contrib["dy"],
                "contrib_em": s_contrib["em"],
                **({"basket_ex_self": [_r(basket_self.get(d), 4) for d in cal]} if in_basket else {}),
                "xhs_z": s_xhs_z,
                "dy_z": s_dy_z,
                "em_z": s_em_z,
                "xhs_idx": s_xhs_idx,
                "xhs_search": s_xhs_search,
                "xhs_user": s_xhs_user,
                "xhs_engage": s_xhs_engage,
                "dy_idx": s_dy_lvl,
                "dy_search": s_dy_search,
                "em_rank": s_em_rank,
                "em_pct": s_em_pct,
                "open": s_open,
                "high": s_high,
                "low": s_low,
                "qfq_close": s_qfq_close,
                **export_volumes(ent["entity_type"], cal, m_vol_map),
                **({"amount_cny_yi": [_r(_to_float(ft_series_map[d].get("amount_cny_yi")), 3) if d in ft_series_map else None for d in cal],
                    "turnover_pct": [_r(_to_float(ft_series_map[d].get("turnover_pct")), 2) if d in ft_series_map else None for d in cal]}
                   if ent["entity_type"] == "stock" and ft_series_map else {}),
                "close": s_close,
                "adj_close": s_adj,
                "pct_chg": s_pct,
                "peak_note": s_notes,
            },
            "monthly_sales": enriched_sales,
            "announcements": ann_by_entity.get(ent_id),
            "intraday_last": intra_block,
        })

    heat_dates = [e["latest"]["heat_date"] for e in entities_out if quality.is_core(e) and e["latest"]["heat_date"]]
    first_release_since = conn.execute(
        "SELECT MIN(first_computed_at) FROM fact_heat_first_release WHERE algo_version=?", (algo_ver,)).fetchone()[0]

    market_date_cn = bench_out["hog_sector"]["latest_date"]
    auto_note = build_auto_research_note(cfg, market_date_cn, macro, flows, entities_out, announcements)
    rn_asof = auto_note.get("as_of")
    rn_age = (dt.date.fromisoformat(end_d) - dt.date.fromisoformat(rn_asof)).days if rn_asof else None

    auto_events, ev_meta = build_auto_events(macro, announcements)
    ev_latest = ev_meta.get("latest_date")
    ev_age = (dt.date.fromisoformat(end_d) - dt.date.fromisoformat(ev_latest)).days if ev_latest else None

    payload = {
        "schema_version": cfg["schema_version"],
        "algo_version": algo_ver,
        "meta": {
            "updated_at": iso_now(),
            "updated_display": now_cst().strftime("%Y-%m-%d %H:%M CST"),
            "weights": cfg["weights"],
            "research_note": auto_note,
            "research_note_status": {
                "as_of": rn_asof,
                "age_days": rn_age,
                "stale": bool(rn_age is not None and rn_age > 7),
                "is_static_manual": False,
                "is_auto_summary": True,
            },
            "events_status": {
                "source": ev_meta["source"],
                "count": ev_meta["count"],
                "latest_date": ev_latest,
                "age_days": ev_age,
                "stale": bool(ev_age is not None and ev_age > 30),
                "is_static_manual": False,
            },
            "sandbox": cfg["sandbox"],
            "clock": {
                "market_date_cn": bench_out["hs300"]["latest_date"],
                "market_date_hk": sessions_hk[-1] if sessions_hk else None,
                "heat_date": max(heat_dates) if heat_dates else None,
                "report_periods": sorted({e["fundamentals"]["report_period"] for e in cfg["entities"]
                                          if e.get("fundamentals")}),
            },
            "macro_error": macro_error,
            "flows_error": flows_error,
            "announcements_error": announcements_error,
            # Days before this were computed in one pass when the algorithm version went live
            # (rolling windows still end at t-1); later 'release=2' points are true late revisions.
            "first_release_since": first_release_since[:10] if first_release_since else None,
            "schedule_summary": cfg["schedule"]["summary"],
            "hkd_cny_rate": _r(hkd_cny, 4),
            "hkd_cny_date": fx_row["trade_date"],
            "market_date": market_date_cn,
            "price_basis": "qfq",
            "volume_unit": "shares",
            "sources_status": {
                "xhs_pgy": {"label": "小红书 · 蒲公英", "latest_date": wm_xhs, "status": "ok" if wm_xhs else "missing"},
                "douyin_idx": {"label": "抖音指数", "latest_date": wm_dy, "status": "ok" if wm_dy else "missing"},
                "em_rank": {"label": "东财人气", "latest_date": wm_em, "status": "ok" if wm_em else "missing"},
            },
        },
        "benchmarks": bench_out,
        "entities": entities_out,
        "events": auto_events,
        "announcements": announcements,
        "universe": build_universe(conn, cfg, bench_out["hs300"]["latest_date"], hkd_cny, basket_cfg,
                                   sessions_cn, member_adj, flows=flows, spot_latest_price=spot_latest_price),
        "macro": macro,
        "flows": flows,
    }

    # Report gaps against yesterday, not against the newest successful term.
    # This also works for an offline rebuild after a failed morning run.
    observation = (now_cst().date() - dt.timedelta(days=1)).isoformat()
    payload["meta"]["heat_observation_date"] = observation
    gaps = quality.heat_gaps(entities_out, observation)
    for key, info in payload["meta"]["sources_status"].items():
        info["missing_entities"] = gaps[key]
        if gaps[key] and info["latest_date"]:
            info["status"] = "partial"
        if info["latest_date"] and (now_cst().date()-dt.date.fromisoformat(info["latest_date"])).days > 2:
            info["status"] = "lagging"
    data_bytes = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")
    quality.validate_payload(json.loads(data_bytes), cfg, now_cst())
    digest = sha256_bytes(data_bytes)
    export_dir.mkdir(parents=True, exist_ok=True)
    atomic_write_bytes(export_dir / "heat-v2.json", data_bytes)

    qt_symbols = ["whHKDCNY"] + [b["tx_code"] for b in cfg["benchmarks"]] + [
        e["tx_quote_code"] for e in cfg["entities"] if e["entity_type"] == "stock" and quality.is_core(e)
    ]
    manifest = {
        "schema_version": cfg["schema_version"],
        "algo_version": algo_ver,
        "published_at": payload["meta"]["updated_at"],
        "published_display": payload["meta"]["updated_display"],
        "data_file": "heat-v2.json",
        "sha256": digest,
        "short_hash": digest[:12],
        "bytes": len(data_bytes),
        "watermarks": {
            "xhs_pgy": wm_xhs,
            "douyin_idx": wm_dy,
            "em_rank": wm_em,
            "market_daily": bench_out["hog_sector"]["latest_date"],
            "market_intraday": wm_intra,
        },
        "realtime_config": {
            "provider": "tencent_qt_cors",
            "endpoint": TX_QT_URL,
            "encoding": "gbk",
            "poll_interval_sec": cfg["schedule"]["intraday_interval_min"] * 60,
            "symbols": qt_symbols,
        },
    }
    atomic_write_bytes(export_dir / "manifest.json", json.dumps(manifest, ensure_ascii=False, indent=2).encode("utf-8"))
    return manifest


# ===================== Backup (Online SQLite + GFS) & Restore Verify =====================

def run_backup(conn: sqlite3.Connection, data_dir: Path, cfg: dict[str, Any], verify_restore: bool = False) -> dict[str, Any]:
    today = now_cst()
    ymd = today.strftime("%Y%m%d")
    run_id = new_run_id("backup")
    start_sync_log(conn, run_id, "backup", "sqlite_gfs", 0.0)

    with tempfile.TemporaryDirectory(prefix="pig_heat_bak_") as tmp:
        tmp_dir = Path(tmp)
        snap_db = tmp_dir / "pig_heat.sqlite3"
        dst = sqlite3.connect(str(snap_db))
        try:
            conn.backup(dst)
            dst.commit()
        finally:
            dst.close()

        # Verify integrity on snapshot before archiving
        chk_conn = sqlite3.connect(str(snap_db))
        try:
            res = chk_conn.execute("PRAGMA integrity_check;").fetchone()[0]
            if res != "ok":
                raise RuntimeError(f"Snapshot integrity_check failed: {res}")
        finally:
            chk_conn.close()

        # Export CSV.gz partitions for off-site lightweight archival
        exp_day = data_dir / "exports" / f"dt={today.strftime('%Y-%m-%d')}"
        exp_day.mkdir(parents=True, exist_ok=True)
        for tbl in ("fact_heat_daily", "fact_heat_composite", "fact_market_daily", "fact_market_intraday"):
            df = pd.read_sql_query(f"SELECT * FROM {tbl}", conn)
            buf = df.to_csv(index=False).encode("utf-8")
            atomic_write_bytes(exp_day / f"{tbl}.csv.gz", gzip.compress(buf, compresslevel=6))

        # Package daily snapshot tar.gz
        daily_arc = data_dir / "backups" / "daily" / f"pig-heat-{ymd}.tar.gz"
        tmp_arc = tmp_dir / f"pig-heat-{ymd}.tar.gz"
        with tarfile.open(tmp_arc, "w:gz") as tf:
            tf.add(snap_db, arcname="pig_heat.sqlite3")
        arc_bytes = tmp_arc.read_bytes()
        arc_sha = sha256_bytes(arc_bytes)
        atomic_write_bytes(daily_arc, arc_bytes)
        atomic_write_bytes(daily_arc.with_suffix(".gz.sha256"), f"{arc_sha}  {daily_arc.name}\n".encode("utf-8"))

        # GFS promotion: Sunday -> weekly, Day 1 -> monthly
        if today.weekday() == 6:
            shutil.copy2(daily_arc, data_dir / "backups" / "weekly" / daily_arc.name)
        if today.day == 1:
            shutil.copy2(daily_arc, data_dir / "backups" / "monthly" / daily_arc.name)

        # GFS retention pruning (30 daily, 26 weekly, monthly permanent)
        for folder, keep in ((data_dir / "backups/daily", 30), (data_dir / "backups/weekly", 26)):
            arcs = sorted(folder.glob("pig-heat-*.tar.gz"))
            for old in arcs[:-keep]:
                old.unlink(missing_ok=True)
                old.with_suffix(".gz.sha256").unlink(missing_ok=True)

        restore_result = None
        if verify_restore:
            restore_dir = tmp_dir / "restore_test"
            restore_dir.mkdir()
            with tarfile.open(daily_arc, "r:gz") as tf:
                tf.extractall(restore_dir)
            rconn = open_db(restore_dir / "pig_heat.sqlite3")
            try:
                ic = rconn.execute("PRAGMA integrity_check;").fetchone()[0]
                assert ic == "ok", f"Restore integrity failed: {ic}"
                recomputed = recompute_all_composites(rconn, cfg)
                # Compare restored composite count & latest H with live DB
                live_cnt = conn.execute("SELECT COUNT(*) FROM fact_heat_composite WHERE composite_h IS NOT NULL").fetchone()[0]
                rest_cnt = rconn.execute("SELECT COUNT(*) FROM fact_heat_composite WHERE composite_h IS NOT NULL").fetchone()[0]
                assert live_cnt == rest_cnt, f"Composite count mismatch: live={live_cnt} vs restored={rest_cnt}"
                restore_result = {"integrity": ic, "recomputed_rows": recomputed, "non_null_composite_match": live_cnt}
            finally:
                rconn.close()

    finish_sync_log(conn, run_id, "success", manifest_sha256=arc_sha)
    return {"backup_file": str(daily_arc), "sha256": arc_sha, "bytes": len(arc_bytes), "restore_verify": restore_result}


# ===================== Seed Existing Zero-Cost Samples =====================

def seed_existing_samples(
    conn: sqlite3.Connection,
    data_dir: Path,
    cfg: dict[str, Any],
    v1_local_dir: Path | None,
    xhs_3stocks_json: Path | None,
) -> dict[str, Any]:
    """Import already-paid XHS 91-day data on disk into SQLite WAL with $0 extra spend."""
    run_id = new_run_id("seed_existing")
    start_sync_log(conn, run_id, "seed_existing", "xhs_pgy", 0.0)
    kw_to_ent = {e["search_keyword"]: e["entity_id"] for e in cfg["entities"]}
    ts = iso_now()
    total_w = 0
    seeded_entities: set[str] = set()

    # 1) V1 raw xhs_pgy JSON files (dongrui, shennong, juxing, live_hog, hog_price)
    if v1_local_dir and v1_local_dir.is_dir():
        for jf in sorted((v1_local_dir / "raw" / "xhs_pgy").rglob("*.json")):
            try:
                payload = json.loads(jf.read_text(encoding="utf-8"))
                params = payload.get("params") or {}
                kw = params.get("search_word") or params.get("keyword")
                ent_id = kw_to_ent.get(kw)
                if not ent_id:
                    continue
                _, digest = archive_raw(data_dir, "xhs_pgy", ent_id, run_id, payload)
                recs = parse_xhs_pgy_payload(ent_id, payload)
                w, _ = insert_heat_records(conn, recs, run_id, digest, ts)
                total_w += w
                seeded_entities.add(ent_id)
            except Exception as exc:
                print(f"[seed] skip {jf}: {exc}", file=sys.stderr)

        # Also import 牧原股份 from V1 keyword_daily.parquet if not in raw/
        pq = v1_local_dir / "keyword_daily.parquet"
        if pq.is_file():
            df = pd.read_parquet(pq)
            for kw, ent_id in kw_to_ent.items():
                if ent_id in seeded_entities:
                    continue
                sub = df[df["keyword"] == kw]
                if sub.empty:
                    continue
                payload = {"seeded_from": "v1_parquet", "keyword": kw, "rows": sub.to_dict(orient="records")}
                _, digest = archive_raw(data_dir, "xhs_pgy", ent_id, run_id, payload)
                recs = []
                for _, row in sub.iterrows():
                    d = str(row["date"])[:10]
                    for col in ("search_score", "user_num", "engage_num", "read_num", "note_num"):
                        if col in row:
                            recs.append({"entity_id": ent_id, "source": "xhs_pgy", "metric": col, "obs_date": d, "value": _to_float(row[col])})
                w, _ = insert_heat_records(conn, recs, run_id, digest, ts)
                total_w += w
                seeded_entities.add(ent_id)

    # 2) Newly probed 3-stock XHS JSON (德康农牧, 华统股份, 新五丰)
    if xhs_3stocks_json and xhs_3stocks_json.is_file():
        items = json.loads(xhs_3stocks_json.read_text(encoding="utf-8"))
        for item in items:
            resp = item.get("response") or {}
            body = item.get("body") or {}
            params = resp.get("params") or {}
            kw = body.get("search_word") or params.get("search_word") or params.get("keyword")
            ent_id = kw_to_ent.get(kw)
            if not ent_id:
                continue
            _, digest = archive_raw(data_dir, "xhs_pgy", ent_id, run_id, resp)
            recs = parse_xhs_pgy_payload(ent_id, resp)
            w, _ = insert_heat_records(conn, recs, run_id, digest, ts)
            total_w += w
            seeded_entities.add(ent_id)

    finish_sync_log(conn, run_id, "success", rows_written=total_w)
    return {"seeded_entities": sorted(seeded_entities), "rows_written": total_w}


# ===================== Daily Heat Sync (Paid + Free) =====================

def sync_heat_all(
    conn: sqlite3.Connection,
    data_dir: Path,
    cfg: dict[str, Any],
    api_key: str | None,
    baostock_dir: Path | None,
    skip_xhs: bool = False,
    skip_douyin: bool = False,
    dy_start_date: str | None = None,
    dy_end_date: str | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    budget = cfg["budget"]
    cap_usd = float(budget["monthly_hard_cap_usd"])
    xhs_unit = float(budget["xhs_pgy_unit_cost_usd"])
    dy_unit = float(budget["douyin_idx_unit_cost_usd"])
    dy_batch_sz = int(budget.get("douyin_max_batch_size", 4))

    today = now_cst().strftime("%Y-%m-%d")
    yesterday = (now_cst() - dt.timedelta(days=1)).strftime("%Y-%m-%d")

    # Determine due XHS entities (skip those already fetched today)
    xhs_due = []
    if not skip_xhs:
        for e in cfg["entities"]:
            if not e["source_mask"].get("xhs"):
                continue
            already = conn.execute(
                "SELECT 1 FROM fact_heat_daily WHERE entity_id=? AND source='xhs_pgy' AND fetched_at LIKE ? LIMIT 1",
                (e["entity_id"], f"{today}%"),
            ).fetchone()
            if not already:
                xhs_due.append(e)

    # Determine due Douyin batches (only supported keywords, <= 4 per batch)
    dy_entities = []
    if not skip_douyin:
        for e in cfg["entities"]:
            if not e["source_mask"].get("douyin"):
                continue
            already = conn.execute(
                "SELECT 1 FROM fact_heat_daily WHERE entity_id=? AND source='douyin_idx' AND fetched_at LIKE ? LIMIT 1",
                (e["entity_id"], f"{today}%"),
            ).fetchone()
            if not already:
                dy_entities.append(e)
    dy_batches = [dy_entities[i:i + dy_batch_sz] for i in range(0, len(dy_entities), dy_batch_sz)]

    spent_before = month_spent_usd(conn)
    est_cost = len(xhs_due) * xhs_unit + len(dy_batches) * dy_unit

    plan = {
        "at": iso_now(),
        "month_spent_before_usd": _r(spent_before, 4),
        "monthly_cap_usd": cap_usd,
        "xhs_due": [e["name"] for e in xhs_due],
        "dy_batches": [[e["name"] for e in b] for b in dy_batches],
        "estimated_cost_usd": _r(est_cost, 4),
    }
    if dry_run:
        return plan

    if est_cost > 0:
        # The CLI holds the database lock. Absence of a fact row does NOT
        # prove that a previous POST was not charged (including a crash).
        previous = conn.execute(
            "SELECT run_id FROM meta_sync_log WHERE job_type='heat_daily' "
            "AND started_at LIKE ? AND (estimated_cost_usd>0 OR requests_count>0 OR actual_cost_usd>0)",
            (today + "%",),
        ).fetchone()
        quality.check(previous is None, "paid sync already attempted today; use free rebuild-market")

    run_id = new_run_id("heat_daily")
    start_sync_log(conn, run_id, "heat_daily", "all", estimated_cost=est_cost)

    sess = direct_session()
    reqs = 0
    actual_cost = 0.0
    written_total = 0
    quar_total = 0
    errors: list[str] = []
    network_gaps: list[str] = []
    uncertain_charge = False
    bal_before, free_before = (get_tikhub_balance(api_key) if (api_key and est_cost > 0) else (None, None))
    budget_halted = False

    # 1) XHS PGY (paid)
    if xhs_due:
        if not api_key:
            errors.append("missing TIKHUB_API_KEY for xhs_pgy")
        else:
            for e in xhs_due:
                if spent_before + actual_cost + xhs_unit > cap_usd:
                    budget_halted = True
                    errors.append(f"monthly cap ${cap_usd} reached before xhs {e['name']}")
                    break
                try:
                    code, raw = paid_post(TIKHUB_PGY_URL, api_key, body={"search_word": e["search_keyword"]})
                    reqs += 1
                    if code == 200:
                        actual_cost += xhs_unit
                        payload = json.loads(raw)
                        _, digest = archive_raw(data_dir, "xhs_pgy", e["entity_id"], run_id, payload)
                        recs = parse_xhs_pgy_payload(e["entity_id"], payload)
                        if not recs:
                            errors.append(f"xhs {e['name']}: empty response")
                        w, q = insert_heat_records(conn, recs, run_id, digest, iso_now())
                        written_total += w
                        quar_total += q
                    else:
                        errors.append(f"xhs {e['name']} HTTP {code}")
                except PaidTransportError as exc:
                    if exc.sent:
                        uncertain_charge = True
                        reqs += 1
                        actual_cost += xhs_unit
                    network_gaps.append(f"xhs {e['name']} {yesterday}: {exc}")
                except Exception as exc:
                    errors.append(f"xhs {e['name']} err: {exc}")
                time.sleep(CALL_GAP_S)

    # 2) Douyin Index (paid, batched <= 4 keywords/call)
    if dy_batches and not budget_halted:
        if not api_key:
            errors.append("missing TIKHUB_API_KEY for douyin_idx")
        else:
            sd = (dy_start_date or (now_cst() - dt.timedelta(days=95)).strftime("%Y%m%d")).replace("-", "")
            ed = (dy_end_date or yesterday).replace("-", "")
            for b_idx, batch in enumerate(dy_batches, 1):
                if spent_before + actual_cost + dy_unit > cap_usd:
                    budget_halted = True
                    errors.append(f"monthly cap ${cap_usd} reached before douyin batch {b_idx}")
                    break
                kw_csv = ",".join(e["search_keyword"] for e in batch)
                try:
                    code, raw = paid_post(
                        TIKHUB_DY_TREND_URL, api_key,
                        params={"keyword_list": kw_csv, "start_date": sd, "end_date": ed, "app_name": "aweme"},
                    )
                    reqs += 1
                    if code == 200:
                        actual_cost += dy_unit
                        payload = json.loads(raw)
                        _, digest = archive_raw(data_dir, "douyin_idx", f"batch{b_idx}", run_id, payload)
                        recs = parse_douyin_trend_payload({e["search_keyword"]: e["entity_id"] for e in batch}, payload)
                        if {r["entity_id"] for r in recs if r["metric"] == "hot_index"} != {e["entity_id"] for e in batch}:
                            errors.append(f"douyin batch {b_idx}: incomplete response")
                        w, q = insert_heat_records(conn, recs, run_id, digest, iso_now())
                        written_total += w
                        quar_total += q
                    else:
                        errors.append(f"douyin batch {b_idx} ({kw_csv}) HTTP {code}")
                except PaidTransportError as exc:
                    if exc.sent:
                        uncertain_charge = True
                        reqs += 1
                        actual_cost += dy_unit
                    network_gaps.append(f"douyin batch {b_idx} ({kw_csv}) {yesterday}: {exc}")
                except Exception as exc:
                    errors.append(f"douyin batch {b_idx} err: {exc}")
                time.sleep(CALL_GAP_S)

    # 3) EastMoney A & HK rank (FREE — always runs even if paid budget halted!)
    ext_warnings: list[str] = []
    for e in cfg["entities"]:
        if not e["source_mask"].get("em"):
            continue
        for attempt in range(3):
            try:
                raw_p, recs = fetch_em_rank(sess, e)
                _, digest = archive_raw(data_dir, "em_rank", e["entity_id"], run_id, raw_p)
                w, q = insert_heat_records(conn, recs, run_id, digest, iso_now())
                written_total += w
                quar_total += q
                break
            except Exception as exc:
                if attempt == 2:
                    # The extended pool is display-only; its gaps are shown as missing, not as a failed run.
                    (errors if quality.is_core(e) else ext_warnings).append(f"em {e['name']} err: {exc}")
                time.sleep(1.5 * (attempt + 1))
        time.sleep(0.35)

    # 4) Market daily klines (FREE)
    mkt_rows = comp_rows = 0
    try:
        mkt_rows = sync_market_daily(conn, cfg, baostock_dir)
        comp_rows = recompute_all_composites(conn, cfg)
    except Exception as exc:
        errors.append(f"market/compute: {exc}")

    bal_after, free_after = (get_tikhub_balance(api_key) if (api_key and reqs > 0) else (None, None))
    if bal_before is not None and bal_after is not None and bal_before >= bal_after:
        # A disconnected request can settle after the balance snapshot.
        delta = round(bal_before - bal_after, 4)
        actual_cost = max(actual_cost, delta) if uncertain_charge else delta

    if budget_halted:
        status = "budget_halted"
    elif errors or len(network_gaps) > 1 or (network_gaps and not written_total):
        status = "partial"
    elif network_gaps:
        status = "degraded"
    else:
        status = "quarantined" if quar_total else "success"
    errors.extend(network_gaps)
    finish_sync_log(
        conn, run_id, status,
        requests_count=reqs,
        actual_cost_usd=actual_cost,
        balance_after_usd=bal_after,
        rows_written=written_total + mkt_rows,
        rows_quarantined=quar_total,
        error_summary="; ".join(errors) if errors else None,
    )
    return {
        "run_id": run_id,
        "status": status,
        "paid_requests": reqs,
        "actual_cost_usd": actual_cost,
        "balance_before": bal_before,
        "balance_after": bal_after,
        "free_credit_after": free_after,
        "heat_rows_written": written_total,
        "heat_rows_quarantined": quar_total,
        "market_rows_written": mkt_rows,
        "composite_rows": comp_rows,
        "errors": errors,
        "ext_warnings": ext_warnings,
    }


# ===================== CLI Entrypoint =====================

CALENDAR_GATED_CMDS = ("sync-heat", "sync-intraday", "sync-eod")


def main() -> int:
    ap = argparse.ArgumentParser(description="AlphaNotes Pig-Heat V2 Pipeline")
    ap.add_argument("cmd", choices=["seed", "sync-heat", "sync-intraday", "sync-eod", "sync-volume",
                                    "rebuild-market", "compute-export", "verify-export", "backup"])
    ap.add_argument("--config", default=str(DEFAULT_CONFIG_PATH))
    ap.add_argument("--data-dir", default=None)
    ap.add_argument("--export-dir", default=str(DEFAULT_EXPORT_DIR))
    ap.add_argument("--baostock-dir", default=os.environ.get("BAOSTOCK_DAILY_DIR"))
    ap.add_argument("--env-path", default=None)
    ap.add_argument("--v1-local-dir", default=None)
    ap.add_argument("--xhs-3stocks-json", default=None)
    ap.add_argument("--skip-xhs", action="store_true")
    ap.add_argument("--skip-douyin", action="store_true")
    ap.add_argument("--dy-start-date", default=None, help="YYYYMMDD for Douyin backfill")
    ap.add_argument("--dy-end-date", default=None, help="YYYYMMDD")
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--verify-restore", action="store_true")
    ap.add_argument("--ignore-calendar", action="store_true",
                    help="manual backfill: run sync-heat/-intraday/-eod even on A-share closed days")
    args = ap.parse_args()

    if args.cmd in CALENDAR_GATED_CMDS and not args.ignore_calendar:
        # Must precede the config, the database and every paid request.
        today = now_cst().date()
        closure = trading_calendar.load_calendar().cn_closure_reason(today)
        if closure:
            print(f"[calendar] A股休市（{today}：{closure}），跳过付费采集（{args.cmd}），0 次付费请求",
                  file=sys.stderr)
            print(json.dumps({"skipped": "cn_market_closed", "date": today.isoformat(),
                              "reason": closure, "paid_requests": 0}, ensure_ascii=False))
            return 0

    cfg = json.loads(Path(args.config).read_text(encoding="utf-8"))
    quality.validate_config(cfg)
    export_dir = Path(args.export_dir).resolve()
    if args.cmd == "verify-export":
        manifest = json.loads((export_dir / "manifest.json").read_bytes())
        raw = (export_dir / "heat-v2.json").read_bytes()
        quality.check(manifest["sha256"] == sha256_bytes(raw) and manifest["bytes"] == len(raw)
                      and manifest["short_hash"] == manifest["sha256"][:12], "manifest mismatch")
        data = json.loads(raw)
        quality.validate_payload(data, cfg, now_cst())
        quality.check(manifest["data_file"] == "heat-v2.json" and
                      manifest["realtime_config"]["endpoint"] == TX_QT_URL and
                      manifest["published_at"] == data["meta"]["updated_at"], "manifest source/time")
        quality.check(manifest["watermarks"]["market_daily"] == data["meta"]["market_date"] and
                      all(manifest["watermarks"][k] == v["latest_date"]
                          for k, v in data["meta"]["sources_status"].items()), "watermark mismatch")
        print("PASS: verified export", manifest["short_hash"])
        return 0
    data_dir = get_data_dir(args.data_dir)
    bs_dir = Path(args.baostock_dir).resolve() if args.baostock_dir else None

    # Exclusive file lock prevents overlapping cron/systemd runs
    lock_path = data_dir / "db" / ".pig_heat_v2.lock"
    with open(lock_path, "w", encoding="utf-8") as lock_f:
        fcntl.flock(lock_f.fileno(), fcntl.LOCK_EX)
        db_path = data_dir / "db" / "pig_heat.sqlite3"
        conn = open_db(db_path, migrate=args.cmd != "sync-intraday" or not db_path.exists())
        try:
            if args.cmd not in ("sync-volume", "sync-intraday", "backup"):
                sync_dim_entities(conn, cfg)

            if args.cmd == "seed":
                res = seed_existing_samples(
                    conn, data_dir, cfg,
                    Path(args.v1_local_dir) if args.v1_local_dir else None,
                    Path(args.xhs_3stocks_json) if args.xhs_3stocks_json else None,
                )
            elif args.cmd == "sync-heat":
                api_key = load_tikhub_key(Path(args.env_path) if args.env_path else None)
                res = sync_heat_all(
                    conn, data_dir, cfg, api_key, bs_dir,
                    skip_xhs=args.skip_xhs, skip_douyin=args.skip_douyin,
                    dy_start_date=args.dy_start_date, dy_end_date=args.dy_end_date,
                    dry_run=args.dry_run,
                )
                if not args.dry_run:
                    if res["status"] not in ("success", "quarantined", "degraded"):
                        raise RuntimeError(f"heat: {res['status']} {res['errors']}")
                    if res["status"] == "degraded":
                        print(f"[heat] degraded: {res['errors']}", file=sys.stderr)
                    res["manifest"] = export_static_v2(conn, cfg, export_dir)
            elif args.cmd == "sync-intraday":
                res = sync_market_intraday(conn, data_dir, cfg, force=args.force)
            elif args.cmd in ("sync-eod", "rebuild-market"):
                # Never invent a new intraday slot on a late EOD retry.
                mkt_rows = sync_market_daily(conn, cfg, bs_dir, require_close=args.cmd == "sync-eod")
                comp_rows = recompute_all_composites(conn, cfg)
                manifest = export_static_v2(conn, cfg, export_dir)
                res = {"market_rows": mkt_rows, "composite_rows": comp_rows, "manifest": manifest}
            elif args.cmd == "sync-volume":
                updated = sync_stock_volumes(conn, cfg, bs_dir)
                missing = conn.execute("""
                    SELECT COUNT(*) FROM fact_market_daily d JOIN dim_entities e ON d.symbol=e.symbol
                    WHERE e.entity_type='stock' AND e.is_active=1 AND d.volume_shares IS NULL
                    AND d.trade_date >= date((SELECT MAX(trade_date) FROM fact_market_daily), '-365 days')
                """).fetchone()[0]
                quality.check(not missing, f"volume backfill incomplete: {missing} missing")
                res = {"volume_rows": updated, "manifest": export_static_v2(conn, cfg, export_dir)}
            elif args.cmd == "compute-export":
                comp_rows = recompute_all_composites(conn, cfg)
                manifest = export_static_v2(conn, cfg, export_dir)
                res = {"composite_rows": comp_rows, "manifest": manifest}
            elif args.cmd == "backup":
                res = run_backup(conn, data_dir, cfg, verify_restore=args.verify_restore)
            else:
                raise ValueError(args.cmd)

            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0
        except Exception as exc:
            conn.rollback()
            failure = new_run_id("pipeline")
            start_sync_log(conn, failure, "pipeline", args.cmd)
            finish_sync_log(conn, failure, "failed", error_summary=str(exc)[:500])
            if args.cmd == "sync-eod" and isinstance(exc, quality.ClosingPending):
                print(f"[eod] not published: {exc}", file=sys.stderr)
                return 75
            raise
        finally:
            conn.close()


if __name__ == "__main__":
    raise SystemExit(main())
