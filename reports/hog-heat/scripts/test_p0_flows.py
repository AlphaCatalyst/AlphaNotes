"""Offline unit tests covering P0-1, P0-2, and P0-3 upgrades.

All tests run 100% offline with zero network / zero paid API calls.
"""

from __future__ import annotations

import datetime as dt
import json
import sys
import urllib.parse
from pathlib import Path

import pytest

SCRIPT_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPT_DIR))

import hog_flows
import hog_macro
import market_quality as quality
import pig_heat_v2 as v
import replay


@pytest.fixture(scope="module")
def cfg():
    return json.loads(v.DEFAULT_CONFIG_PATH.read_bytes())


# ─────────────────────────────────────────────────────────────────────────────
# P0-1: Latest valid composite day, partial surges, universe HK rs_20d_basket
# ─────────────────────────────────────────────────────────────────────────────


def test_p0_1_partial_latest_not_stuck_and_partial_surge_surfaced(tmp_path, cfg):
    """If Douyin lags on T-3..T-1 (mask=5), latest must stay on T-1 and T-2 +2.7σ surge must surface."""
    snap = json.loads((v.DEFAULT_EXPORT_DIR / "heat-v2.json").read_bytes())
    fixture = json.loads(replay.FREE_FIXTURE.read_bytes())
    end = replay.fixture_end(fixture)
    conn = v.open_db(tmp_path / "db" / "pig_heat.sqlite3")
    try:
        replay.seed_from_snapshot(conn, cfg, snap, fixture, until=end)
        # Drop Douyin on the last 3 observation days for Muyuan (002714.SZ) and spike XHS + EM on T-1
        end_dt = dt.date.fromisoformat(end)
        d_t0 = end_dt.isoformat()
        d_t1 = (end_dt - dt.timedelta(days=1)).isoformat()
        d_t2 = (end_dt - dt.timedelta(days=2)).isoformat()
        with conn:
            conn.execute(
                "DELETE FROM fact_heat_daily WHERE entity_id='002714.SZ' AND source='douyin_idx' AND obs_date IN (?,?,?)",
                (d_t2, d_t1, d_t0),
            )
            # Spike XHS & EM on d_t1 to force a strong partial-coverage surge (>= +1.6σ)
            conn.execute(
                "UPDATE fact_heat_daily SET value = value * 8.0 WHERE entity_id='002714.SZ' AND source='xhs_pgy' AND metric='search_score' AND obs_date=?",
                (d_t1,),
            )
            conn.execute(
                "UPDATE fact_heat_daily SET value = 1.0 WHERE entity_id='002714.SZ' AND source='em_rank' AND metric='rank' AND obs_date=?",
                (d_t1,),
            )

        v.recompute_all_composites(conn, cfg)

        # Now simulate Douyin arriving LATE on d_t0 after first release was already frozen!
        v.start_sync_log(conn, "late-dy", "test", "douyin_idx")
        with conn:
            conn.execute(
                """INSERT INTO fact_heat_daily
                   (entity_id, source, metric, obs_date, value, quality_flag, schema_tag,
                    fetched_at, available_at, is_first_seen, is_latest, run_id, raw_sha256)
                   VALUES ('002714.SZ', 'douyin_idx', 'hot_index', ?, 950000.0, 'ok', 'v2', ?, ?, 1, 1, 'late-dy', 'late-dy-sha')""",
                (d_t0, v.iso_now(), v.iso_now()),
            )
        # Recompute composites again: fact_heat_first_release MUST stay frozen (no lookahead),
        # while fact_heat_composite reflects the revised value!
        v.recompute_all_composites(conn, cfg)

        v.export_static_v2(
            conn,
            cfg,
            tmp_path / "export",
            macro_builder=lambda *_: replay.load_macro_fixture(),
            flows_builder=None,
        )
    finally:
        conn.close()

    data = json.loads((tmp_path / "export" / "heat-v2.json").read_bytes())
    muyuan = next(e for e in data["entities"] if e["entity_id"] == "002714.SZ")
    lat = muyuan["latest"]

    # 1. Card is NOT stuck on d_t3; it shows the newest valid composite date d_t0!
    assert lat["heat_date"] == d_t0
    assert lat["is_partial_latest"] is True
    assert lat["latest_mask"] == 5  # XHS (1) + EM (4), missing Douyin (2)
    assert lat["latest_missing_sources"] == ["抖音"]
    assert "2/3 源" in muyuan["coverage_badge"] and "抖音" in muyuan["coverage_badge"]
    assert lat["latest_full_date"] is not None and lat["latest_full_date"] < d_t2

    # 2. First release was NOT overwritten by late Douyin; revision is disclosed separately!
    assert lat["h_revised_latest"] is not None
    assert lat["revised_mask_latest"] == 7
    assert lat["h_revised_latest"] != lat["h_sigma"]

    # 3. Full-mask peaks stay pure, while the d_t1 partial surge is explicitly surfaced!
    assert all(p["mask"] == 7 for p in muyuan["peaks"])
    partial_dates = {p["obs_date"]: p for p in muyuan["partial_peaks"]}
    assert d_t1 in partial_dates
    assert partial_dates[d_t1]["missing_sources"] == ["抖音"]
    assert partial_dates[d_t1]["h_sigma"] >= 1.6


def test_p0_1_universe_hk_dekang_rs_20d_basket_matches_entity(tmp_path, cfg):
    """02419.HK in the 33-stock universe table must compute the exact same rs_20d_basket as entities."""
    data = replay.replay_export(tmp_path, cfg)
    ent_dk = next(e for e in data["entities"] if e["entity_id"] == "02419.HK")
    univ_dk = next(u for u in data["universe"] if u["entity_id"] == "02419.HK")
    assert ent_dk["latest"]["rs_20d_basket"] is not None
    assert univ_dk["rs_20d_basket"] is not None
    assert abs(univ_dk["rs_20d_basket"] - ent_dk["latest"]["rs_20d_basket"]) < 1e-5

    # Auto data summary & auto events replace stale static manual notes/events
    assert data["meta"]["research_note_status"]["is_static_manual"] is False
    assert data["meta"]["research_note_status"]["as_of"] == data["meta"]["market_date"]
    assert data["meta"]["research_note"]["is_auto_summary"] is True
    assert data["meta"]["events_status"]["is_static_manual"] is False
    assert data["meta"]["events_status"]["source"] in ("cninfo_auto", "macro_auto")


# ─────────────────────────────────────────────────────────────────────────────
# P0-2: Monthly sales derived metrics & strict cost gate + futures spreads
# ─────────────────────────────────────────────────────────────────────────────


def test_p0_2_enrich_monthly_sales_math_and_strict_cost_gate():
    spot_rows = (
        [{"date": f"2026-10-{d:02d}", "price": 12.0} for d in range(1, 21)]
        + [{"date": f"2026-11-{d:02d}", "price": 10.5} for d in range(1, 21)]
        + [{"date": f"2026-09-{d:02d}", "price": 13.0} for d in range(1, 10)]  # < 15 days -> must be None!
    )
    sales = [
        {"month": "2025-11", "heads_wan": 600.0, "revenue_yi": 110.0, "price_kg": 15.0, "scope": "商品猪"},
        {"month": "2026-09", "heads_wan": 500.0, "revenue_yi": 80.0, "price_kg": 13.33, "scope": "商品猪"},
        {"month": "2026-10", "heads_wan": 650.0, "revenue_yi": 101.4, "price_kg": 13.0, "scope": "商品猪"},
        {"month": "2026-11", "heads_wan": 715.0, "revenue_yi": 105.0, "price_kg": 12.0, "scope": "商品猪"},
    ]
    fund_fresh = {"weight_kg": 120.0}
    val_fresh = {"cost_latest_kg": 11.4, "cost_month": "2026-11", "cost_stale": False}
    out = v.enrich_monthly_sales(sales, fund_fresh, val_fresh, spot_rows)
    by_m = {r["month"]: r for r in out}

    # Exact implied weight: 101.4e8 / (13.0 * 650e4) = 120.0 kg
    assert by_m["2026-10"]["implied_weight_kg"] == pytest.approx(120.0, abs=0.1)
    assert by_m["2026-10"]["implied_weight_caveat"] is None
    # MoM & YoY
    assert by_m["2026-11"]["heads_mom_pct"] == pytest.approx(10.0, abs=0.1)
    assert by_m["2026-11"]["heads_yoy_pct"] == pytest.approx((715.0 / 600.0 - 1) * 100, abs=0.1)
    # 2026-09 has no 2026-08 row -> MoM must be None (never diff across gap!)
    assert by_m["2026-09"]["heads_mom_pct"] is None
    # Spot spread: >= 15 days for 2026-11 (10.5), < 15 days for 2026-09 (must be None)
    assert by_m["2026-11"]["spot_month_avg_kg"] == 10.5
    assert by_m["2026-11"]["spread_vs_spot_kg"] == pytest.approx(1.5, abs=0.01)
    assert by_m["2026-09"]["spot_month_avg_kg"] is None
    assert by_m["2026-09"]["spread_vs_spot_kg"] is None

    # Head profit: computed for 2026-11 (near cost_month=2026-11), NOT for 2025-11 (>95 days away!)
    imp_w_nov = by_m["2026-11"]["implied_weight_kg"]
    assert by_m["2026-11"]["est_head_profit_yuan"] == pytest.approx((12.0 - 11.4) * imp_w_nov, abs=1.0)
    assert by_m["2025-11"]["est_head_profit_yuan"] is None

    # STRICT COST GATE: stale cost or missing cost MUST return None for ALL months!
    val_stale = {"cost_latest_kg": 12.1, "cost_month": None, "cost_stale": True, "cost_target_2027_kg": 11.5}
    out_stale = v.enrich_monthly_sales(sales, fund_fresh, val_stale, spot_rows)
    assert all(r["est_head_profit_yuan"] is None for r in out_stale)
    assert "缺近期有效完全成本" in out_stale[-1]["est_head_profit_note"]

    # Non-commercial scope carries caveat
    non_comm = [{"month": "2026-11", "heads_wan": 100.0, "revenue_yi": 18.0, "price_kg": 12.5, "scope": "生猪合计"}]
    out_nc = v.enrich_monthly_sales(non_comm, fund_fresh, val_stale, spot_rows)
    assert out_nc[0]["implied_weight_kg"] == pytest.approx(144.0, abs=0.1)
    assert out_nc[0]["implied_weight_caveat"] is not None


def test_p0_2_futures_basis_and_calendar_spread_validation():
    spot = [{"date": f"2026-12-{d:02d}", "price": 10.0 + d * 0.1} for d in range(1, 20)]
    main = [{"date": f"2026-12-{d:02d}", "close": 9000 + d * 50} for d in range(2, 21)]
    near = [{"date": f"2026-12-{d:02d}", "close": 9100 + d * 40, "close_kg": round((9100 + d * 40) / 1000, 3)} for d in range(2, 21)]
    basis = hog_macro.build_basis_series(spot, main, near)
    # Exact common dates only: 12-02 .. 12-19 (18 days)
    assert len(basis) == 18
    assert basis[0]["date"] == "2026-12-02" and basis[-1]["date"] == "2026-12-19"
    for r in basis:
        assert r["basis_kg"] == pytest.approx(r["spot_kg"] - r["main_kg"], abs=1e-3)
        assert r["basis_near_kg"] == pytest.approx(r["spot_kg"] - r["near_kg"], abs=1e-3)

    # Calendar spread prefers LH2709 - LH2703 over expiring illiquid LH2701
    bars_by_sym = {}
    dates = [f"2026-12-{d:02d}" for d in range(1, 16)]
    for sym, px in (("LH2701", 9200), ("LH2703", 8600), ("LH2705", 10200), ("LH2709", 12800)):
        bars_by_sym[sym] = [{"date": d, "close": px} for d in dates]
    curve = [
        {"contract": "LH2701", "delivery_month": "2027-01", "open_interest": 150, "close": 9200, "date": "2026-12-15"},
        {"contract": "LH2703", "delivery_month": "2027-03", "open_interest": 52000, "close": 8600, "date": "2026-12-15"},
        {"contract": "LH2705", "delivery_month": "2027-05", "open_interest": 22000, "close": 10200, "date": "2026-12-15"},
        {"contract": "LH2709", "delivery_month": "2027-09", "open_interest": 15000, "close": 12800, "date": "2026-12-15"},
    ]
    sp = hog_macro.build_calendar_spread(curve, bars_by_sym)
    assert sp is not None
    assert sp["spread_pair"]["near"] == "LH2703"
    assert sp["spread_pair"]["far"] == "LH2709"
    assert sp["spread_pair"]["latest_spread_kg"] == pytest.approx(4.2, abs=1e-3)
    assert len(sp["calendar_spread"]) == 15


# ─────────────────────────────────────────────────────────────────────────────
# P0-3: Free public capital flows (hog_flows.py) + unit/dual-channel guards
# ─────────────────────────────────────────────────────────────────────────────


def _mk_tx_payload(sym: str, rows: list[list]) -> bytes:
    return json.dumps({"code": 0, "data": {sym: {"day": rows}}}).encode("utf-8")


def test_p0_3_tencent_vwap_unit_guard_rejects_corrupted_units():
    # Valid A-share rows: close=41.8, low=41.2, high=42.0, vol=10000 hands (=1e6 shares), amt=4180 万元 -> vwap=41.8
    valid_rows = [
        [f"2026-12-{d:02d}", "41.5", "41.8", "42.0", "41.2", "10000.0", {}, "0.75", "4180.0", "0", "0"]
        for d in range(10, 18)
    ]
    ok_bars = hog_flows.fetch_tencent_daily_turnover(
        "sz002714", http_get=lambda _u: _mk_tx_payload("sz002714", valid_rows)
    )
    assert len(ok_bars) == 8 and ok_bars[-1]["turnover_pct"] == 0.75

    # Corrupted 10x unit shift (e.g. 元 instead of 万元) -> MUST raise FlowsFetchError, never emit garbage!
    bad_rows = [
        [f"2026-12-{d:02d}", "41.5", "41.8", "42.0", "41.2", "10000.0", {}, "0.75", "41800.0", "0", "0"]
        for d in range(10, 18)
    ]
    with pytest.raises(hog_flows.FlowsFetchError, match="VWAP unit check failed"):
        hog_flows.fetch_tencent_daily_turnover(
            "sz002714", http_get=lambda _u: _mk_tx_payload("sz002714", bad_rows)
        )


def test_p0_3_southbound_strict_dual_channel_prevents_half_channel_cliff():
    """Dates missing either A00003 (SH) or A00004 (SZ) MUST be dropped instead of causing a 50% cliff."""
    payload = {
        "success": True,
        "result": {
            "data": [
                # Complete date 2026-12-30: SH 21.8% + SZ 12.0% = 33.8%
                {"SECURITY_CODE": "02419", "HOLD_DATE": "2026-12-30 00:00:00", "PARTICIPANT_CODE": "A00003",
                 "HOLD_NUM": 34600000, "HOLD_SHARES_RATIO": 21.8, "HOLD_MARKET_CAP": 1650000000, "CLOSE_PRICE": 47.8},
                {"SECURITY_CODE": "02419", "HOLD_DATE": "2026-12-30 00:00:00", "PARTICIPANT_CODE": "A00004",
                 "HOLD_NUM": 19060000, "HOLD_SHARES_RATIO": 12.0, "HOLD_MARKET_CAP": 910000000, "CLOSE_PRICE": 47.8},
                # Incomplete date 2026-12-29: ONLY SH present (SZ missing!) -> MUST be dropped!
                {"SECURITY_CODE": "02419", "HOLD_DATE": "2026-12-29 00:00:00", "PARTICIPANT_CODE": "A00003",
                 "HOLD_NUM": 34500000, "HOLD_SHARES_RATIO": 21.7, "HOLD_MARKET_CAP": 1640000000, "CLOSE_PRICE": 47.5},
                # Complete date 2026-12-28: SH 21.5% + SZ 11.9% = 33.4%
                {"SECURITY_CODE": "02419", "HOLD_DATE": "2026-12-28 00:00:00", "PARTICIPANT_CODE": "A00003",
                 "HOLD_NUM": 34100000, "HOLD_SHARES_RATIO": 21.5, "HOLD_MARKET_CAP": 1600000000, "CLOSE_PRICE": 47.0},
                {"SECURITY_CODE": "02419", "HOLD_DATE": "2026-12-28 00:00:00", "PARTICIPANT_CODE": "A00004",
                 "HOLD_NUM": 18900000, "HOLD_SHARES_RATIO": 11.9, "HOLD_MARKET_CAP": 890000000, "CLOSE_PRICE": 47.0},
            ]
        },
    }
    res = hog_flows.fetch_hk_southbound_holdings(
        "02419", hkd_cny=0.90, http_get=lambda _u: json.dumps(payload).encode("utf-8")
    )
    assert res["status"] == "ok"
    assert res["dropped_incomplete_dates"] == 1
    assert [r["date"] for r in res["series"]] == ["2026-12-28", "2026-12-30"]
    assert res["latest"]["hold_ratio_pct"] == pytest.approx(33.8, abs=1e-2)
    assert res["latest"]["chg_ratio_1d_pp"] == pytest.approx(0.4, abs=1e-2)
    assert res["latest"]["hold_mcap_cny_yi"] == pytest.approx(res["latest"]["hold_mcap_hkd_yi"] * 0.90, abs=0.01)


def test_p0_3_margin_eligibility_vs_consistency_and_full_flows_orchestrator(tmp_path):
    """End-to-end offline build_flows verifying crowding, HK FX, margin eligibility & aggregation."""
    dates = [f"2026-12-{d:02d}" for d in range(1, 22)]

    def fake_http(url: str) -> bytes:
        parsed = urllib.parse.urlparse(url)
        qs = urllib.parse.parse_qs(parsed.query)
        if "proxy.finance.qq.com" in parsed.netloc:
            sym = qs["param"][0].split(",")[0]
            if sym == "sh000001":
                rows = [[d, "3500", "3550", "3560", "3490", "4e8", {}, "0.9", "60000000", "0", "0"] for d in dates]
            elif sym == "sz399001":
                rows = [[d, "10000", "10100", "10200", "9950", "5e8", {}, "2.1", "70000000", "0", "0"] for d in dates]
            elif sym == "hk02419":
                # 500,000 shares @ ~47.5 HKD = 2375 万港元
                rows = [[d, "47.0", "47.5", "48.0", "46.5", "500000", {}, "0.31", "2375.0", "0", "0"] for d in dates]
            else:
                # 200,000 hands (=20e6 shares) @ ~40.0 CNY = 80000 万元 = 8.0 亿元
                rows = [[d, "39.5", "40.0", "40.8", "39.2", "200000", {}, "1.25", "80000.0", "0", "0"] for d in dates]
            return _mk_tx_payload(sym, rows)

        rep = qs["reportName"][0]
        flt = qs["filter"][0]
        if rep == "RPTA_WEB_RZRQ_GGMX":
            if 'SCODE="001201"' in flt:
                return json.dumps({"success": False, "code": 9201, "message": "返回数据为空"}).encode("utf-8")
            scode = flt.split('"')[1]
            # Deliberately give 002714 one extra newer day (T) vs 300498 (T-1) to verify common-date agg!
            d_list = dates if scode == "002714" else dates[:-1]
            data_rows = [
                {
                    "DATE": f"{d} 00:00:00",
                    "SCODE": scode,
                    "SECNAME": scode,
                    "RZYE": 20e8,
                    "RZMRE": 1.5e8,
                    "RZCHE": 1.0e8,
                    "RZJME": 0.5e8,
                    "RQYE": 0.1e8,
                    "RZRQYE": 20.1e8,
                    "RZYEZB": 2.5,
                }
                for d in reversed(d_list)
            ]
            return json.dumps({"success": True, "code": 0, "result": {"data": data_rows}}).encode("utf-8")

        if rep == "RPT_MUTUAL_HOLD_DET":
            rows = []
            for d in reversed(dates):
                rows.append({"SECURITY_CODE": "02419", "HOLD_DATE": f"{d} 00:00:00", "PARTICIPANT_CODE": "A00003",
                             "HOLD_NUM": 34000000, "HOLD_SHARES_RATIO": 21.5, "HOLD_MARKET_CAP": 16e8, "CLOSE_PRICE": 47.5})
                rows.append({"SECURITY_CODE": "02419", "HOLD_DATE": f"{d} 00:00:00", "PARTICIPANT_CODE": "A00004",
                             "HOLD_NUM": 19000000, "HOLD_SHARES_RATIO": 12.0, "HOLD_MARKET_CAP": 9e8, "CLOSE_PRICE": 47.5})
            return json.dumps({"success": True, "code": 0, "result": {"data": rows}}).encode("utf-8")

        raise AssertionError(f"Unexpected URL: {url}")

    core_stocks = [
        {"ts_code": "002714.SZ", "name": "牧原股份"},
        {"ts_code": "300498.SZ", "name": "温氏股份"},
        {"ts_code": "001201.SZ", "name": "东瑞股份"},
        {"ts_code": "02419.HK", "name": "德康农牧"},
    ]
    out = hog_flows.build_flows(
        core_stocks=core_stocks,
        basket_codes=["002714.SZ", "001201.SZ"],
        universe_a_codes=["002714.SZ", "300498.SZ", "001201.SZ"],
        hkd_cny=0.90,
        cache_dir=tmp_path / "cache",
        http_get=fake_http,
    )
    assert quality.validate_flows(out) == []
    # Crowding: all_a = 6000 + 7000 = 13000 亿; basket (2 stocks * 8 亿 = 16 亿) -> 16/13000 * 100 = 0.1231%
    cl = out["crowding"]["latest"]
    assert cl["all_a_yi"] == pytest.approx(13000.0, abs=0.1)
    assert cl["basket_yi"] == pytest.approx(16.0, abs=0.01)
    assert cl["basket_pct"] == pytest.approx(16.0 / 13000.0 * 100.0, abs=1e-3)
    # HK FX conversion: 2375 万港元 = 0.2375 亿港元 -> * 0.90 = 0.2138 亿元 RMB
    dk = out["core_turnover"]["02419.HK"]["latest"]
    assert dk["amount_hkd_yi"] == pytest.approx(0.2375, abs=1e-4)
    assert dk["amount_cny_yi"] == pytest.approx(0.2375 * 0.90, abs=1e-4)
    # Margin: 001201 is not_eligible; agg ends on T-1 (2026-12-20, common date of 002714 & 300498)
    assert out["margin"]["by_stock"]["001201.SZ"]["status"] == "not_eligible"
    assert out["margin"]["aggregate"]["latest"]["date"] == "2026-12-20"
    assert out["margin"]["aggregate"]["latest"]["rzye_yi"] == pytest.approx(40.0, abs=0.01)
    # Southbound OK
    assert out["southbound"]["latest"]["hold_ratio_pct"] == pytest.approx(33.5, abs=1e-2)


def test_p0_3_flows_failure_drops_only_flows_never_blocks_export(tmp_path, cfg):
    def broken_flows(*_a, **_k):
        raise RuntimeError("upstream flows timeout")

    data = replay.replay_export(tmp_path, cfg, flows_builder=broken_flows)
    assert data["flows"] is None
    assert "upstream flows timeout" in data["meta"]["flows_error"]
    assert data["entities"][0]["latest"]["score"] is not None
