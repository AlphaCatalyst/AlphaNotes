"""A+H exchange calendar: holiday gates, HK half-day / holiday close validation. Fully offline."""

from __future__ import annotations

import datetime as dt
import json
import os
import shutil
import subprocess
import sys
import warnings
from unittest.mock import Mock

import pandas as pd
import pytest

import market_quality as quality
import pig_heat_v2 as v
import trading_calendar as tc


def stamp(y, m, d, h, mi):
    return dt.datetime(y, m, d, h, mi, tzinfo=v.CST)


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    monkeypatch.setattr(v.time, "sleep", Mock())
    monkeypatch.setattr(v.requests.Session, "request", Mock(side_effect=AssertionError("network forbidden")))
    monkeypatch.setattr(v.http.client, "HTTPSConnection", Mock(side_effect=AssertionError("network forbidden")))


@pytest.fixture(scope="module")
def cal():
    return tc.load_calendar()


# ---------------------------------------------------------------- calendar data


@pytest.mark.parametrize("day,open_", [
    ("2026-12-24", True), ("2026-12-25", True), ("2026-12-31", True),
    ("2027-01-01", False), ("2027-01-02", False), ("2027-01-04", True),
    ("2026-02-16", False), ("2026-02-23", False), ("2026-02-24", True),
    ("2026-10-08", True), ("2026-10-07", False), ("2026-09-25", False),
    ("2027-02-05", False), ("2027-02-12", False), ("2027-02-15", True),
    ("2027-04-05", False), ("2027-05-03", False), ("2027-05-06", True),
    ("2027-06-09", False), ("2027-09-15", False), ("2027-10-01", False),
    ("2027-10-07", False), ("2027-10-08", True),
    ("2027-01-31", False), ("2026-09-20", False),
])
def test_cn_calendar(cal, day, open_):
    assert cal.cn_is_open(day) is open_


@pytest.mark.parametrize("day,kind", [
    ("2026-12-23", "full"), ("2026-12-24", "half"), ("2026-12-25", "closed"), ("2026-12-28", "full"),
    ("2026-12-31", "half"), ("2027-01-01", "closed"), ("2026-02-16", "half"), ("2026-02-17", "closed"),
    ("2027-02-05", "half"), ("2027-02-08", "closed"), ("2027-12-24", "half"), ("2027-12-27", "closed"),
    ("2027-12-31", "half"), ("2026-12-26", "closed"),
])
def test_hk_sessions(cal, day, kind):
    assert cal.hk_session(day).kind == kind


def test_hk_close_thresholds(cal):
    assert cal.hk_session("2026-12-21").close_quote_min == dt.time(16, 8)
    assert cal.hk_session("2026-12-24").close_quote_min == dt.time(11, 58)
    assert cal.hk_session("2026-12-25").close_quote_min is None
    assert cal.hk_previous_trading_day("2026-12-25") == dt.date(2026, 12, 24)
    assert cal.hk_previous_trading_day("2026-12-28") == dt.date(2026, 12, 24)
    assert cal.hk_previous_trading_day("2027-01-04") == dt.date(2026, 12, 31)


def test_calendar_file_is_self_consistent(cal):
    doc = json.loads(tc.DEFAULT_CALENDAR_PATH.read_bytes())
    for market in ("cn", "hk"):
        assert doc[market]["sources"] and all(s["url"].startswith("https://") for s in doc[market]["sources"])
    assert doc["coverage"] == {"start": "2026-01-01", "end": "2027-12-31"}
    assert len(cal.cn_closures) == len(doc["cn"]["closures"])
    assert {d.year for d in cal.cn_closures} == {2026, 2027} == {d.year for d in cal.hk_closures}
    assert {dt.date(2026, 12, 24), dt.date(2026, 12, 31), dt.date(2027, 12, 24)} <= set(cal.hk_half_days)


def test_invalid_calendar_is_rejected():
    doc = json.loads(tc.DEFAULT_CALENDAR_PATH.read_bytes())
    doc["hk"]["half_days"].append({"date": "2026-12-25", "name": "x"})
    with pytest.raises(ValueError, match="half day is also closed"):
        tc.TradingCalendar(doc)
    doc = json.loads(tc.DEFAULT_CALENDAR_PATH.read_bytes())
    doc["cn"]["closures"].append({"date": "2026-12-26", "name": "Saturday"})
    with pytest.raises(ValueError, match="weekend"):
        tc.TradingCalendar(doc)


def test_out_of_coverage_warns_and_falls_back_to_weekdays(cal):
    with pytest.warns(tc.CalendarCoverageWarning, match="outside it.*Mon-Fri"):
        assert cal.cn_is_open("2028-01-03") is True  # a holiday we cannot know about
    with pytest.warns(tc.CalendarCoverageWarning, match="HKEX"):
        assert cal.hk_session("2028-12-25").kind == "full"
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        assert cal.cn_is_open("2028-01-01") is False  # weekends never need the file
        assert cal.hk_session("2028-01-01").kind == "closed"


def test_missing_calendar_file_falls_back_loudly(tmp_path):
    with pytest.warns(tc.CalendarCoverageWarning, match="missing"):
        missing = tc.load_calendar(tmp_path / "nope.json")
    with pytest.warns(tc.CalendarCoverageWarning):
        assert missing.cn_is_open("2027-01-01") is True


def test_cli_gate_exit_codes(capsys):
    assert tc.main(["gate", "--date", "2026-12-31"]) == 0
    assert tc.main(["gate", "--date", "2027-01-01"]) == tc.CN_CLOSED_EXIT == 20
    assert "A股休市" in capsys.readouterr().err
    assert tc.main(["gate", "--date", "2027-01-02"]) == 20
    assert tc.main(["show", "--date", "2027-01-01"]) == 0


# ------------------------------------------------- paid-request gate in main()


class Boom(Exception):
    pass


@pytest.mark.parametrize("cmd", ["sync-heat", "sync-intraday", "sync-eod"])
@pytest.mark.parametrize("now", [stamp(2027, 1, 1, 9, 16), stamp(2027, 1, 2, 9, 16), stamp(2026, 10, 5, 16, 30)])
def test_cn_closed_exits_zero_with_zero_paid_calls(monkeypatch, capsys, tmp_path, cmd, now):
    paid = Mock(side_effect=AssertionError("paid endpoint called on a closed day"))
    monkeypatch.setattr(v, "now_cst", lambda: now)
    monkeypatch.setattr(v, "paid_post", paid)
    monkeypatch.setattr(v, "get_tikhub_balance", paid)
    monkeypatch.setattr(v, "load_tikhub_key", paid)
    monkeypatch.setattr(v, "open_db", paid)
    monkeypatch.setattr(v, "sync_heat_all", paid)
    monkeypatch.setattr(sys, "argv", ["pig_heat_v2.py", cmd, "--data-dir", str(tmp_path), "--export-dir", str(tmp_path)])
    assert v.main() == 0
    assert paid.call_count == 0
    out = capsys.readouterr()
    assert "A股休市" in out.err and "跳过付费采集" in out.err
    assert json.loads(out.out) == {"skipped": "cn_market_closed", "date": now.date().isoformat(),
                                   "reason": json.loads(out.out)["reason"], "paid_requests": 0}
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("cmd", ["sync-heat", "sync-intraday", "sync-eod"])
@pytest.mark.parametrize("now,extra", [
    (stamp(2026, 12, 31, 9, 16), []),          # half-day in HK, open in A-shares
    (stamp(2026, 12, 25, 9, 16), []),          # HK closed, A-shares open
    (stamp(2027, 1, 1, 9, 16), ["--ignore-calendar"]),
])
def test_open_days_and_manual_override_reach_the_pipeline(monkeypatch, tmp_path, cmd, now, extra):
    monkeypatch.setattr(v, "now_cst", lambda: now)
    monkeypatch.setattr(v, "open_db", Mock(side_effect=Boom))
    monkeypatch.setattr(v, "get_data_dir", lambda _=None: tmp_path)
    (tmp_path / "db").mkdir()
    monkeypatch.setattr(sys, "argv", ["pig_heat_v2.py", cmd, "--data-dir", str(tmp_path), *extra])
    with pytest.raises(Boom):
        v.main()


# ------------------------------------------- close validation (HK half / closed)


def days(end, n=251):
    return pd.bdate_range(end=end, periods=n).strftime("%Y-%m-%d").tolist()


def bars(end, volume=448800):
    return [dict(trade_date=d, open=53.85, close=53.85, low=53.85, high=53.85, adj_close=53.85,
                 volume_shares=volume, pct_chg=0) for d in days(end)]


def q(time_str, volume=448800):
    return dict(price=53.85, prev_close=53.85, time_str=time_str, pct_chg=0, volume_shares=volume)


def batch(today, hk_last, hk_time, cn_time=None):
    cn_time = cn_time or f"{today.replace('-', '')}150012"
    snapshots = {"sh000300": bars(today), "hk02419": bars(hk_last)}
    quotes = {"sh000300": q(cn_time), "hk02419": q(hk_time)}
    return snapshots, quotes


NORMAL = "2026-12-21"


def test_normal_day_still_requires_1608(capsys):
    snaps, quotes = batch(NORMAL, NORMAL, "2026/12/21 16:07:59")
    now = stamp(2026, 12, 21, 16, 30)
    with pytest.raises(quality.ClosingPending, match="not settled"):
        quality.verify_batch(snaps, quotes, now, require_close=True)
    quotes["hk02419"]["time_str"] = "2026/12/21 11:59:59"
    with pytest.raises(quality.ClosingPending, match="not settled"):
        quality.verify_batch(snaps, quotes, now, require_close=True)
    quotes["hk02419"]["time_str"] = "2026/12/21 16:08:00"
    assert quality.verify_batch(snaps, quotes, now, require_close=True) == []
    assert "港股" not in capsys.readouterr().err


@pytest.mark.parametrize("today", ["2026-12-24", "2026-12-31"])
def test_hk_half_day_close_passes_at_1159(today, capsys):
    compact = today.replace("-", "")
    snaps, quotes = batch(today, today, f"{compact}115959")
    y, m, d = map(int, today.split("-"))
    notes = quality.verify_batch(snaps, quotes, stamp(y, m, d, 16, 30), require_close=True)
    assert len(notes) == 1 and "港股半日市" in notes[0] and ">=11:58" in notes[0]
    assert "港股半日市" in capsys.readouterr().err
    quotes["hk02419"]["time_str"] = f"{compact}115700"
    with pytest.raises(quality.ClosingPending, match="not settled"):
        quality.verify_batch(snaps, quotes, stamp(y, m, d, 16, 30), require_close=True)
    quotes["hk02419"]["time_str"] = f"{compact}115800"
    quality.verify_batch(snaps, quotes, stamp(y, m, d, 17, 30), require_close=True)


def test_hk_half_day_still_checks_volume_and_day():
    today = "2026-12-31"
    snaps, quotes = batch(today, today, "20261231115959")
    quotes["hk02419"]["volume_shares"] -= 100
    with pytest.raises(ValueError, match="closing volume mismatch"):
        quality.verify_batch(snaps, quotes, stamp(2026, 12, 31, 16, 30), require_close=True)
    snaps, quotes = batch(today, "2026-12-30", "20261231115959")
    with pytest.raises(quality.ClosingPending, match="quote/day mismatch"):
        quality.verify_batch(snaps, quotes, stamp(2026, 12, 31, 16, 30), require_close=True)


def test_hk_holiday_reuses_previous_hk_close(capsys):
    snaps, quotes = batch("2026-12-25", "2026-12-24", "20261224115959")
    notes = quality.verify_batch(snaps, quotes, stamp(2026, 12, 25, 16, 30), require_close=True)
    assert len(notes) == 1 and "港股休市" in notes[0] and "2026-12-24" in notes[0]
    assert "港股休市" in capsys.readouterr().err
    # A-share side is unchanged: a pre-close mainland quote still blocks publication.
    snaps, quotes = batch("2026-12-25", "2026-12-24", "20261224115959", cn_time="20261225145900")
    with pytest.raises(quality.ClosingPending, match="sh000300"):
        quality.verify_batch(snaps, quotes, stamp(2026, 12, 25, 16, 30), require_close=True)


def test_hk_holiday_rejects_data_older_than_last_hk_session():
    snaps, quotes = batch("2026-12-25", "2026-12-23", "20261223160810")
    with pytest.raises(quality.ClosingPending, match="not settled"):
        quality.verify_batch(snaps, quotes, stamp(2026, 12, 25, 16, 30), require_close=True)
    snaps, quotes = batch("2026-12-25", "2026-12-24", "20261224113000")
    with pytest.raises(quality.ClosingPending, match="not settled"):
        quality.verify_batch(snaps, quotes, stamp(2026, 12, 25, 16, 30), require_close=True)


def test_hk_weekend_after_holiday_uses_last_session():
    # Monday 2027-01-04: A-shares open, HK open normally; Friday 2027-01-01 was a joint holiday.
    snaps, quotes = batch("2027-01-04", "2027-01-04", "20270104160810")
    quality.verify_batch(snaps, quotes, stamp(2027, 1, 4, 16, 30), require_close=True)


# -------------------------------------------------- intraday HK session handling


@pytest.fixture
def cfg():
    return json.loads(v.DEFAULT_CONFIG_PATH.read_bytes())


@pytest.fixture
def db(cfg, tmp_path):
    conn = v.open_db(tmp_path / "db/pig_heat.sqlite3")
    v.sync_dim_entities(conn, cfg)
    yield conn
    conn.close()


def quotes_for(now):
    def fetch(_, codes):
        ts = now.strftime("%Y%m%d%H%M00")
        out = {k: dict(time_str=ts, price=42.5, prev_close=42.5, pct_chg=0) for k in codes}
        out["whHKDCNY"]["price"] = 0.8559
        return out
    return fetch


@pytest.mark.parametrize("now", [stamp(2026, 12, 25, 10, 10), stamp(2026, 12, 24, 13, 10)])
def test_intraday_skips_hk_when_hk_is_not_trading(db, cfg, tmp_path, monkeypatch, now):
    requested = []

    def fetch(session, codes):
        requested.extend(codes)
        return quotes_for(now)(session, codes)

    monkeypatch.setattr(v, "now_cst", lambda: now)
    monkeypatch.setattr(v, "fetch_tx_realtime", fetch)
    result = v.sync_market_intraday(db, tmp_path, cfg)
    assert result["status"] == "success" and not result["rejected"] and result["hkd_cny"] is None
    assert "hk02419" not in requested and "whHKDCNY" in requested
    assert not db.execute("SELECT 1 FROM fact_market_intraday WHERE symbol='hk.02419'").fetchone()


def test_intraday_keeps_hk_during_half_day_morning(db, cfg, tmp_path, monkeypatch):
    now = stamp(2026, 12, 24, 11, 30)
    monkeypatch.setattr(v, "now_cst", lambda: now)
    monkeypatch.setattr(v, "fetch_tx_realtime", quotes_for(now))
    result = v.sync_market_intraday(db, tmp_path, cfg)
    assert result["hkd_cny"] == 0.8559
    assert db.execute("SELECT 1 FROM fact_market_intraday WHERE symbol='hk.02419'").fetchone()


@pytest.mark.parametrize("now,reason", [
    (stamp(2026, 12, 24, 15, 40), "hk_market_closed"),
    (stamp(2026, 12, 25, 15, 40), "hk_market_closed"),
    (stamp(2027, 1, 1, 10, 0), "cn_market_closed"),
])
def test_intraday_skips_cleanly_without_touching_network(db, cfg, tmp_path, monkeypatch, now, reason):
    monkeypatch.setattr(v, "now_cst", lambda: now)
    monkeypatch.setattr(v, "fetch_tx_realtime", Mock(side_effect=AssertionError("network forbidden")))
    assert v.sync_market_intraday(db, tmp_path, cfg)["skipped"] == reason
    assert not db.execute("SELECT 1 FROM meta_sync_log").fetchone()


# ------------------------------------------------ publish_pig_heat_v2.sh gate


def _publish_tree(tmp_path):
    root = tmp_path / "repo"
    scripts = root / "reports/hog-heat/scripts"
    scripts.mkdir(parents=True)
    (root / "reports/hog-heat/config").mkdir()
    (root / "reports/hog-heat/data").mkdir()
    (tmp_path / "db").mkdir()
    for name in ("publish_pig_heat_v2.sh", "trading_calendar.py"):
        shutil.copy2(v.SCRIPT_DIR / name, scripts / name)
    shutil.copy2(tc.DEFAULT_CALENDAR_PATH, root / "reports/hog-heat/config/trading_calendar.json")
    commands = {
        "git": 'echo "git $1" >> "$TRACE"\ncase "$1" in branch) echo main;; rev-parse) echo test;; diff|pull) exit 0;; *) exit 98;; esac',
        "date": 'if [[ "$1" = +%H%M ]]; then echo "$CLOCK"; else echo "$DAY"; fi',
        "python3": """if [[ "$1" == */trading_calendar.py ]]; then exec "$REAL_PY" "$@"; fi
echo "$2" >> "$TRACE"
case "$2" in sync-heat|sync-eod) exit 7;; sync-intraday|backup|verify-export) exit 0;; *) exit 98;; esac""",
    }
    for name, body in commands.items():
        path = tmp_path / name
        path.write_text("#!/bin/bash\n" + body + "\n")
        path.chmod(0o700)
    return scripts / "publish_pig_heat_v2.sh"


@pytest.mark.parametrize("mode,clock", [("heat", "0916"), ("eod", "1515"), ("eod", "1630"), ("eod", "1750")])
@pytest.mark.parametrize("day", ["2027-01-01", "2027-01-02", "2026-10-05"])
def test_publish_script_skips_closed_days_before_any_work(tmp_path, mode, clock, day):
    entry = _publish_tree(tmp_path)
    trace = tmp_path / "trace"
    trace.touch()
    result = subprocess.run(
        [str(entry), mode], capture_output=True, text=True, timeout=10,
        env={"PATH": f"{tmp_path}:{os.environ['PATH']}", "PIG_HEAT_DATA_DIR": str(tmp_path), "TRACE": str(trace),
             "DAY": day, "CLOCK": clock, "REAL_PY": sys.executable},
    )
    assert result.returncode == 0, result.stderr
    assert "A股休市" in result.stdout
    assert trace.read_text() == "", "no git, sync, backup or verify call may run on a closed day"


@pytest.mark.parametrize("day", ["2026-12-24", "2026-12-25", "2026-12-31"])
def test_publish_script_still_runs_on_a_share_open_days_even_when_hk_is_closed_or_half(tmp_path, day):
    entry = _publish_tree(tmp_path)
    trace = tmp_path / "trace"
    trace.touch()
    env = {"PATH": f"{tmp_path}:{os.environ['PATH']}", "PIG_HEAT_DATA_DIR": str(tmp_path), "TRACE": str(trace),
           "DAY": day, "CLOCK": "0916", "REAL_PY": sys.executable}
    result = subprocess.run([str(entry), "heat"], capture_output=True, text=True, timeout=10, env=env)
    assert result.returncode == 7  # mocked sync-heat failure proves the gate let it through
    calls = trace.read_text().splitlines()
    assert "git pull" in calls and calls[-2:] == ["sync-heat", "backup"]
    env["CLOCK"] = "1515"
    trace.write_text("")
    result = subprocess.run([str(entry), "eod"], capture_output=True, text=True, timeout=10, env=env)
    assert result.returncode == 0 and trace.read_text().splitlines()[-1] == "sync-intraday"
