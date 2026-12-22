#!/usr/bin/env python3
"""Counter-example unit tests for Pig-Heat V2 Composite Engine & SQLite WAL Store."""

from __future__ import annotations

import json
import sqlite3
import tempfile
from pathlib import Path
from unittest.mock import Mock, patch

import numpy as np
import pandas as pd

import pig_heat_v2 as v2


def test_1_weekend_stratification_no_false_crash() -> None:
    """8 weeks of weekday=100, weekend=15: a weekend=15 must score ~0 sigma (~50), NOT a crash."""
    dates = pd.date_range("2026-08-03", periods=70, freq="D")
    is_td = pd.Series([d.weekday() < 5 for d in dates], index=dates.strftime("%Y-%m-%d"))
    raw = pd.Series([100.0 if td else 15.0 for td in is_td], index=is_td.index)
    z = v2.compute_stratified_robust_z(np.log(raw), is_td)
    # Check last Saturday (still 15) and last Friday (still 100)
    last_sat = z[~is_td].iloc[-1]
    last_fri = z[is_td].iloc[-1]
    assert abs(last_sat) < 0.05, f"Expected weekend z ~ 0, got {last_sat}"
    assert abs(last_fri) < 0.05, f"Expected weekday z ~ 0, got {last_fri}"
    # Now inject a genuine weekend surge (15 -> 60): must be strongly positive
    raw_surge = raw.copy()
    raw_surge.iloc[-1] = 60.0  # Sunday
    z_surge = v2.compute_stratified_robust_z(np.log(raw_surge), is_td)
    assert z_surge.iloc[-1] > 2.0, f"Expected genuine weekend surge > +2 sigma, got {z_surge.iloc[-1]}"
    print("PASS test_1_weekend_stratification_no_false_crash")


def test_2_em_rank_monotonicity_and_hk_cross_pool() -> None:
    """Better rank (smaller number) must strictly yield higher z; HK pool=2814 aligns by pct rank."""
    dates = pd.date_range("2026-09-01", periods=65, freq="D").strftime("%Y-%m-%d")
    is_td = pd.Series([True] * 65, index=dates)
    base_ranks = [110 + (i % 8) * 10 for i in range(64)]  # 110..180 repeating

    z_out = {}
    for today_rank in (90, 140, 190):
        ranks = pd.Series(base_ranks + [today_rank], index=dates, dtype=float)
        y = -np.log(ranks / 5660.0)
        z_out[today_rank] = float(v2.compute_stratified_robust_z(y, is_td).iloc[-1])
    assert z_out[90] > z_out[140] > z_out[190], f"Monotonicity violated: {z_out}"

    # Verify HK pool normalization invariance for time-series z
    y_hk = -np.log(pd.Series(base_ranks + [90], index=dates, dtype=float) / 2814.0)
    z_hk = float(v2.compute_stratified_robust_z(y_hk, is_td).iloc[-1])
    assert abs(z_hk - z_out[90]) < 1e-9, f"Pool scaling broke z invariance: {z_hk} vs {z_out[90]}"
    print("PASS test_2_em_rank_monotonicity_and_hk_cross_pool")


def test_3_dekang_sparse_xhs_protection() -> None:
    """Dekang has >50% zero noteNum & userNum; sparse fallback must produce finite positive level."""
    idx = pd.Index([f"2026-10-{d:02d}" for d in range(1, 31)])
    s_score = pd.Series([13.0 + (i % 5) for i in range(30)], index=idx)
    u_num = pd.Series([0.0] * 22 + [5.0] * 8, index=idx)  # 73% zeros
    e_num = pd.Series([0.0] * 25 + [10.0] * 5, index=idx)  # 83% zeros
    lvl, mode = v2.compute_xhs_level(s_score, u_num, e_num, mode="auto")
    assert mode == "sparse", f"Expected sparse mode, got {mode}"
    assert lvl.notna().all() and (lvl > 0).all(), "Sparse XHS level produced NaN or non-positive"
    print("PASS test_3_dekang_sparse_xhs_protection")


def test_4_missing_douyin_variance_correction_and_badge() -> None:
    """Dongrui (missing Douyin) must keep unit-scale variance under null & emit explicit 2/3 badge."""
    rng = np.random.default_rng(42)
    n = 400
    cov_mat = np.array([[1.0, 0.3, 0.3], [0.3, 1.0, 0.3], [0.3, 0.3, 1.0]])
    samples = rng.multivariate_normal([0, 0, 0], cov_mat, size=n)
    idx = pd.Index([f"d{i}" for i in range(n)])

    z_full = pd.DataFrame(samples, index=idx, columns=["xhs", "douyin", "em"])
    c_full = v2.combine_442(z_full, {"xhs": 1, "douyin": 1, "em": 1}, R=cov_mat)

    z_dr = z_full.copy()
    z_dr["douyin"] = np.nan
    c_dr = v2.combine_442(z_dr, {"xhs": 1, "douyin": 0, "em": 1}, R=cov_mat)

    std_full = float(c_full["composite_h"].std())
    std_dr = float(c_dr["composite_h"].std())
    assert 0.85 <= std_full <= 1.15, f"Full 3-source H std out of unit range: {std_full}"
    assert 0.85 <= std_dr <= 1.15, f"2/3-source H std out of unit range: {std_dr}"
    assert (c_full["coverage_badge"] == "3/3 源").all()
    assert (c_dr["coverage_badge"] == "2/3 源 · 缺抖音").all()
    assert np.allclose(c_dr["source_coverage"], 0.60)
    print(f"PASS test_4_missing_douyin_variance_correction_and_badge (std_full={std_full:.3f}, std_dr={std_dr:.3f})")


def test_5_no_lookahead_and_quarantine_protection() -> None:
    """Future shock must never alter earlier z; empty late payload must be quarantined, not overwrite."""
    dates = pd.date_range("2026-08-01", periods=70, freq="D").strftime("%Y-%m-%d")
    is_td = pd.Series([True] * 70, index=dates)
    y1 = pd.Series(np.linspace(4.0, 4.5, 70), index=dates)
    y2 = y1.copy()
    y2.iloc[-1] = 12.0  # huge shock on last day
    z1 = v2.compute_stratified_robust_z(y1, is_td)
    z2 = v2.compute_stratified_robust_z(y2, is_td)
    assert np.allclose(z1.iloc[:-1].dropna(), z2.iloc[:-1].dropna()), "Lookahead leak detected!"

    # SQLite WAL append-only & quarantine test
    with tempfile.TemporaryDirectory() as tmp:
        conn = v2.open_db(Path(tmp) / "test.sqlite3")
        cfg = {
            "entities": [{
                "entity_id": "001201.SZ", "tier": 1, "display_order": 1, "entity_type": "stock",
                "name": "东瑞股份", "tagline": "test", "search_keyword": "东瑞股份",
                "source_mask": {"xhs": 1, "douyin": 0, "em": 1},
            }]
        }
        v2.sync_dim_entities(conn, cfg)
        v2.start_sync_log(conn, "r1", "heat_daily", "xhs_pgy")
        w1, q1 = v2.insert_heat_records(
            conn,
            [{"entity_id": "001201.SZ", "source": "xhs_pgy", "metric": "search_score", "obs_date": "2026-12-10", "value": 95.0}],
            "r1", "sha_good", "2026-12-11T09:15:00+08:00",
        )
        assert w1 == 1 and q1 == 0
        # Replay identical hash -> idempotent 0 writes
        w_dup, q_dup = v2.insert_heat_records(
            conn,
            [{"entity_id": "001201.SZ", "source": "xhs_pgy", "metric": "search_score", "obs_date": "2026-12-10", "value": 95.0}],
            "r1", "sha_good", "2026-12-11T09:16:00+08:00",
        )
        assert w_dup == 0 and q_dup == 0

        # Late empty payload -> MUST quarantine and keep 95.0 as is_latest=1
        v2.start_sync_log(conn, "r2", "heat_daily", "xhs_pgy")
        w2, q2 = v2.insert_heat_records(
            conn,
            [{"entity_id": "001201.SZ", "source": "xhs_pgy", "metric": "search_score", "obs_date": "2026-12-10", "value": None}],
            "r2", "sha_bad", "2026-12-12T09:15:00+08:00",
        )
        assert w2 == 0 and q2 == 1
        latest_val = conn.execute(
            "SELECT value FROM fact_heat_daily WHERE entity_id='001201.SZ' AND obs_date='2026-12-10' AND is_latest=1"
        ).fetchone()[0]
        assert latest_val == 95.0, f"Good value overwritten by empty payload: {latest_val}"
        conn.close()
    print("PASS test_5_no_lookahead_and_quarantine_protection")


def test_6_daily_volume_units_and_gaps() -> None:
    assert v2.tx_volume_shares("sz001201", "182180.000") == 18_218_000
    assert v2.tx_volume_shares("sh605296", "19268") == 1_926_800
    assert v2.tx_volume_shares("hk02419", "250300.000") == 250_300
    assert v2.tx_volume_shares("bj920970", "23470") == 2_347_000
    assert v2.tx_volume_shares("unknown", 123) is None
    assert v2.tx_volume_shares("sz001201", "1.001") is None
    assert v2.tx_volume_shares("sz001201", "1.23") == 123
    assert v2.volume_shares(29_640_078) == 29_640_078
    assert v2.volume_shares(0) == 0
    for bad in (None, "", "-", -1, np.nan, pd.NA, np.inf, 1.5):
        assert v2.volume_shares(bad) is None


def test_7_volume_backfill_and_export() -> None:
    cfg = json.loads(v2.DEFAULT_CONFIG_PATH.read_text())
    cfg["entities"] = [e for e in cfg["entities"] if e["entity_id"] in ("002714.SZ", "02419.HK", "SECTOR_HOG")]
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        path = root / "old.sqlite3"
        old = sqlite3.connect(path)
        old.executescript(v2.SCHEMA_SQL)
        old.execute("ALTER TABLE fact_market_daily DROP COLUMN volume_shares")
        old.executemany(
            """INSERT INTO fact_market_daily (symbol,trade_date,close,adj_close,data_source,updated_at)
               VALUES (?,?,10,20,'test','old')""",
            [(s, f"2026-12-{d}") for s in ("sz.002714", "hk.02419") for d in (11, 14, 15, 16)],
        )
        old.commit()
        old.close()
        v2.open_db(path).close()
        conn = v2.open_db(path)  # repeated migrations must be harmless
        session = Mock()
        rows = [["2026-12-11", 10, 10, 10, 10, "120"], ["2026-12-14", 10, 10, 10, 10, "0"],
                ["2026-12-15", 10, 10, 10, 10, ""], ["2026-12-17", 10, 10, 10, 10, "999"]]
        session.get.return_value.json.return_value = {"data": {
            "sz002714": {"qfqday": rows, "hfqday": rows}, "hk02419": {"day": rows},
        }}
        frames = {"sz.002714": v2.fetch_tx_daily_kline(session, "sz002714")}
        (root / "sz.002714.parquet").touch()
        bs = pd.DataFrame({"date": ["2026-12-11", "2026-12-14", "2026-12-16"], "volume": [12001, np.nan, 13079]})
        with patch.object(v2, "direct_session", return_value=session), patch.object(pd, "read_parquet", return_value=bs):
            assert v2.sync_stock_volumes(conn, cfg, root, frames) == 5
            assert v2.sync_stock_volumes(conn, cfg, root, frames) == 0
            # Sina reports shares, not lots. A subsequent fallback must not round or erase them.
            sina = pd.DataFrame({"trade_date": ["2026-12-14", "2026-12-11", "2026-12-16"],
                                 "volume_shares": [np.inf, 12137, -1]})
            assert v2.sync_stock_volumes(conn, cfg, None, {"sz.002714": sina}) == 1
            session.get.return_value.json.return_value["data"]["sz002714"]["day"] = rows
            assert v2.sync_stock_volumes(conn, cfg, None) == 0
            session.get.side_effect = v2.requests.Timeout()
            assert v2.sync_stock_volumes(conn, cfg, None) == 0
        assert conn.execute("SELECT COUNT(*) FROM fact_market_daily WHERE close=10 AND adj_close=20 AND updated_at='old'").fetchone()[0] == 8
        cal = pd.date_range("2026-12-11", "2026-12-16").strftime("%Y-%m-%d")
        series = {e["entity_id"]: v2.export_volumes(e["entity_type"], cal, dict(conn.execute(
            "SELECT trade_date,volume_shares FROM fact_market_daily WHERE symbol=?", (e["symbol"],))))
            for e in cfg["entities"]}
        assert series["002714.SZ"]["volume_shares"][-6:] == [12137, None, None, 0, None, 13079]
        assert series["02419.HK"]["volume_shares"][-6:] == [120, None, None, 0, None, None]
        assert "volume_shares" not in series["SECTOR_HOG"]
        # A successful migration/backfill cannot make an incomplete legacy DB publishable.
        with np.testing.assert_raises(ValueError):
            v2.export_static_v2(conn, cfg, root)
        assert not (root / "manifest.json").exists()
        conn.close()


if __name__ == "__main__":
    test_1_weekend_stratification_no_false_crash()
    test_2_em_rank_monotonicity_and_hk_cross_pool()
    test_3_dekang_sparse_xhs_protection()
    test_4_missing_douyin_variance_correction_and_badge()
    test_5_no_lookahead_and_quarantine_protection()
    test_6_daily_volume_units_and_gaps()
    test_7_volume_backfill_and_export()
    print("ALL 7 V2 TESTS PASSED!")
