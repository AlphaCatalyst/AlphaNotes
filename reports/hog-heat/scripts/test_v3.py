"""v3 semantics: first-release freezing, no-lookahead correlation, basket, peaks, extended pool.

Runs entirely offline: the committed snapshot and free fixtures are replayed through
recompute -> export -> validate; no paid or network source is touched.
"""

import copy
import datetime as dt
import json
from unittest.mock import Mock

import numpy as np
import pandas as pd
import pytest
import requests

import build_company_sales as sales
import market_quality as quality
import pig_heat_v2 as v
import replay
import verify_fundamentals as vf

NOW = dt.datetime(2026, 12, 22, 9, 16, tzinfo=v.CST)


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    monkeypatch.setattr(v, "now_cst", lambda: NOW)
    monkeypatch.setattr(v.time, "sleep", Mock())
    monkeypatch.setattr(v.requests.Session, "request", Mock(side_effect=AssertionError("network forbidden")))
    monkeypatch.setattr(v, "get_tikhub_balance", Mock(side_effect=AssertionError("paid service")))


@pytest.fixture
def cfg():
    return json.loads(v.DEFAULT_CONFIG_PATH.read_bytes())


@pytest.fixture(scope="module")
def replayed(tmp_path_factory):
    mp = pytest.MonkeyPatch()
    mp.setattr(v, "now_cst", lambda: NOW)
    mp.setattr(v.requests.Session, "request", Mock(side_effect=AssertionError("network forbidden")))
    cfg = json.loads(v.DEFAULT_CONFIG_PATH.read_bytes())
    tmp = tmp_path_factory.mktemp("replay")
    payload = replay.replay_export(tmp, cfg)
    mp.undo()
    return tmp, payload


def test_replay_publishes_validated_v3(replayed, cfg):
    _, data = replayed
    assert data["algo_version"] == "v3.0" and data["schema_version"] == "3.0"
    core = [e["entity_id"] for e in sorted(cfg["entities"], key=lambda x: x["display_order"]) if quality.is_core(e)]
    assert [e["entity_id"] for e in data["entities"]] == core
    assert len(data["universe"]) == sum(e["entity_type"] == "stock" for e in cfg["entities"]) == 33
    wens = next(e for e in data["entities"] if e["entity_id"] == "300498.SZ")
    # EM only: a component, never a composite.
    assert wens["latest"]["score"] is None and wens["latest"]["em_rank"] and wens["coverage_badge"] == "不足两源" and "缺小红书、抖音" in wens["static_badge"]
    assert all(h is None for h in wens["series"]["h"])
    assert wens["monthly_sales"][-1]["month"] == "2026-11"
    assert data["macro"]["futures"]["anchor_2027"] and data["meta"]["macro_error"] is None
    assert data["meta"]["research_note"]["as_of"] <= NOW.date().isoformat()
    assert "headline_thesis" not in data["meta"]


def test_first_release_is_frozen_and_revision_is_separate(replayed, cfg):
    tmp, data = replayed
    conn = v.open_db(tmp / "db" / "pig_heat.sqlite3")
    ent = "002714.SZ"
    e = next(x for x in data["entities"] if x["entity_id"] == ent)
    day = e["latest"]["heat_date"]
    before = conn.execute("SELECT composite_h FROM fact_heat_first_release WHERE entity_id=? AND obs_date=?",
                          (ent, day)).fetchone()[0]
    # A late, corrected EM rank for that day.
    with conn:
        conn.execute("UPDATE fact_heat_daily SET value=1 WHERE entity_id=? AND obs_date=? AND metric='rank'", (ent, day))
    v.recompute_all_composites(conn, cfg)
    after_first = conn.execute("SELECT composite_h FROM fact_heat_first_release WHERE entity_id=? AND obs_date=?",
                               (ent, day)).fetchone()[0]
    revised = conn.execute("SELECT composite_h FROM fact_heat_composite WHERE entity_id=? AND obs_date=?",
                           (ent, day)).fetchone()[0]
    conn.close()
    assert after_first == before and abs(revised - before) > 0.01


def test_release_flags_and_arrival_times(replayed):
    _, data = replayed
    since = data["meta"]["first_release_since"]
    for e in data["entities"]:
        s = e["series"]
        for i, d in enumerate(s["dates"]):
            if s["h"][i] is None:
                assert s["release"][i] is None
                continue
            # Replayed history was computed after the grace period, so it is honestly flagged.
            assert s["release"][i] == (2 if d < since[:10] and (NOW.date() - dt.date.fromisoformat(d)).days > 2 else s["release"][i])
            assert s["first_avail"][i][:10] > d


def test_rolling_correlation_has_no_lookahead():
    rng = np.random.default_rng(7)
    z = pd.DataFrame(rng.normal(size=(200, 3)), columns=["xhs", "douyin", "em"])
    base = v.rolling_corr_matrices(z)
    future = z.copy()
    future.iloc[150:] = rng.normal(size=(50, 3)) * 5 + 3
    changed = v.rolling_corr_matrices(future)
    assert all(np.allclose(a, b) for a, b in zip(base[:151], changed[:151]))
    assert not np.allclose(base[160], changed[160])


def test_xhs_mode_is_frozen_on_first_observations():
    idx = pd.Index([f"d{i:03d}" for i in range(90)])
    score = pd.Series([1.0] * 30 + [500.0] * 60, index=idx)
    users = pd.Series([1.0] * 30 + [50.0] * 60, index=idx)
    engage = pd.Series([1.0] * 30 + [900.0] * 60, index=idx)
    lvl_a, mode_a = v.compute_xhs_level(score.iloc[:40], users.iloc[:40], engage.iloc[:40])
    lvl_b, mode_b = v.compute_xhs_level(score, users, engage)
    assert mode_a == mode_b
    assert lvl_b.iloc[:30].isna().all()  # decision window withheld
    pd.testing.assert_series_equal(lvl_a.iloc[30:40], lvl_b.iloc[30:40])


def test_em_pool_uses_first_seen_value(cfg, tmp_path):
    conn = v.open_db(tmp_path / "db" / "x.sqlite3")
    v.sync_dim_entities(conn, cfg)
    v.start_sync_log(conn, "r", "t", "t")
    with conn:
        for fetched, pool in (("2026-12-10T09:16:00+08:00", 5500), ("2026-12-20T09:16:00+08:00", 5583)):
            conn.execute(
                """INSERT INTO fact_heat_daily (entity_id, source, metric, obs_date, value, fetched_at, available_at,
                       is_first_seen, is_latest, run_id, raw_sha256) VALUES ('002714.SZ','em_rank','pool_size',
                       '2026-12-09', ?, ?, ?, 1, 1, 'r', ?)""", (pool, fetched, fetched, fetched))
    s = v.first_seen_series(conn, "002714.SZ", "em_rank", "pool_size", pd.Index(["2026-12-09"]))
    conn.close()
    assert s.iloc[0] == 5500


def test_basket_excludes_self_and_stops_when_thin():
    sessions = ["d1", "d2", "d3"]
    adj = {"a": {"d1": 10, "d2": 11, "d3": 12.1}, "b": {"d1": 10, "d2": 10, "d3": 10},
           "c": {"d1": 10, "d2": 9, "d3": 9}}
    full, n = v.build_hog_basket(["a", "b", "c"], sessions, adj, 2)
    ex, _ = v.build_hog_basket(["a", "b", "c"], sessions, adj, 2, exclude="a")
    assert full["d2"] == pytest.approx(100 * (1 + (0.1 + 0 - 0.1) / 3))
    assert ex["d2"] == pytest.approx(100 * (1 + (0 - 0.1) / 2))
    thin = {"a": adj["a"], "b": {"d1": 10}, "c": {"d1": 10}}
    level, _ = v.build_hog_basket(["a", "b", "c"], sessions, thin, 2)
    assert "d3" not in level


def test_peak_on_closed_day_has_no_same_day_return():
    dates = ["2026-12-04", "2026-12-05", "2026-12-06", "2026-12-07", "2026-12-08"]
    sessions = ["2026-12-04", "2026-12-07", "2026-12-08"]
    own = {"2026-12-04": 10.0, "2026-12-07": 11.0, "2026-12-08": 11.5}
    bench = {"basket": {"2026-12-04": 100.0, "2026-12-07": 101.0, "2026-12-08": 102.0}}
    h = [0.1, 0.2, 2.5, 0.3, 0.1]
    peaks = v._detect_peaks(dates, h, [50, 55, 99, 60, 52], [None] * 5, [7] * 5,
                            ["2026-12-07 09:16"] * 5, sessions, own, bench, 7)
    p = peaks[0]
    assert p["obs_date"] == "2026-12-06" and not p["is_session"] and p["next_session"] == "2026-12-07"
    assert p["same_day"] is None
    assert p["next_day"]["own"] == pytest.approx(0.1, abs=1e-4)  # close before next session -> its close
    assert p["next_day"]["excess"]["basket"] == pytest.approx(1.1 / 1.01 - 1, abs=1e-4)
    # A partially covered peak is never reported.
    assert not v._detect_peaks(dates, h, [50, 55, 99, 60, 52], [None] * 5, [6] * 5,
                               ["2026-12-07 09:16"] * 5, sessions, own, bench, 7)


@pytest.mark.parametrize("problem", [
    "rs", "basket_rs", "vol", "rank", "ohlc", "fx", "score", "date", "mcap", "benchmark", "first_release",
    "mask", "contrib", "universe_pb", "universe_share", "universe_equity", "sales", "note", "macro", "cost_stale", "avail",
])
def test_reject_corrupted_snapshot(replayed, cfg, problem):
    _, original = replayed
    data = copy.deepcopy(original)
    quality.validate_payload(data, cfg, NOW)
    e = data["entities"][0]
    s, latest = e["series"], e["latest"]
    i = s["dates"].index(latest["price_date"])
    j = s["dates"].index(latest["heat_date"])
    if problem == "rs":
        latest["rs_20d_sector"] = 17.4889
    elif problem == "basket_rs":
        latest["rs_20d_basket"] += 0.01
    elif problem == "vol":
        s["volume_shares"][i] = -1
    elif problem == "rank":
        latest["em_pool_size"] = 1
    elif problem == "ohlc":
        s["high"][i] = 0
    elif problem == "fx":
        data["meta"]["hkd_cny_rate"] = 85.5
    elif problem == "score":
        latest["score"] = 999
    elif problem == "date":
        latest["rs_end"] = "2026-01-01"
    elif problem == "mcap":
        e["valuation"]["mcap_yi_cny"] *= 100
    elif problem == "benchmark":
        data["benchmarks"]["hog_sector"]["symbol"] = "sh.000300"
    elif problem == "first_release":
        s["h"][j] += 0.5  # chart value no longer matches the published score
    elif problem == "mask":
        s["mask"][j] = 1  # a single source can never carry a composite
    elif problem == "contrib":
        s["contrib_em"][j] += 0.2
    elif problem == "universe_pb":
        data["universe"][0]["pb"] *= 1.05
    elif problem == "universe_share":
        data["universe"][0]["hog_rev_share"] = 0.99
    elif problem == "universe_equity":
        data["universe"][0]["other_equity_tools_yi"] = None
    elif problem == "sales":
        e["monthly_sales"][-1]["notice_date"] = e["monthly_sales"][-1]["month"] + "-15"
    elif problem == "note":
        data["meta"]["research_note"]["as_of"] = "2027-01-01"
    elif problem == "macro":
        data["macro"]["sow"][-1]["value_wan"] = 349.05  # unit slip
    elif problem == "cost_stale":
        e["valuation"]["cost_stale"] = not e["valuation"]["cost_stale"]
    elif problem == "avail":
        s["first_avail"][j] = s["dates"][j] + " 08:00"
    with pytest.raises(ValueError):
        quality.validate_payload(data, cfg, NOW)


def test_masked_gaps_and_source_labels(replayed, cfg):
    _, original = replayed
    payload = copy.deepcopy(original)
    gaps = quality.heat_gaps(payload["entities"], payload["meta"]["heat_observation_date"])
    assert "001201.SZ" not in gaps["douyin_idx"]  # unsupported, not failed
    assert "300498.SZ" not in gaps["xhs_pgy"] and "300498.SZ" not in gaps["douyin_idx"]
    payload["meta"]["sources_status"]["xhs_pgy"]["missing_entities"] = ["fake"]
    with pytest.raises(ValueError, match="missing entity mismatch"):
        quality.validate_payload(payload, cfg, NOW)


def test_macro_failure_drops_only_macro(tmp_path, cfg):
    def broken(*_):
        raise RuntimeError("nxin down")

    snap = json.loads((v.DEFAULT_EXPORT_DIR / "heat-v2.json").read_bytes())
    fixture = json.loads(replay.FREE_FIXTURE.read_bytes())
    conn = v.open_db(tmp_path / "db" / "pig_heat.sqlite3")
    replay.seed_from_snapshot(conn, cfg, snap, fixture, until=replay.fixture_end(fixture))
    v.recompute_all_composites(conn, cfg)
    v.export_static_v2(conn, cfg, tmp_path / "export", macro_builder=broken, flows_builder=None)
    conn.close()
    data = json.loads((tmp_path / "export" / "heat-v2.json").read_bytes())
    assert data["macro"] is None and "nxin down" in data["meta"]["macro_error"]
    assert data["entities"][0]["latest"]["score"] is not None


def test_config_extended_pool_rules(cfg):
    quality.validate_config(cfg)
    stocks = [e for e in cfg["entities"] if e["entity_type"] == "stock"]
    bj = next(e for e in stocks if e["entity_id"] == "920970.BJ")
    assert quality.em_rank_code(bj) == "SZ920970" and bj["em_code"] == "BJ920970"
    assert quality.max_move("bj920970") > 30 and quality.max_move("sz300498") > 20 and quality.max_move("sz002714") < 11 + 5
    dekang = next(e for e in stocks if e["currency"] == "HKD")
    assert dekang["fundamentals"]["report_period"] == "2026H1"  # never relabelled as Q3
    for mutate, msg in (
        (lambda c: c["entities"][-1]["source_mask"].update(xhs=1), "paid social"),
        (lambda c: c["entities"][-1].update(em_rank_code="BJ-920970"), "rank code"),
        (lambda c: c["entities"][-1]["hog_revenue"].update(share=1.4), "hog revenue"),
        (lambda c: c["entities"][-1]["fundamentals"].update(report_period="2026Q4"), "report period"),
        (lambda c: c["entities"][-1]["fundamentals"].update(bvps_local=9.9), "BVPS"),
        (lambda c: c["entities"].append(dict(c["entities"][-1], entity_id="000001.SZ", pool="core",
                                             symbol="sz.000001", tx_quote_code="sz000001", em_code="SZ000001",
                                             em_rank_code="SZ000001")), "core"),
    ):
        broken = copy.deepcopy(cfg)
        mutate(broken)
        with pytest.raises(ValueError, match=msg):
            quality.validate_config(broken)


def test_extended_pool_daily_failure_is_isolated(cfg, tmp_path, monkeypatch):
    conn = v.open_db(tmp_path / "db" / "pig_heat.sqlite3")
    v.sync_dim_entities(conn, cfg)
    fixture = json.loads(replay.FREE_FIXTURE.read_bytes())["stocks"]
    trading = [b["trade_date"] for b in fixture["sz300498"]["bars"]]
    calls = []

    def history(sess, code, now, archive, *, min_bars=250):
        calls.append(code)
        if code == "sz000048":
            raise requests.HTTPError("HTTP 456")
        src = fixture.get(code, fixture["sz300498"])["bars"]
        if code not in fixture:  # core names and benchmarks: same calendar, synthetic flat prices
            src = [dict(b, open=10, high=10, low=10, close=10, adj_close=10, pct_chg=0, volume_shares=100) for b in src]
            src[0]["pct_chg"] = None
        return pd.DataFrame(src)

    quotes = {c: dict(price=fixture.get(c, {"bars": [dict(close=10, pct_chg=0)]})["bars"][-1]["close"],
                      prev_close=None, pct_chg=0, time_str="20261221150300", volume_shares=None)
              for c in ["whHKDCNY"] + [b["tx_code"] for b in cfg["benchmarks"]] + [e["tx_quote_code"] for e in cfg["entities"]]}
    for c, q in quotes.items():
        bars = fixture.get(c, {}).get("bars")
        q["prev_close"] = bars[-2]["close"] if bars else 10
        q["pct_chg"] = round(100 * (q["price"] / q["prev_close"] - 1), 2)
    quotes["whHKDCNY"] = dict(price=0.86, time_str="20261221150300")
    monkeypatch.setattr(v, "now_cst", lambda: dt.datetime(2026, 12, 21, 17, 0, tzinfo=v.CST))
    monkeypatch.setattr(quality, "fetch_history", history)
    monkeypatch.setattr(v, "fetch_tx_realtime", lambda s, codes: {c: quotes[c] for c in codes})
    monkeypatch.setattr(v, "sync_stock_volumes", lambda *a, **k: 0)
    monkeypatch.setattr(quality, "verify_batch", lambda snap, q, now, **kw: None if "sz000048" not in snap else 1 / 0)
    v._sync_market_daily(conn, cfg, None, "r")
    have = {r[0] for r in conn.execute("SELECT DISTINCT symbol FROM fact_market_daily")}
    conn.close()
    assert "sz.000048" not in have and "bj.920970" in have and "sz.002714" in have
    assert trading[-1] == "2026-12-21" and "sz000048" in calls


def test_ext_rank_failure_does_not_fail_the_run(cfg, tmp_path, monkeypatch):
    conn = v.open_db(tmp_path / "db" / "pig_heat.sqlite3")
    v.sync_dim_entities(conn, cfg)

    def rank(sess, ent):
        if quality.is_core(ent):
            return {}, []
        raise requests.HTTPError("HTTP 502")

    monkeypatch.setattr(v, "fetch_em_rank", rank)
    monkeypatch.setattr(v, "sync_market_daily", lambda *a, **k: 0)
    monkeypatch.setattr(v, "recompute_all_composites", lambda *a, **k: 0)
    result = v.sync_heat_all(conn, tmp_path, cfg, None, None, skip_xhs=True, skip_douyin=True)
    conn.close()
    assert result["paid_requests"] == 0 and not result["errors"] and len(result["ext_warnings"]) == 25


def test_fundamentals_cross_check_blocks_deviation(cfg):
    ent = next(e for e in cfg["entities"] if e["entity_id"] == "300498.SZ")
    f = ent["fundamentals"]
    filed = {"report_period": f["report_period"], "bvps": f["bvps_local"], "total_shares_yi": f["total_shares_yi"],
             "parent_equity_yi": f["parent_equity_yi"], "debt_ratio": f["debt_ratio"], "notice_date": f["notice_date"]}
    one = {"entities": [ent]}
    assert vf.run_check(one, lambda e, p: filed, dt.date(2026, 12, 22)) == ([], [])
    errors, _ = vf.run_check(one, lambda e, p: dict(filed, bvps=f["bvps_local"] * 1.03), dt.date(2026, 12, 22))
    assert "BPS" in errors[0]
    errors, _ = vf.run_check(one, lambda e, p: dict(filed, report_period="2026FY"), dt.date(2027, 4, 30))
    assert "落后" in errors[0]
    old = copy.deepcopy(ent)
    old["fundamentals"].update(cost_latest_kg=12.0, cost_month="2026-06")
    _, warnings = vf.run_check({"entities": [old]}, lambda e, p: filed, dt.date(2026, 12, 22))
    assert "90" in warnings[0]


def test_monthly_sales_parsers():
    wens = ("一、2026年9月份鸡产品销售情况 1、公司2026年9月销售肉鸡12,595.71万只，收入37.31亿元，毛鸡销售均价14.20元/公斤。"
            "二、2026年9月份肉猪销售情况 1、公司2026年9月销售肉猪298.83万头（含毛猪和鲜品），收入40.56亿元，毛猪销售均价10.75元/公斤")
    assert sales.parse(wens, "300498", "2026-09") == {"heads_wan": 298.83, "revenue_yi": 40.56, "price_kg": 10.75}
    huatong = "2026年9月份，公司生猪销售数量161,461头（其中仔猪销售2,970头）。2026年9月份，公司生猪销售收入21,331.05万元。商品猪销售均价10.63元/公斤"
    got = sales.parse(huatong, "002840", "2026-09")
    assert got["heads_wan"] == pytest.approx(16.1461) and got["revenue_yi"] == pytest.approx(2.133105) and got["price_kg"] == 10.63
    table = "1-9月 月份 8月52.23386.1325.49207.4810.359月49.71435.8430.18237.6610.43（二）"
    assert sales.parse(table, "600975", "2026-09") == {"heads_wan": 49.71, "revenue_yi": None, "price_kg": 10.43}
    assert sales.parse(table, "600975", "2026-10")["heads_wan"] is None


def test_cost_age_and_staleness():
    assert v.cost_age_days("2026-11", "2026-12-17") == 17
    assert v.cost_is_stale({"cost_latest_kg": 12.0, "cost_month": "2026-08"}, "2026-12-17")
    assert v.cost_is_stale({"cost_latest_kg": 12.0}, "2026-12-17")
    assert not v.cost_is_stale({"cost_latest_kg": None}, "2026-12-17")


def test_free_rebuild_never_calls_paid_endpoints(cfg, tmp_path, monkeypatch):
    calls = []

    def fake_sync(conn, data_dir, cfg_, api_key, *_a, **kw):
        assert api_key is None and kw["skip_xhs"] and kw["skip_douyin"]
        try:
            v.paid_post("https://api.tikhub.io/x", "k", body={})
        except RuntimeError as exc:
            calls.append(str(exc))
        v.recompute_all_composites(conn, cfg_)
        return {"paid_requests": 0, "errors": [], "ext_warnings": []}

    monkeypatch.setenv("TIKHUB_API_KEY", "should-be-dropped")
    monkeypatch.setattr(v, "sync_heat_all", fake_sync)
    monkeypatch.setattr(v, "paid_post", v.paid_post)
    monkeypatch.setattr(v, "get_tikhub_balance", v.get_tikhub_balance)
    # The fake sync fetches nothing, so the published payload is pinned to the fixture's last day.
    snap = json.loads((v.DEFAULT_EXPORT_DIR / "heat-v2.json").read_bytes())
    pinned = tmp_path / "snapshot.json"
    pinned.write_text(json.dumps(replay.clip_snapshot(snap, replay.fixture_end(json.loads(replay.FREE_FIXTURE.read_bytes())))))
    out = replay.free_rebuild(tmp_path / "rebuild", cfg, snapshot=pinned, macro_builder=lambda *_: replay.load_macro_fixture(), flows_builder=lambda *_: None)
    assert calls == ["paid endpoint called during free rebuild"]
    assert "TIKHUB_API_KEY" not in __import__("os").environ
    assert len(out["payload"]["universe"]) == 33


def test_free_rebuild_refuses_published_dir(monkeypatch):
    monkeypatch.setattr("sys.argv", ["replay.py", "free-rebuild", "--out", str(v.DEFAULT_EXPORT_DIR)])
    with pytest.raises(ValueError, match="published data directory"):
        replay.main()


def test_bj_tencent_volume_is_lots_and_passes_unit_check():
    # 2026-12-21 920970.BJ: Tencent 23,470 lots vs Sina 2,346,979 shares.
    assert v.tx_volume_shares("bj920970", "23470") == 2_347_000
    parts = ["51", "某北交所股", "920970", "23.50", "23.10", "23.20", "23470"] + [""] * 23
    parts += ["20261221150000", "0.40", "1.73"] + [""] * 14
    resp = Mock(content=("v_bj920970=\"" + "~".join(parts) + "\";").encode("gbk"))
    resp.raise_for_status = lambda: None
    q = v.fetch_tx_realtime(Mock(get=lambda *a, **k: resp), ["bj920970"])["bj920970"]
    assert q["volume_shares"] == 2_347_000 and q["price"] == 23.50
    days = pd.bdate_range(end="2026-12-21", periods=251).strftime("%Y-%m-%d")
    bars = [dict(trade_date=d, open=23.5, close=23.5, low=23.5, high=23.5, adj_close=23.5,
                 volume_shares=2_346_979, pct_chg=0) for d in days]
    quotes = {c: {**q, "price": 23.5, "prev_close": 23.5, "pct_chg": 0, "time_str": "20261221150012"} for c in ("sh000300", "bj920970")}
    now = dt.datetime(2026, 12, 21, 16, 30, tzinfo=v.CST)
    quality.verify_batch({"sh000300": bars, "bj920970": bars}, quotes, now, require_close=True)
    quotes["bj920970"]["volume_shares"] = None  # the pre-fix converter result
    with pytest.raises(ValueError, match="missing volume"):
        quality.verify_batch({"sh000300": bars, "bj920970": bars}, quotes, now, require_close=True)


def test_free_rebuild_accepts_v3_snapshot_with_fixture_stocks(replayed, cfg, tmp_path, monkeypatch):
    # The published V3 payload already contains Wens; seeding its fixture EM rows again would hit the unique key.
    _, data = replayed
    snap_path = tmp_path / "heat-v2.json"
    snap_path.write_text(json.dumps(data, ensure_ascii=False))

    def fake_sync(conn, data_dir, cfg_, api_key, *_a, **kw):
        v.recompute_all_composites(conn, cfg_)
        return {"paid_requests": 0, "errors": [], "ext_warnings": []}

    monkeypatch.setattr(v, "sync_heat_all", fake_sync)
    monkeypatch.setattr(v, "paid_post", v.paid_post)
    monkeypatch.setattr(v, "get_tikhub_balance", v.get_tikhub_balance)
    out = replay.free_rebuild(tmp_path / "rebuild", cfg, snapshot=snap_path,
                              macro_builder=lambda *_: replay.load_macro_fixture(),
                              flows_builder=lambda *_: None)
    wens_before = next(e for e in data["entities"] if e["entity_id"] == "300498.SZ")
    wens_after = next(e for e in out["payload"]["entities"] if e["entity_id"] == "300498.SZ")
    assert wens_after["series"]["em_rank"][-60:] == wens_before["series"]["em_rank"][-60:]
    assert len(out["payload"]["universe"]) == 33
    assert {u["entity_id"] for u in out["payload"]["universe"]} >= {"920970.BJ", "000048.SZ"}


def test_clip_snapshot_cuts_every_aligned_array():
    snap = json.loads((v.DEFAULT_EXPORT_DIR / "heat-v2.json").read_bytes())
    cut = replay.clip_snapshot(snap, "2026-12-18")
    assert cut["benchmarks"]["dates"][-1] <= "2026-12-18"
    n = len(cut["benchmarks"]["dates"])
    assert all(len(x) == n for x in cut["benchmarks"]["hs300"].values() if isinstance(x, list))
    for e in cut["entities"]:
        m = len(e["series"]["dates"])
        assert e["series"]["dates"][-1] <= "2026-12-18"
        assert all(len(x) == m for x in e["series"].values() if isinstance(x, list))
        if e.get("currency") != "HKD" and e.get("intraday_last"):
            assert e["intraday_last"]["trade_date"] <= "2026-12-18"
    assert snap["benchmarks"]["dates"][-1] > "2026-12-18"  # input untouched
