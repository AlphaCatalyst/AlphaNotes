"""Offline unit tests covering P1-1, P1-2, P2-2, and operational fixes.

All tests run 100% offline with zero network / zero paid API calls.
"""

from __future__ import annotations

import datetime as dt
import json
import re
import sys
from pathlib import Path

import pytest

SCRIPT_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPT_DIR))

import hog_announcements
import hog_flows
import hog_macro
import market_quality as quality
import pig_heat_v2 as v
import replay


@pytest.fixture(scope="module")
def cfg():
    return json.loads(v.DEFAULT_CONFIG_PATH.read_bytes())


# ─────────────────────────────────────────────────────────────────────────────
# 1. Operational fix: direct no-proxy sessions across all free data collectors
# ─────────────────────────────────────────────────────────────────────────────


def test_direct_no_proxy_sessions():
    assert hog_flows.get_direct_session().trust_env is False
    assert hog_macro._get_direct_session().trust_env is False
    assert hog_announcements.get_direct_session().trust_env is False


# ─────────────────────────────────────────────────────────────────────────────
# 2. P1-1: Cycle-bottom survival safety margin & strict cost gate
# ─────────────────────────────────────────────────────────────────────────────


def test_compute_safety_metrics_cash_ratio_and_strict_cost_gate():
    # Case A: Valid non-stale cost, spot below cost -> computes exact conditional runway
    fund_ok = {
        "cash_yi": 100.0,
        "short_debt_yi": 200.0,
        "ocf_q_yi": 15.0,
        "ocf_period": "2026Q3单季",
        "run_rate_heads_wan": 6000.0,
        "weight_kg": 120.0,
        "cost_latest_kg": 12.0,
        "cash_basis": "含受限资金口径",
        "short_debt_basis": "短期有息负债",
    }
    res_ok = v.compute_safety_metrics(fund_ok, spot_latest_price=10.0, cost_stale=False)
    assert res_ok["cash_short_debt_ratio"] == pytest.approx(0.5, abs=1e-4)
    # Monthly burn = (12 - 10) * 120 * 6000e4 / 12 / 1e8 = 12.0 亿/月
    assert res_ok["stress_monthly_burn_yi"] == pytest.approx(12.0, abs=1e-4)
    # Runway = 100 / 12 = 8.3 months
    assert res_ok["stress_runway_months"] == pytest.approx(8.3, abs=0.1)
    assert "条件压力测试" in res_ok["stress_disclaimer"]

    # Case B: Stale cost -> MUST strictly withhold runway (never leak stale cost)
    res_stale = v.compute_safety_metrics(fund_ok, spot_latest_price=10.0, cost_stale=True)
    assert res_stale["stress_runway_months"] is None
    assert res_stale["stress_monthly_burn_yi"] is None

    # Case C: Missing cost -> MUST strictly withhold runway
    fund_no_cost = {**fund_ok, "cost_latest_kg": None}
    res_missing = v.compute_safety_metrics(fund_no_cost, spot_latest_price=10.0, cost_stale=False)
    assert res_missing["stress_runway_months"] is None

    # Case D: Spot >= valid cost -> positive operating margin, runway is None with clear status
    fund_low_cost = {**fund_ok, "cost_latest_kg": 11.0}
    res_pos = v.compute_safety_metrics(fund_low_cost, spot_latest_price=12.0, cost_stale=False)
    assert res_pos["stress_runway_months"] is None
    assert res_pos["stress_status"] == "cash_positive"

    # Case E: HK DeKang with unrestricted cash & 2026H1 lag note
    fund_hk = {
        "cash_yi": 50.98,
        "unrestricted_cash_yi": 46.23,
        "short_debt_yi": 27.26,
        "ocf_q_yi": -5.95,
        "ocf_period": "2026H1半年",
        "safety_lag_note": "港股半年报滞后A股1季",
        "run_rate_heads_wan": 1000.0,
        "cost_latest_kg": None,
    }
    res_hk = v.compute_safety_metrics(fund_hk, spot_latest_price=10.5, cost_stale=False)
    assert res_hk["cash_short_debt_ratio"] == pytest.approx(50.98 / 27.26, abs=0.01)
    assert res_hk["unrestricted_cash_short_debt_ratio"] == pytest.approx(46.23 / 27.26, abs=0.01)
    assert res_hk["ocf_period"] == "2026H1半年"
    assert res_hk["stress_runway_months"] is None


def test_config_safety_fields_and_wens_integrity(cfg):
    ent_by_id = {e["entity_id"]: e for e in cfg["entities"] if e.get("entity_type") == "stock"}

    # Wens keeps hog_revenue.share=None with reference_share=0.57
    wens_hr = ent_by_id["300498.SZ"]["hog_revenue"]
    assert wens_hr["share"] is None
    assert wens_hr["reference_share"] == pytest.approx(0.57, abs=1e-4)

    # Core 8 + 6 ext comparison stocks all carry verified cash_yi, short_debt_yi, ocf_q_yi
    ext6 = {"002157.SZ", "000048.SZ", "002124.SZ", "000876.SZ", "002100.SZ", "002567.SZ"}
    core8 = {e["entity_id"] for e in cfg["entities"] if e.get("entity_type") == "stock" and e.get("pool") == "core"}
    assert len(core8) == 8
    for eid in core8 | ext6:
        f = ent_by_id[eid]["fundamentals"]
        assert f.get("cash_yi") is not None and f["cash_yi"] > 0, eid
        assert f.get("short_debt_yi") is not None and f["short_debt_yi"] > 0, eid
        assert f.get("ocf_q_yi") is not None, eid
    for eid in ext6:
        e = ent_by_id[eid]
        f = e["fundamentals"]
        assert e.get("valuation_ext_compare") is True
        assert f.get("run_rate_heads_wan") is not None and f["run_rate_heads_wan"] > 0
        assert f.get("net_debt_yi") is not None
        assert f.get("cost_latest_kg") is None  # no unverified cost fabricated

    # Stale 2026-11-13 manual events are cleaned
    assert cfg["events"] == []


# ─────────────────────────────────────────────────────────────────────────────
# 3. P1-2: 2021+ MOA sow history (+10m lag), DCE feed proxy, NDRC hog-to-grain
# ─────────────────────────────────────────────────────────────────────────────


def test_sow_history_from_repo_csv_and_10m_shift():
    out = hog_macro.build_sow_history(
        inp={},
        sow_recent=[
            {
                "month": "2026-09",
                "value_wan": 3992.0,
                "kind": "official",
                "published_at": "2026-10-21",
                "source": "农业农村部官方全国能繁母猪存栏",
            },
            {
                "month": "2026-11",
                "value_wan": 3956.0,
                "kind": "estimate",
                "published_at": "2026-12-10",
                "source": "上海钢联综合养殖场样本月环比锚定推算",
            },
        ],
        asof=dt.date(2026, 12, 31),
    )
    hist = out["points"]
    meta = out["meta"]
    assert len(hist) >= 50
    assert hist[0]["month"].startswith("2021-")
    assert meta["normal_baseline_wan"] == 3900.0
    assert meta["lag_months"] == 10

    by_m = {r["month"]: r for r in hist}
    # Check exact +10 month shift arithmetic across year boundaries (post-2024 MOA is quarterly + monthly estimates)
    assert by_m["2025-12"]["shifted_month_10m"] == "2026-10"
    assert by_m["2026-03"]["shifted_month_10m"] == "2027-01"
    assert by_m["2026-11"]["shifted_month_10m"] == "2027-09"
    assert by_m["2026-09"]["yoy_pct"] is not None


def test_build_feed_corn_meal_and_degradation(tmp_path):
    cache = hog_macro.Cache(tmp_path / "cache")

    def fake_get(url: str, headers: dict) -> str:
        if "symbol=C0" in url:
            rows = [
                {"d": f"2026-06-{d:02d}", "o": "2100", "h": "2140", "l": "2090", "c": str(2100 + d), "v": "10000"}
                for d in range(1, 26)
            ]
            return f"var _C0=({json.dumps(rows)});"
        if "symbol=M0" in url:
            rows = [
                {"d": f"2026-06-{d:02d}", "o": "2900", "h": "2950", "l": "2880", "c": str(2900 + d), "v": "20000"}
                for d in range(1, 26)
            ]
            return f"var _M0=({json.dumps(rows)});"
        raise RuntimeError("unexpected url")

    res = hog_macro.build_feed(dt.date(2026, 6, 30), cache, http_get=fake_get)
    feed = res["feed"]
    assert feed["status"] == "ok"
    assert len(feed["corn"]["series"]) == 25
    assert len(feed["meal"]["series"]) == 25
    assert feed["corn"]["latest_close"] == 2125.0
    assert feed["meal"]["latest_close"] == 2925.0
    assert "代理" in feed["basis_note"]

    # Network failure without cache degrades cleanly without fabricating data
    empty_cache = hog_macro.Cache(tmp_path / "empty")

    def broken_get(url: str, headers: dict) -> str:
        raise RuntimeError("network down")

    deg = hog_macro.build_feed(dt.date(2026, 6, 30), empty_cache, http_get=broken_get)["feed"]
    assert deg["status"] == "unavailable"
    assert deg["corn"]["series"] == [] and deg["meal"]["series"] == []


def test_ndrc_hog_grain_parser_math_check_and_graceful_degradation(tmp_path):
    html_4col = """
    <table>
      <tr><th>日期</th><th>全国生猪价格（元/公斤）</th><th>玉米价格（元/公斤）</th><th>猪粮比价</th></tr>
      <tr><td>2026年12月23日</td><td>9.90</td><td>2.36</td><td>4.19</td></tr>
    </table>
    """
    parsed = hog_macro.parse_ndrc_article_row(
        article_id="art-1",
        title="2026年12月23日全国生猪出场价格及主要批发市场玉米价格",
        pub_date="2026-12-30",
        html_content=html_4col,
    )
    assert parsed is not None
    assert parsed["hog_price_kg"] == pytest.approx(9.90)
    assert parsed["corn_price_kg"] == pytest.approx(2.36)
    assert parsed["ratio"] == pytest.approx(4.19)
    assert parsed["date"] == "2026-12-23"

    # Math inconsistency (>0.08 gap between hog/corn and reported ratio) MUST be rejected!
    bad_html = html_4col.replace("<td>4.19</td>", "<td>6.50</td>")
    assert (
        hog_macro.parse_ndrc_article_row(
            "art-bad",
            "2026年12月23日全国生猪出场价格及主要批发市场玉米价格",
            "2026-12-30",
            bad_html,
        )
        is None
    )

    # Full build_hog_grain via mocked JSON API
    cache = hog_macro.Cache(tmp_path / "ndrc")

    def fake_ndrc_get(url: str, headers: dict) -> bytes:
        if "artPageByColumn" in url:
            return json.dumps({
                "code": 200,
                "data": [
                    {
                        "articleId": "art-1",
                        "articleTitle": "2026年12月23日全国生猪出场价格及主要批发市场玉米价格",
                        "publishTime": "2026-12-30 15:00:00",
                    }
                ],
            }).encode("utf-8")
        if "/article/art-1" in url:
            return json.dumps({"code": 200, "data": {"articleContent": html_4col}}).encode("utf-8")
        raise RuntimeError("unexpected")

    hg = hog_macro.build_hog_grain(dt.date(2026, 12, 31), cache, http_get=fake_ndrc_get)["hog_grain"]
    assert hg["status"] == "ok"
    assert len(hg["series"]) == 1
    assert hg["latest_ratio"] == 4.19
    assert hg["thresholds"]["warning_level1"] == 5.0
    assert hg["thresholds"]["breakeven"] == 6.0

    # Total outage without cache MUST return status="unavailable", NEVER cross-source fabricate
    empty_cache = hog_macro.Cache(tmp_path / "empty_ndrc")
    hg_down = hog_macro.build_hog_grain(
        dt.date(2026, 12, 31),
        empty_cache,
        http_get=lambda u, h: (_ for _ in ()).throw(RuntimeError("blocked")),
    )["hog_grain"]
    assert hg_down["status"] == "unavailable"
    assert hg_down["series"] == []


# ─────────────────────────────────────────────────────────────────────────────
# 4. P2-2: CNINFO announcements whitelist, noise filter, HK not_applicable
# ─────────────────────────────────────────────────────────────────────────────


def test_cninfo_whitelist_classifier_and_hk_not_applicable(tmp_path):
    assert hog_announcements.classify_announcement("2026年11月份生猪销售情况简报") == "sales"
    assert hog_announcements.classify_announcement("2026年第三季度报告") == "earnings"
    assert hog_announcements.classify_announcement("关于向特定对象发行A股股票预案") == "financing"
    assert hog_announcements.classify_announcement("关于控股股东增持股份计划的公告") == "capital"
    assert hog_announcements.classify_announcement("2026年12月10日投资者关系活动记录表") == "research"
    # Noise must be filtered out
    assert hog_announcements.classify_announcement("独立董事关于关联交易的事前认可意见") is None
    assert hog_announcements.classify_announcement("2026年第三季度报告摘要") is None
    assert hog_announcements.classify_announcement("关于召开2026年第二次临时股东大会的提示性公告") is None

    # Mock CNINFO orgId catalog & query endpoint (matches 1-arg http_get / 2-arg http_post)
    def fake_get(url: str) -> bytes:
        return json.dumps({
            "stockList": [
                {"code": "002714", "orgId": "9900023001"},
                {"code": "001201", "orgId": "9900039999"},
            ]
        }).encode("utf-8")

    def fake_post(url: str, data: dict) -> bytes:
        if "002714" in data.get("stock", "") and data.get("pageNum") == 1:
            return json.dumps({
                "announcements": [
                    {
                        "announcementId": "a1",
                        "announcementTitle": "<em>牧原股份</em>：2026年11月份生猪销售简报",
                        "announcementTime": 1796428800000,  # 2026-12-05 UTC
                        "adjunctUrl": "finalpage/2026-12-05/a1.PDF",
                    },
                    {
                        "announcementId": "a2",
                        "announcementTitle": "关于独立董事辞职的法律意见书",
                        "announcementTime": 1796428800000,
                        "adjunctUrl": "finalpage/2026-12-05/a2.PDF",
                    },
                ]
            }).encode("utf-8")
        return json.dumps({"announcements": []}).encode("utf-8")

    stocks = [
        {"entity_id": "002714.SZ", "name": "牧原股份", "entity_type": "stock", "currency": "CNY"},
        {"entity_id": "02419.HK", "name": "德康农牧", "entity_type": "stock", "currency": "HKD"},
    ]
    out = hog_announcements.build_announcements(
        stocks,
        asof=dt.date(2026, 12, 31),
        cache_dir=tmp_path,
        http_get=fake_get,
        http_post=fake_post,
    )
    assert out["by_entity"]["02419.HK"]["status"] == "not_applicable"
    assert "港股" in out["by_entity"]["02419.HK"]["reason"]
    my_items = out["by_entity"]["002714.SZ"]["events"]
    assert len(my_items) == 1
    assert my_items[0]["category"] == "sales"
    assert "<em>" not in my_items[0]["title"]
    assert my_items[0]["url"].startswith("https://static.cninfo.com.cn/")


# ─────────────────────────────────────────────────────────────────────────────
# 5. End-to-end replay contract & sensitive-field scan
# ─────────────────────────────────────────────────────────────────────────────


def test_end_to_end_replay_p1_contract_and_no_secrets(tmp_path, cfg):
    data = replay.replay_export(tmp_path, cfg)
    # Must pass full market_quality contract
    quality.validate_payload(data, cfg, dt.datetime(2026, 12, 31, 16, 0, tzinfo=v.CST))

    # Check universe ext-6 safety & head valuation fields
    ext_map = {u["entity_id"]: u for u in data["universe"] if u.get("valuation_ext_compare")}
    assert len(ext_map) == 6
    for eid, row in ext_map.items():
        assert row["cash_short_debt_ratio"] is not None and row["cash_short_debt_ratio"] > 0
        assert row["ocf_q_yi"] is not None
        assert row["stress_runway_months"] is None  # strictly blank without reliable cost
        if row["mcap_yi_cny"] is not None:
            assert row["ev_per_head_yuan"] is not None

    # Check core 8 safety & DeKang HK lag disclosure
    ent_map = {e["entity_id"]: e for e in data["entities"] if e["entity_type"] == "stock"}
    assert ent_map["02419.HK"]["valuation"]["report_period"] == "2026H1"
    assert ent_map["02419.HK"]["valuation"]["unrestricted_cash_short_debt_ratio"] is not None
    assert ent_map["02419.HK"]["valuation"]["stress_runway_months"] is None
    # Stale cost entities (Shennong & Juxing) MUST have None stress runway
    assert ent_map["605296.SH"]["valuation"]["stress_runway_months"] is None
    assert ent_map["603477.SH"]["valuation"]["stress_runway_months"] is None

    # Sensitive-field scan on serialized output
    raw_text = json.dumps(data, ensure_ascii=False)
    for forbidden in ["TIKHUB_API_KEY", "Bearer ", "Authorization", "cookie", "sk-proj-", "api_key"]:
        assert forbidden.lower() not in raw_text.lower(), f"sensitive token matched: {forbidden}"
    assert not re.search(r"tikhub\.io", raw_text, re.I)
