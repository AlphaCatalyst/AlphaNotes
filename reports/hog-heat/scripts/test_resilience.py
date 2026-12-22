"""No-live-network replays of the Dec 21 morning, lunch and close failures."""

import datetime as dt
import json
import os
import shutil
import ssl
import subprocess
from unittest.mock import Mock, MagicMock

import pandas as pd
import pytest

import market_quality as quality
import pig_heat_v2 as v


def at(h, m):
    return dt.datetime(2026, 12, 21, h, m, tzinfo=v.CST)


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    monkeypatch.setattr(v, "now_cst", lambda: at(9, 16))
    monkeypatch.setattr(v.time, "sleep", Mock())
    monkeypatch.setattr(v, "get_tikhub_balance", Mock(return_value=(None, None)))
    monkeypatch.setattr(
        v.requests.Session,
        "request",
        Mock(side_effect=AssertionError("network forbidden")),
    )
    monkeypatch.setattr(
        v.http.client,
        "HTTPSConnection",
        Mock(side_effect=AssertionError("network forbidden")),
    )


@pytest.fixture
def cfg():
    return json.loads(v.DEFAULT_CONFIG_PATH.read_bytes())


@pytest.fixture
def db(cfg, tmp_path):
    conn = v.open_db(tmp_path / "db/pig_heat.sqlite3")
    v.sync_dim_entities(conn, cfg)
    yield conn
    conn.close()


def test_only_handshake_can_retry(monkeypatch):
    connection = MagicMock()
    connection.connect.side_effect = [
        ssl.SSLError("record layer failure"),
        TimeoutError(),
        None,
    ]
    response = connection.getresponse.return_value.__enter__.return_value
    response.status = 200
    response.read.return_value = b"{}"
    monkeypatch.setattr(v.http.client, "HTTPSConnection", Mock(return_value=connection))
    assert v.paid_post(
        v.TIKHUB_PGY_URL, "unused", body={"search_word": "牧原股份"}
    ) == (200, b"{}")
    assert connection.connect.call_count == 3
    assert [c.args for c in v.time.sleep.call_args_list] == [(1,), (2,)]
    connection.request.assert_called_once()
    assert b"search_word" in connection.request.call_args.kwargs["body"]


@pytest.mark.parametrize(
    "phase", ["connect", "request", "getresponse", "certificate", "redirect"]
)
def test_post_boundaries(monkeypatch, phase):
    connection = MagicMock()
    monkeypatch.setattr(v.http.client, "HTTPSConnection", Mock(return_value=connection))

    def send():
        return v.paid_post(
            v.TIKHUB_DY_TREND_URL, "unused", params={"keyword_list": "猪价,生猪"}
        )

    if phase == "certificate":
        connection.connect.side_effect = ssl.SSLCertVerificationError()
        with pytest.raises(ssl.SSLCertVerificationError):
            send()
        connection.connect.assert_called_once()
        connection.request.assert_not_called()
    elif phase == "redirect":
        connection.getresponse.return_value.__enter__.return_value.status = 307
        assert send()[0] == 307
        connection.request.assert_called_once()
    else:
        getattr(connection, phase).side_effect = ssl.SSLError("record layer failure")
        with pytest.raises(v.PaidTransportError) as exc:
            send()
        assert exc.value.sent == (phase != "connect")
        assert connection.request.call_count == (0 if phase == "connect" else 1)
        assert connection.connect.call_count == (3 if phase == "connect" else 1)


@pytest.mark.parametrize(
    "fault", ["connect", "read", "many", "http", "format", "market"]
)
def test_only_isolated_transport_gaps_may_publish(
    db, cfg, tmp_path, monkeypatch, fault
):
    response = (
        200,
        json.dumps(
            {"data": {"dailyData": [{"dateKey": "2026-12-20", "searchScore": 123}]}}
        ).encode(),
    )
    missing = v.PaidTransportError(TimeoutError(), sent=fault == "read")
    outcomes = [missing, response, *([response] * 7)]
    if fault == "many":
        outcomes[1] = missing
    if fault == "http":
        outcomes[0] = (503, b"")
    if fault == "format":
        outcomes[0] = (200, b"not JSON")
    if fault == "read":
        monkeypatch.setattr(
            v, "get_tikhub_balance", Mock(side_effect=[(10, None), (9.84, None)])
        )
    request = Mock(side_effect=outcomes)
    monkeypatch.setattr(v, "paid_post", request)
    monkeypatch.setattr(v, "fetch_em_rank", lambda *_: ({}, []))
    monkeypatch.setattr(
        v,
        "sync_market_daily",
        Mock(
            return_value=5000,
            side_effect=ValueError("bad price") if fault == "market" else None,
        ),
    )
    monkeypatch.setattr(v, "recompute_all_composites", lambda *_: 100)
    result = v.sync_heat_all(db, tmp_path, cfg, "unused", None, skip_douyin=True)
    assert result["status"] == (
        "degraded" if fault in ("read", "connect") else "partial"
    )
    assert any("牧原股份" in error for error in result["errors"])
    if fault in ("connect", "read"):
        assert result["paid_requests"] == (8 if fault == "connect" else 9)
        assert result["actual_cost_usd"] == pytest.approx(
            0.16 if fault == "connect" else 0.18
        )
        assert not db.execute(
            "SELECT 1 FROM fact_heat_daily WHERE entity_id='002714.SZ'"
        ).fetchone()
    with pytest.raises(ValueError, match="already attempted"):
        v.sync_heat_all(db, tmp_path, cfg, "unused", None, skip_douyin=True)
    assert request.call_count == 9


@pytest.mark.parametrize("fault", ["hk", "fx", "missing", "all"])
def test_stale_hk_does_not_rollback_mainland(db, cfg, tmp_path, monkeypatch, fault):
    monkeypatch.setattr(v, "now_cst", lambda: at(13, 10))

    def quotes(_, codes):
        result = {
            k: dict(time_str="20261221131000", price=42.5, prev_close=42.5, pct_chg=0)
            for k in codes
        }
        result["whHKDCNY"]["price"] = 0.8559
        if fault == "hk":
            result["hk02419"]["time_str"] = "2026/12/21 11:59:59"
        elif fault == "fx":
            result["whHKDCNY"]["price"] = 855
        elif fault == "missing":
            del result["hk02419"]
        else:
            result.clear()
        return result

    monkeypatch.setattr(v, "fetch_tx_realtime", quotes)
    if fault == "all":
        with pytest.raises(ValueError, match="no usable"):
            v.sync_market_intraday(db, tmp_path, cfg)
        assert not db.execute("SELECT 1 FROM fact_market_intraday").fetchone()
        return
    result = v.sync_market_intraday(db, tmp_path, cfg)
    assert list(result["rejected"]) == ["hk02419"]
    assert result["written"] == 9 and result["status"] == "partial"
    assert not db.execute(
        "SELECT 1 FROM fact_market_intraday WHERE symbol='hk.02419'"
    ).fetchone()
    assert (
        db.execute(
            "SELECT count(*) FROM fact_market_intraday WHERE slot_time='13:10'"
        ).fetchone()[0]
        == 9
    )
    assert tuple(
        db.execute("SELECT rows_written,rows_quarantined FROM meta_sync_log").fetchone()
    ) == (9, 1)


def test_intraday_database_errors_abort_the_slot(db, cfg, tmp_path, monkeypatch):
    db.execute("""CREATE TRIGGER fail_slot BEFORE INSERT ON fact_market_intraday
                WHEN NEW.symbol='sz.002714' BEGIN SELECT RAISE(ABORT, 'disk failure'); END""")

    def quotes(_, codes):
        return {
            k: dict(time_str="20261221091600", price=42.5, prev_close=42.5, pct_chg=0)
            for k in codes
        }

    monkeypatch.setattr(v, "fetch_tx_realtime", quotes)
    with pytest.raises(v.sqlite3.IntegrityError, match="disk failure"):
        v.sync_market_intraday(db, tmp_path, cfg, force=True)
    assert not db.execute("SELECT 1 FROM fact_market_intraday").fetchone()


def test_close_requires_both_sessions_and_final_hk_volume():
    days = pd.bdate_range(end="2026-12-21", periods=251).strftime("%Y-%m-%d")
    bars = [
        dict(
            trade_date=d,
            open=53.85,
            close=53.85,
            low=53.85,
            high=53.85,
            adj_close=53.85,
            volume_shares=448800,
            pct_chg=0,
        )
        for d in days
    ]
    snapshots = {"sh000300": bars, "hk02419": bars}
    quotes = {
        k: dict(
            price=53.85,
            prev_close=53.85,
            time_str="20261221150012",
            pct_chg=0,
            volume_shares=448800,
        )
        for k in snapshots
    }

    def verify(h, m):
        quality.verify_batch(snapshots, quotes, at(h, m), require_close=True)

    with pytest.raises(ValueError, match="not settled"):
        verify(15, 15)
    quotes["hk02419"]["time_str"] = "2026/12/21 16:07:59"
    with pytest.raises(ValueError, match="not settled"):
        verify(16, 30)
    quotes["hk02419"]["time_str"] = "2026/12/21 16:08:10"
    quotes["hk02419"]["volume_shares"] -= 100
    with pytest.raises(ValueError, match="volume mismatch"):
        verify(16, 30)
    quotes["hk02419"]["volume_shares"] += 100
    snapshots["sh000300"] = bars[:-1]
    with pytest.raises(ValueError, match="quote/day mismatch"):
        verify(16, 50)
    snapshots["sh000300"] = bars
    verify(17, 30)


def test_masked_gaps_and_source_labels(cfg):
    payload = json.loads((v.DEFAULT_EXPORT_DIR / "heat-v2.json").read_bytes())
    meta = payload["meta"]
    now = dt.datetime.fromisoformat(meta["updated_at"])
    day = meta["heat_observation_date"] = (
        now.date() - dt.timedelta(days=1)
    ).isoformat()
    gaps = quality.heat_gaps(payload["entities"], day)
    for key, values in gaps.items():
        info = meta["sources_status"][key]
        info["missing_entities"] = values
        if values and info["status"] == "ok":
            info["status"] = "partial"
    assert "001201.SZ" not in gaps["douyin_idx"]  # unsupported, not failed
    quality.validate_payload(payload, cfg, now)
    meta["sources_status"]["xhs_pgy"]["missing_entities"] = ["fake"]
    with pytest.raises(ValueError, match="missing entity mismatch"):
        quality.validate_payload(payload, cfg, now)


@pytest.mark.parametrize(
    "mode,clock,already,expected,code",
    [
        ("heat", "0916", False, ["sync-heat", "backup"], 7),
        ("eod", "1515", False, ["sync-intraday"], 0),
        ("eod", "1629", False, [], 1),
        ("eod", "1630", False, ["sync-eod"], 7),
        ("eod", "1650", False, ["sync-eod"], 7),
        ("eod", "1730", False, ["sync-eod"], 7),
        ("eod", "1631", False, ["sync-eod"], 0),
        ("eod", "1651", False, ["sync-eod"], 0),
        ("eod", "1731", False, ["sync-eod"], 75),
        ("eod", "1650", True, ["verify-export"], 0),
        ("eod", "1730", True, ["verify-export"], 0),
    ],
)
def test_separate_timer_invocations(tmp_path, mode, clock, already, expected, code):
    scripts = tmp_path / "reports/hog-heat/scripts"
    scripts.mkdir(parents=True)
    (tmp_path / "db").mkdir()
    entry = scripts / "publish_pig_heat_v2.sh"
    shutil.copy2(v.SCRIPT_DIR / entry.name, entry)
    commands = {
        "git": 'case "$1" in branch) echo main;; rev-parse) echo test;; diff|pull) exit 0;; *) exit 98;; esac',
        "date": 'if [[ "$1" = +%H%M ]]; then echo "$CLOCK"; else echo 2026-12-21; fi',
        "python3": """if [[ "$1" == -c ]]; then echo "$DAY"; exit; fi
echo "$2" >> "$PIG_HEAT_DATA_DIR/calls"
if [[ "$2" == sync-eod && "$CLOCK" == *1 ]]; then exit 75; fi
case "$2" in sync-heat|sync-eod) exit 7;; backup|verify-export|sync-intraday) exit 0;; *) exit 98;; esac""",
    }
    for k, command in commands.items():
        path = tmp_path / k
        path.write_text("#!/bin/bash\n" + command + "\n")
        path.chmod(0o700)
    calls = tmp_path / "calls"
    calls.touch()
    result = subprocess.run(
        [str(entry), mode],
        env={
            "PATH": f"{tmp_path}:{os.environ['PATH']}",
            "PIG_HEAT_DATA_DIR": str(tmp_path),
            "DAY": "2026-12-21" if already else "2026-12-18",
            "CLOCK": clock,
        },
        timeout=5,
    )
    assert result.returncode == code
    assert calls.read_text().splitlines() == expected


@pytest.mark.parametrize(
    "mode,day,clock,fail,code",
    [
        ("recover", "2026-12-21", "2120", "", 0),
        ("recover", "2026-12-21", "2120", "secret", 3),
        ("recover", "2026-12-21", "2120", "verify-export", 8),
        ("recover", "2026-12-21", "2120", "backup", 8),
        ("recover", "2026-12-20", "2120", "", 2),
        ("recover", "2026-12-21", "1515", "", 2),
        ("heat", "", "0915", "", 0),
        ("eod", "", "1630", "", 0),
    ],
)
def test_staged_publication_or_local_recovery(tmp_path, mode, day, clock, fail, code):
    report = tmp_path / "reports/hog-heat"
    (report / "scripts").mkdir(parents=True)
    (report / "data").mkdir()
    (tmp_path / "exports").mkdir()
    (tmp_path / "db").mkdir()
    (tmp_path / "db/pig_heat.sqlite3").write_text("mock")
    entry = report / "scripts/publish_pig_heat_v2.sh"
    shutil.copy2(v.SCRIPT_DIR / entry.name, entry)
    commands = {
        "git": """echo "$1" >> "$PIG_HEAT_DATA_DIR/calls"
case "$1" in branch) echo main;; rev-parse) echo test;;
diff) if [[ "$3" == -- ]]; then exit 1; fi;;
pull|add|commit|push) exit 0;; *) exit 98;; esac""",
        "date": 'if [[ "$1" = +%H%M ]]; then echo "$CLOCK"; else echo 2026-12-21; fi',
        "python3": """if [[ "$1" == -c ]]; then
  if [[ "$#" == 3 ]]; then echo 2026-12-18; fi
  exit 0
fi
echo "$2" >> "$PIG_HEAT_DATA_DIR/calls"
if [[ "$2" == "$FAIL" ]]; then exit 8; fi
case "$2" in sync-heat|sync-eod)
  [[ "$3" == --export-dir ]] || exit 99
  echo '{}' > "$4/manifest.json"; echo '{}' > "$4/heat-v2.json"
  if [[ "$FAIL" == secret ]]; then echo TIKHUB_API_KEY >> "$4/heat-v2.json"; fi;;
verify-export|backup) exit 0;; *) exit 98;; esac""",
    }
    for k, command in commands.items():
        path = tmp_path / k
        path.write_text("#!/bin/bash\n" + command + "\n")
        path.chmod(0o700)
    calls = tmp_path / "calls"
    calls.touch()
    result = subprocess.run(
        [str(entry), mode, day],
        env={
            "PATH": f"{tmp_path}:{os.environ['PATH']}",
            "PIG_HEAT_DATA_DIR": str(tmp_path),
            "CLOCK": clock,
            "FAIL": fail,
        },
        timeout=5,
    )
    assert result.returncode == code
    trace = calls.read_text().splitlines()
    if mode == "recover":
        assert not {"sync-heat", "add", "commit", "push"}.intersection(trace)
        assert not list((report / "data").iterdir())
        assert len(list((tmp_path / "exports").glob("verified-*/*.json"))) == (
            0 if code else 2
        )
        if not code:
            assert trace[-1] == "backup"
    else:
        assert trace[-3:] == ["add", "commit", "push"]
        assert trace.count("verify-export") == 1
        assert trace.count("backup") == int(mode == "heat")
        assert trace.count("sync-heat") == int(mode == "heat")
