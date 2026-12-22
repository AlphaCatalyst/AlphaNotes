"""Offline regression tests for the 2026-12-17 mixed-basis publication."""

import datetime as dt
import json
from unittest.mock import Mock

import pandas as pd
import pytest
import requests

import market_quality as quality
import pig_heat_v2 as v


NOW = dt.datetime(2026, 12, 17, 15, 15, tzinfo=v.CST)


@pytest.fixture
def cfg():
    return json.loads(v.DEFAULT_CONFIG_PATH.read_text())


@pytest.fixture
def db(tmp_path, cfg, monkeypatch):
    monkeypatch.setattr(v, "now_cst", lambda: NOW)
    conn = v.open_db(tmp_path / "db" / "pig_heat.sqlite3")
    v.sync_dim_entities(conn, cfg)
    yield conn
    conn.close()


def test_mixed_basis_and_matched_sessions():
    dates = pd.bdate_range("2026-11-18", "2026-12-17")
    etf = pd.Series(0.54, index=dates)
    my = pd.Series(44.0, index=dates)
    dr = pd.Series(18.0, index=dates)
    etf.iloc[[0, 1, -2, -1]] = [0.541, 0.531, 0.536, 0.538]
    my.iloc[[0, 1, -2, -1]] = [45.57, 44.45, 43.33, 43.21]
    dr.iloc[[0, 1, -2, -1]] = [16.70, 16.32, 20.13, 21.23]
    rs = v._relative_strength
    assert rs(my, etf) == pytest.approx(-0.0405446996)
    assert rs(dr, etf) == pytest.approx(0.2839321835)
    assert rs(my.iloc[:-1], etf) == pytest.approx(-0.0402853245)
    assert rs(dr.iloc[:-1], etf) == pytest.approx(0.216633524)
    my.iloc[-2] = 834.751
    assert round(rs(my.iloc[:-1], etf), 4) == 17.4889
    bad = [
        dict(trade_date=d, open=c, close=c, low=c, high=c, adj_close=adj, pct_chg=pct)
        for d, c, adj, pct in [("2026-12-15", 43.9, 43.9, -1.06), ("2026-12-16", 43.33, 834.751, -1.16)]
    ]
    with pytest.raises(ValueError, match="discontinuity"):
        quality.validate_bars("sz002714", bad, NOW)


def test_501_no_baostock_overwrite_or_false_success(db, cfg, tmp_path, monkeypatch):
    db.execute("""INSERT INTO fact_market_daily (symbol,trade_date,close,adj_close,data_source,updated_at)
                  VALUES ('sz.002714','2026-12-16',43.33,43.33,'sina_raw+sina_qfq','original')""")
    db.commit()
    (tmp_path / "sz.002714.parquet").touch()
    monkeypatch.setattr(
        v, "fetch_tx_realtime", lambda *_: {"whHKDCNY": {"price": 0.8557, "time_str": "20261217151500"}}
    )
    monkeypatch.setattr(quality, "fetch_history", Mock(side_effect=requests.HTTPError("HTTP 501")))
    with pytest.raises(requests.HTTPError):
        v.sync_market_daily(db, cfg, tmp_path)
    assert tuple(db.execute("SELECT close,adj_close,updated_at FROM fact_market_daily").fetchone()) == (
        43.33,
        43.33,
        "original",
    )
    status, error = db.execute("SELECT status,error_summary FROM meta_sync_log").fetchone()
    assert status == "failed" and "501" in error


def test_quote_and_intraday_isolation(db, cfg, tmp_path, monkeypatch):
    def ticks(session, codes):
        quotes = {
            code: dict(price=43.21, prev_close=43.33, pct_chg=-0.28, time_str="20261217151500")
            for code in codes
        }
        quotes["whHKDCNY"]["price"] = 0.855
        quotes[codes[-1]]["time_str"] = "20261216151500"
        return quotes

    monkeypatch.setattr(v, "fetch_tx_realtime", ticks)
    result = v.sync_market_intraday(db, tmp_path, cfg, force=True)
    tracked = len(cfg["benchmarks"]) + sum(e["entity_type"] == "stock" and quality.is_core(e) for e in cfg["entities"])
    assert result["status"] == "partial" and result["written"] == tracked - 1
    assert "stale" in result["rejected"]["sh600975"]
    assert not db.execute("SELECT 1 FROM fact_market_intraday WHERE symbol='sh.600975'").fetchone()
    assert db.execute("SELECT count(*) FROM fact_market_intraday").fetchone()[0] == tracked - 1
    with pytest.raises(ValueError, match="inconsistent"):
        quality.validate_quote(
            "sz002714", dict(price=43.21, prev_close=43.33, pct_chg=5, time_str="20261217151500"), NOW
        )
    with pytest.raises(ValueError, match="FX"):
        quality.validate_quote("whHKDCNY", dict(price=855, time_str="20261217151500"), NOW)


def test_zero_endpoint_and_invalid_rank_do_not_displace_valid_values(db):
    v.start_sync_log(db, "sample", "heat_daily", "replay")
    obs = "2026-12-16"

    def insert(records, digest):
        return v.insert_heat_records(db, records, "sample", digest, NOW.isoformat())

    rows = [
        dict(entity_id=e, source="douyin_idx", metric="hot_index", obs_date=obs, value=222)
        for e in ("002714.SZ", "SECTOR_HOG")
    ]
    assert insert(rows, "v1") == (2, 0)
    assert insert([dict(row, value=0) for row in rows], "v2") == (0, 2)
    assert db.execute("SELECT sum(value) FROM fact_heat_daily WHERE is_latest").fetchone()[0] == 444
    # Already persisted legacy endpoint, no replacement values available.
    db.execute("UPDATE fact_heat_daily SET value=0 WHERE is_latest")
    assert v.quarantine_unsettled_heat(db) == 2
    assert db.execute("SELECT count(*) FROM fact_heat_daily WHERE is_latest").fetchone()[0] == 0
    assert insert([dict(rows[0], value=290)], "corrected") == (1, 0)
    assert insert([dict(rows[0], obs_date="2026-12-17")], "future") == (0, 1)
    assert insert([dict(rows[0], value=-20)], "negative") == (0, 1)
    rank = dict(rows[0], source="em_rank", metric="rank", value=6000)
    assert insert([rank, dict(rank, metric="pool_size", value=5582)], "wrong-pool") == (0, 2)
    z = pd.DataFrame({"xhs": [None], "douyin": [None], "em": [1.0]}, dtype=float)
    assert pd.isna(v.combine_442(z, {})["composite_score"].iloc[0])


def test_scheduled_partial_is_non_publishable(db, cfg, tmp_path, monkeypatch):
    monkeypatch.setattr(v, "get_tikhub_balance", Mock(side_effect=AssertionError("unexpected paid service")))
    monkeypatch.setattr(v, "fetch_em_rank", lambda sess, ent: ({}, []))
    monkeypatch.setattr(v.time, "sleep", lambda _: None)
    monkeypatch.setattr(v, "sync_market_daily", Mock(side_effect=requests.HTTPError("HTTP 501")))
    result = v.sync_heat_all(db, tmp_path, cfg, None, None, skip_xhs=True, skip_douyin=True)
    assert result["status"] == "partial" and result["paid_requests"] == 0
    assert "501" in str(result["errors"])
    assert (
        db.execute("SELECT status FROM meta_sync_log WHERE job_type='heat_daily'").fetchone()[0] == "partial"
    )
