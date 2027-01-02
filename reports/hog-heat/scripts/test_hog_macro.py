"""Offline unit tests for hog_macro (no network). Run: python3 -m pytest -q test_hog_macro.py

Set HOG_MACRO_LIVE=1 to additionally run the live smoke test against the free sources.
"""

from __future__ import annotations

import copy
import datetime as dt
import json
import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import hog_macro as hm  # noqa: E402

D = dt.date.fromisoformat
CST = hm.CST


# ------------------------------------------------------------------ synthetic sow (issue #23 example)

def issue_example(official_sep: bool) -> dict:
    """6月官方 4000；7-10 月机构环比均 -1%；9 月官方 3900 公布后 10 月重算为 3861。"""
    anchors = [{"month": "2026-06", "value_wan": 4000, "published_at": "2026-07-20"}]
    if official_sep:
        anchors.append({"month": "2026-09", "value_wan": 3900, "published_at": "2026-10-28"})
    return {
        "official_anchors": {"scope": "s", "source": "农业农村部", "source_url": "u", "points": anchors},
        "mysteel_sample": {"scope": "s", "source": "钢联", "source_url": "u", "months": [
            {"month": "2026-07", "sample_wan": None, "mom_pct": -1.0, "first_public": "2026-08-10"},
            {"month": "2026-08", "sample_wan": None, "mom_pct": -1.0, "first_public": "2026-09-10"},
            {"month": "2026-09", "sample_wan": None, "mom_pct": -1.0, "first_public": "2026-10-10"},
            {"month": "2026-10", "sample_wan": None, "mom_pct": -1.0, "first_public": "2026-11-10"},
        ]},
    }


def by_month(res):
    return {p["month"]: p for p in res["sow"]}


def test_issue_example_before_official_sept():
    r = hm.build_sow(issue_example(False), D("2026-11-15"), start_month="2026-06")
    m = by_month(r)
    assert m["2026-06"]["kind"] == "official" and m["2026-06"]["value_wan"] == 4000
    assert m["2026-07"]["value_wan"] == pytest.approx(3960.0, abs=0.05)
    assert m["2026-08"]["value_wan"] == pytest.approx(3920.4, abs=0.05)
    assert m["2026-09"]["value_wan"] == pytest.approx(3881.2, abs=0.05)
    assert m["2026-10"]["value_wan"] == pytest.approx(3842.4, abs=0.05)
    assert all(m[k]["kind"] == "estimate" for k in ("2026-07", "2026-08", "2026-09", "2026-10"))
    assert m["2026-10"]["anchor_month"] == "2026-06"


def test_issue_example_official_sept_replaces_and_rebases_without_backfill():
    r = hm.build_sow(issue_example(True), D("2026-11-15"), start_month="2026-06")
    m = by_month(r)
    assert m["2026-09"]["kind"] == "official" and m["2026-09"]["value_wan"] == 3900
    assert m["2026-07"]["value_wan"] == pytest.approx(3960.0, abs=0.05)
    assert m["2026-08"]["value_wan"] == pytest.approx(3920.4, abs=0.05)
    assert m["2026-10"]["value_wan"] == pytest.approx(3861.0, abs=0.05)
    assert m["2026-10"]["anchor_month"] == "2026-09"
    assert m["2026-09"]["published_at"] == "2026-10-28"


def test_vintages_keep_what_was_visible_then():
    r = hm.build_sow(issue_example(True), D("2026-11-15"), start_month="2026-06")
    v = {x["as_of"]: {p["month"]: p for p in x["points"]} for x in r["vintages"]}
    # 10月官方前：9月仍是估算
    assert v["2026-10-10"]["2026-09"]["kind"] == "estimate"
    assert v["2026-10-10"]["2026-09"]["value_wan"] == pytest.approx(3881.2, abs=0.05)
    # 9月官方公布日：9月被替换、7/8 月不动
    assert v["2026-10-28"]["2026-09"]["value_wan"] == 3900
    assert v["2026-10-28"]["2026-08"]["value_wan"] == pytest.approx(3920.4, abs=0.05)
    # 11-10：10 月出现，基于新基准
    assert v["2026-11-10"]["2026-10"]["value_wan"] == pytest.approx(3861.0, abs=0.05)
    assert v["2026-11-10"]["2026-10"]["anchor_month"] == "2026-09"
    ds = [x["as_of"] for x in r["vintages"]]
    assert ds == sorted(ds)


def test_asof_hides_future_information():
    r = hm.build_sow(issue_example(True), D("2026-09-30"), start_month="2026-06")
    m = by_month(r)
    assert "2026-09" not in m  # mom first public 2026-10-10 and official 2026-10-28
    assert m["2026-08"]["value_wan"] == pytest.approx(3920.4, abs=0.05)
    assert r["meta"]["latest_official_month"] == "2026-06"


def test_missing_month_is_a_gap_not_zero_change():
    inp = issue_example(False)
    inp["mysteel_sample"]["months"] = [x for x in inp["mysteel_sample"]["months"] if x["month"] != "2026-08"]
    r = hm.build_sow(inp, D("2026-11-15"), start_month="2026-06")
    m = by_month(r)
    assert "2026-07" in m
    assert "2026-08" not in m and "2026-09" not in m and "2026-10" not in m
    assert r["meta"]["gaps"] == ["2026-08", "2026-09", "2026-10"]


def test_next_anchor_closes_gap():
    inp = issue_example(True)
    inp["mysteel_sample"]["months"] = [x for x in inp["mysteel_sample"]["months"] if x["month"] != "2026-08"]
    m = by_month(hm.build_sow(inp, D("2026-11-15"), start_month="2026-06"))
    assert m["2026-09"]["kind"] == "official"
    assert m["2026-10"]["value_wan"] == pytest.approx(3861.0, abs=0.05)
    assert "2026-08" not in m


def test_level_ratio_used_when_mom_missing():
    inp = issue_example(False)
    months = inp["mysteel_sample"]["months"]
    months.insert(0, {"month": "2026-06", "sample_wan": 505.05, "mom_pct": None, "first_public": "2026-07-10"})
    months[1].update(sample_wan=500.0, mom_pct=None)
    months[2].update(sample_wan=495.0, mom_pct=None)
    m = by_month(hm.build_sow(inp, D("2026-09-30"), start_month="2026-06"))
    assert m["2026-08"]["mom_pct"] == pytest.approx(-1.0, abs=1e-6)
    assert m["2026-07"]["mom_pct"] == pytest.approx((500 / 505.05 - 1) * 100, abs=1e-3)


def test_inputs_validation_rejects_bad_data():
    base = hm.load_sow_inputs()
    bad = copy.deepcopy(base)
    bad["official_anchors"]["points"].append({"month": "2026-10", "value_wan": 3500, "published_at": "2026-11-01"})
    with pytest.raises(hm.MacroDataError, match="quarter-end"):
        hm.validate_sow_inputs(bad)
    bad = copy.deepcopy(base)
    bad["official_anchors"]["points"][-1]["value_wan"] = 9000
    with pytest.raises(hm.MacroDataError):
        hm.validate_sow_inputs(bad)
    bad = copy.deepcopy(base)
    bad["mysteel_sample"]["months"][5]["mom_pct"] = -0.5  # disagrees with level ratio
    with pytest.raises(hm.MacroDataError, match="disagrees"):
        hm.validate_sow_inputs(bad)


def test_real_inputs_calibrate_to_official_anchors():
    r = hm.build_sow(hm.load_sow_inputs(), D("2026-12-21"))
    m = by_month(r)
    assert m["2026-09"]["value_wan"] == 3602 and m["2026-09"]["kind"] == "official"
    assert m["2026-09"]["published_at"] == "2026-10-29"
    assert m["2026-06"]["value_wan"] == 3780 and m["2026-03"]["value_wan"] == 3904 and m["2025-12"]["value_wan"] == 3961
    assert m["2026-10"]["value_wan"] == pytest.approx(3602 * (1 - 0.0157), abs=0.06)
    assert m["2026-11"]["value_wan"] == pytest.approx(3602 * (1 - 0.0157) * (1 - 0.0155), abs=0.06)
    assert "2026-12" not in m and r["meta"]["gaps"] == []
    for c in r["meta"]["calibration"]:
        assert abs(c["error_pct"]) < 3.0
    assert not r["meta"]["warnings"]
    # sample headcounts (~480 万头) must never leak into displayed values
    assert all(p["value_wan"] > 3000 for p in r["sow"])
    sample_levels = {x["sample_wan"] for x in hm.load_sow_inputs()["mysteel_sample"]["months"] if x["sample_wan"]}
    assert not any(p["value_wan"] in sample_levels for p in r["sow"])


def test_sow_point_schema():
    r = hm.build_sow(hm.load_sow_inputs(), D("2026-12-21"))
    for p in r["sow"]:
        assert {"month", "value_wan", "kind", "source", "published_at", "anchor_month"} <= set(p)
        assert p["kind"] in ("official", "estimate")
        if p["kind"] == "official":
            assert p["anchor_month"] == p["month"]
        else:
            assert p["anchor_month"] < p["month"]
    for v in r["vintages"]:
        assert {"as_of", "trigger", "points"} <= set(v)


# ------------------------------------------------------------------ spot

NXIN_FIXTURE = json.dumps({"pig": [{
    "date": ["12-17", "12-18", "12-19", "12-20", "12-21", "12-22"],
    "data1": [9.78, {"y": 9.97, "marker": {"enabled": "true"}}, 9.88, 9.8, "{'y': 9.76, 'marker': {}}", None],
    "data2": [11.6, 11.59, 11.63, 11.67, 11.69, 12.35],
}]}, ensure_ascii=False)


def test_parse_nxin_bom_unwrap_and_year_mapping():
    rows = hm.parse_nxin("\ufeff" + NXIN_FIXTURE, D("2026-12-21"))
    by = {r["date"]: r["price"] for r in rows}
    assert by["2026-12-18"] == 9.97 and by["2026-12-21"] == 9.76
    assert by["2025-12-22"] == 12.35
    assert "2026-12-22" not in by  # empty future slot


def test_parse_nxin_rejects_garbage():
    with pytest.raises(hm.MacroDataError):
        hm.parse_nxin("<html>blocked</html>", D("2026-12-21"))


def test_validate_spot_rules():
    rows = [
        {"date": "2026-12-15", "price": 9.8},
        {"date": "2026-12-16", "price": 98.0},   # out of range
        {"date": "2026-12-17", "price": 9.9},
        {"date": "2026-12-18", "price": 14.0},   # isolated spike
        {"date": "2026-12-19", "price": 9.85},
        {"date": "2026-12-25", "price": 9.8},    # future
        {"date": "2026-12-20", "price": 9.8},
    ]
    clean, rej = hm.validate_spot(rows, D("2026-12-21"))
    assert [r["date"] for r in clean] == ["2026-12-15", "2026-12-17", "2026-12-19", "2026-12-20"]
    assert {r["reason"] for r in rej} == {"price_out_of_range", "isolated_spike", "future_date"}


def test_validate_spot_rejects_unconfirmed_latest_jump():
    clean, rej = hm.validate_spot([{"date": "2026-12-20", "price": 9.8}, {"date": "2026-12-21", "price": 13.0}],
                                  D("2026-12-21"))
    assert [r["date"] for r in clean] == ["2026-12-20"] and rej[0]["reason"] == "isolated_spike"


def test_spot_cache_first_seen_and_revision():
    c = hm.merge_spot_cache(None, [{"date": "2026-12-20", "price": 9.8}], "S", "t1")
    c = hm.merge_spot_cache(c, [{"date": "2026-12-20", "price": 9.8}, {"date": "2026-12-21", "price": 9.76}], "S", "t2")
    assert c["points"]["2026-12-20"]["fetched_at"] == "t1"
    assert c["points"]["2026-12-21"]["fetched_at"] == "t2"
    c = hm.merge_spot_cache(c, [{"date": "2026-12-20", "price": 9.7}], "S", "t3")
    p = c["points"]["2026-12-20"]
    assert p["price"] == 9.7 and p["fetched_at"] == "t3" and p["revised_from"][0]["price"] == 9.8


def test_crosscheck_flags_divergence():
    a = [{"date": f"2026-12-{d:02d}", "price": 9.8} for d in range(1, 21)]
    b_ok = [{"date": r["date"], "price": 9.7} for r in a]
    b_bad = [{"date": r["date"], "price": 11.0} for r in a]
    assert hm.spot_crosscheck(a, b_ok)["ok"] is True
    assert hm.spot_crosscheck(a, b_bad)["ok"] is False
    assert hm.spot_crosscheck(a, [])["ok"] is None


def make_http(spot_ok=True, fut_ok=True, yang_ok=True):
    yang = json.dumps({"code": 200, "data": [
        {"pigprice": "9.69", "pricedate": "2026-12-20"}, {"pigprice": "9.62", "pricedate": "2026-12-21"}]})

    def bars(base, n=6, last="2026-12-21", oi=1000):
        out = []
        d = D(last)
        for i in range(n):
            dd = d - dt.timedelta(days=n - 1 - i)
            c = base + i * 10
            out.append({"d": dd.isoformat(), "o": f"{c}", "h": f"{c + 50}", "l": f"{c - 50}", "c": f"{c}",
                        "v": "100", "p": f"{oi}", "s": f"{c + 5}"})
        return out

    contracts = {
        "LH2701": bars(8700, oi=30000), "LH2703": bars(8600, oi=370000), "LH2705": bars(9500, oi=100000),
        "LH2707": bars(10800, oi=50000), "LH2611": bars(10000, last="2026-11-13", oi=0), "LH0": bars(8600, oi=370000),
    }

    def jsonp(sym):
        if sym in contracts:
            return f"/*x*/\nvar _{sym}=(" + json.dumps(contracts[sym]) + ");"
        return "/*x*/\nvar _x=(null);"

    def rt(url):
        lines = []
        for code in url.split("list=")[1].split(","):
            sym = code[3:]
            if sym in contracts and sym != "LH2611":
                b = contracts[sym][-1]
                f = [f"生猪{sym[2:]}", "150343", b["o"], b["h"], b["l"], b["c"], b["c"], b["c"], b["c"], b["s"],
                     b["c"], "1", "1", b["p"], b["v"], "连", "生猪", b["d"]] + ["0"] * 5
                lines.append(f'var hq_str_{code}="{",".join(f)}";')
        return "\n".join(lines)

    def get(url, headers=None):
        if "nxin.com" in url:
            if not spot_ok:
                raise hm.MacroDataError("boom")
            return "\ufeff" + NXIN_FIXTURE
        if "yangzhu" in url:
            if not yang_ok:
                raise hm.MacroDataError("yang down")
            return yang
        if "getDailyKLine" in url:
            if not fut_ok:
                raise hm.MacroDataError("sina down")
            return jsonp(url.split("symbol=")[1])
        if "hq.sinajs.cn" in url:
            assert headers and headers.get("Referer")
            return rt(url)
        raise AssertionError(url)

    return get


def test_build_spot_happy_path_and_metadata(tmp_path):
    r = hm.build_spot(D("2026-12-21"), hm.Cache(tmp_path), make_http(),
                      dt.datetime(2026, 12, 21, 20, 0, tzinfo=CST))
    s = r["spot"]
    assert s[-1] == {"date": "2026-12-21", "price": 9.76, "source": hm.SPOT_SOURCE,
                     "fetched_at": "2026-12-21T20:00:00+08:00"}
    assert r["meta"]["status"] == "ok" and r["meta"]["unit"] == "元/公斤" and r["meta"]["region"] == "全国"
    assert "外三元" in r["meta"]["breed"]
    assert r["meta"]["crosscheck"]["n_overlap"] == 2


def test_build_spot_degrades_to_cache_and_flags_stale(tmp_path):
    cache = hm.Cache(tmp_path)
    hm.build_spot(D("2026-12-21"), cache, make_http(), dt.datetime(2026, 12, 21, 20, 0, tzinfo=CST))
    r = hm.build_spot(D("2026-12-21"), cache, make_http(spot_ok=False), dt.datetime(2026, 12, 21, 21, 0, tzinfo=CST))
    assert r["meta"]["status"] == "degraded_cache" and r["spot"][-1]["fetched_at"].startswith("2026-12-21T20:00")
    assert any("缓存" in w for w in r["meta"]["warnings"])
    r2 = hm.build_spot(D("2026-12-28"), cache, make_http(spot_ok=False), dt.datetime(2026, 12, 28, 9, 0, tzinfo=CST))
    assert r2["meta"]["status"] == "stale" and r2["meta"]["latest_date"] == "2026-12-21"
    assert r2["meta"]["lag_days_vs_asof"] == 7
    assert "2026-12-28" not in {p["date"] for p in r2["spot"]}  # no fabricated "today"


def test_build_spot_empty_cache_and_failure_raises(tmp_path):
    with pytest.raises(hm.MacroDataError):
        hm.build_spot(D("2026-12-21"), hm.Cache(tmp_path), make_http(spot_ok=False))


def test_build_spot_survives_crosscheck_outage(tmp_path):
    r = hm.build_spot(D("2026-12-21"), hm.Cache(tmp_path), make_http(yang_ok=False))
    assert r["meta"]["status"] == "ok" and any("交叉校验" in w for w in r["meta"]["warnings"])


# ------------------------------------------------------------------ futures

SINA_FIXTURE = ('/*<script>location.href=\'//sina.com\';</script>*/\nvar _LH0=([{"d":"2026-12-18","o":"8780.000",'
                '"h":"8835.000","l":"8645.000","c":"8655.000","v":"194223","p":"375084","s":"8725.000"},'
                '{"d":"2026-12-21","o":"8600.000","h":"8720.000","l":"8570.000","c":"8635.000","v":"181513",'
                '"p":"375992","s":"8650.000"}]);')


def test_parse_sina_daily_and_null():
    rows = hm.parse_sina_daily(SINA_FIXTURE)
    assert rows[-1]["close"] == 8635.0 and rows[-1]["settle"] == 8650.0 and rows[-1]["open_interest"] == 375992.0
    assert hm.parse_sina_daily("/*x*/\nvar _x=(null);") == []
    with pytest.raises(hm.MacroDataError):
        hm.parse_sina_daily("<html>nope</html>")


def test_parse_sina_realtime_fields():
    line = ('var hq_str_nf_LH0="生猪连续,150343,8600.000,8720.000,8570.000,8635.000,8630.000,8635.000,8635.000,'
            '8650.000,8725.000,264,47,375992.000,181513,连,生猪,2026-12-21,1,,,,,,,,,8651.245,0.000";')
    q = hm.parse_sina_realtime(line)["nf_LH0"]
    assert q["last"] == 8635.0 and q["settle"] == 8650.0 and q["prev_settle"] == 8725.0
    assert q["open_interest"] == 375992.0 and q["volume"] == 181513.0 and q["date"] == "2026-12-21"


def bar(d, c, **kw):
    b = {"date": d, "open": c, "high": c + 10, "low": c - 10, "close": c, "volume": 1, "open_interest": 1, "settle": c}
    b.update(kw)
    return b


def test_validate_futures_bars_rules():
    assert hm.validate_futures_bars("X", [bar("2026-12-18", 8600), bar("2026-12-21", 8650)]) == []
    with pytest.raises(hm.MacroDataError, match="ascending"):
        hm.validate_futures_bars("X", [bar("2026-12-21", 8600), bar("2026-12-18", 8650)])
    with pytest.raises(hm.MacroDataError, match="outside"):
        hm.validate_futures_bars("X", [bar("2026-12-21", 86.0, high=100, low=80, open=86.0)])
    with pytest.raises(hm.MacroDataError, match="OHLC"):
        hm.validate_futures_bars("X", [bar("2026-12-21", 8600, high=8500)])
    w = hm.validate_futures_bars("X", [bar("2026-12-18", 8000), bar("2026-12-21", 9000)])
    assert w and "换月" in w[0]


def test_candidate_contracts_only_delivery_months():
    c = hm.candidate_contracts(D("2026-12-21"))
    assert c[0] == "LH2611" and "LH2701" in c and "LH2709" in c
    assert all(x[4:] in ("01", "03", "05", "07", "09", "11") for x in c)


def test_build_futures_curve_units_and_anchor(tmp_path):
    r = hm.build_futures(D("2026-12-21"), hm.Cache(tmp_path), make_http(), True,
                         dt.datetime(2026, 12, 21, 20, 0, tzinfo=CST))
    f, meta = r["futures"], r["meta"]
    assert [c["contract"] for c in f["curve"]] == ["LH2701", "LH2703", "LH2705", "LH2707"]  # expired LH2611 dropped
    c3 = next(c for c in f["curve"] if c["contract"] == "LH2703")
    assert c3["close"] == 8650.0 and c3["close_kg"] == 8.65 and c3["date"] == "2026-12-21"
    assert f["main"][-1] == {"date": "2026-12-21", "close": 8650.0}
    assert meta["price_unit"] == "元/吨" and meta["main_contract_by_open_interest"] == "LH2703"
    assert meta["lh0_matches_max_oi_contract"] is True
    a = f["anchor_2027"]
    assert a["contracts"] == ["LH2701", "LH2703", "LH2705", "LH2707"]
    exp = (8750 * 30000 + 8650 * 370000 + 9550 * 100000 + 10850 * 50000) / 550000
    assert a["price_ton"] == pytest.approx(exp, abs=0.1) and a["price_kg"] == pytest.approx(exp / 1000, abs=0.001)


def test_build_futures_degrades_to_cache(tmp_path):
    cache = hm.Cache(tmp_path)
    hm.build_futures(D("2026-12-21"), cache, make_http(), True)
    r = hm.build_futures(D("2026-12-21"), cache, make_http(fut_ok=False), True)
    assert r["meta"]["status"] == "degraded_cache" and len(r["futures"]["curve"]) == 4


def test_build_futures_no_data_raises(tmp_path):
    with pytest.raises(hm.MacroDataError):
        hm.build_futures(D("2026-12-21"), hm.Cache(tmp_path), make_http(fut_ok=False), True)


def test_build_futures_stale_when_market_long_closed(tmp_path):
    cache = hm.Cache(tmp_path)
    hm.build_futures(D("2026-12-21"), cache, make_http(), True)
    with pytest.raises(hm.MacroDataError):  # every contract older than FUT_STALE_DAYS is considered inactive
        hm.build_futures(D("2027-01-10"), cache, make_http(fut_ok=False), True)


def test_anchor_2027_ignores_other_years_and_handles_zero_oi():
    curve = [
        {"contract": "LH2611", "close": 10000.0, "date": "d", "open_interest": 5},
        {"contract": "LH2701", "close": 9000.0, "date": "d", "open_interest": 0},
        {"contract": "LH2703", "close": 10000.0, "date": "d", "open_interest": 0},
        {"contract": "LH2801", "close": 20000.0, "date": "d", "open_interest": 5},
    ]
    a = hm.build_anchor_2027(curve)
    assert a["contracts"] == ["LH2701", "LH2703"] and a["price_ton"] == 9500.0 and a["price_kg"] == 9.5
    assert hm.build_anchor_2027([curve[0]]) is None


# ------------------------------------------------------------------ assembly

def test_build_macro_schema_and_layouts(tmp_path):
    now = dt.datetime(2026, 12, 21, 20, 0, tzinfo=CST)
    m = hm.build_macro(D("2026-12-21"), cache_dir=tmp_path, http_get=make_http(), now=now)
    assert {"schema_version", "generated_at", "as_of", "sow", "sow_vintages", "spot", "futures", "meta"} <= set(m)
    assert isinstance(m["sow"], list) and isinstance(m["sow_vintages"], list)
    assert {"curve", "main", "anchor_2027", "basis_series", "basis_latest",
            "calendar_spread", "spread_pair", "near_series", "far_series"} <= set(m["futures"])
    assert m["futures"]["basis_series"]
    bl = m["futures"]["basis_latest"]
    assert bl["basis_kg"] == pytest.approx(bl["spot_kg"] - bl["main_kg"], abs=1e-3)
    cs = m["futures"]["calendar_spread"]
    assert cs and cs[-1]["spread_kg"] == pytest.approx(cs[-1]["far_kg"] - cs[-1]["near_kg"], abs=1e-3)
    assert set(m["spot"][0]) == {"date", "price", "source", "fetched_at"}
    for k in ("contract", "close", "date"):
        assert k in m["futures"]["curve"][0]
    assert set(m["futures"]["main"][0]) == {"date", "close"}
    assert m["meta"]["spot_futures_basis"]["basis_kg"] == pytest.approx(9.76 - 8.65, abs=1e-3)
    json.dumps(m, ensure_ascii=False)
    n = hm.build_macro(D("2026-12-21"), cache_dir=tmp_path, http_get=make_http(), now=now, sow_layout="nested")
    assert set(n["sow"]) == {"points", "vintages"} and "sow_vintages" not in n
    off = hm.build_macro(D("2026-12-21"), cache_dir=tmp_path, use_network=False, now=now)
    assert off["meta"]["spot"]["status"] == "degraded_cache" and off["meta"]["futures"]["status"] == "degraded_cache"


@pytest.mark.skipif(os.environ.get("HOG_MACRO_LIVE") != "1", reason="live smoke test disabled")
def test_live_smoke(tmp_path):
    m = hm.build_macro(cache_dir=tmp_path)
    assert m["spot"] and m["futures"]["curve"] and m["sow"]
    assert 5 < m["spot"][-1]["price"] < 30
