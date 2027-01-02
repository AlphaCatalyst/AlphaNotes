"""Offline replay of a published snapshot into a scratch SQLite database.

The committed heat-v2.json (schema 2.x) carries every raw heat observation and the
QFQ daily bars, so the full v3 pipeline (recompute -> first release -> export ->
validate) can run without any network or paid source. Stocks that the snapshot
predates (Wens, the 885573 extended pool) come from a one-off free fixture
(Sina daily + factors, EastMoney rank history) captured with `fetch-fixture`.

Replay approximation, never used for publication: the snapshot keeps rank and
percentile but not each day's pool size, so every replayed day uses the pool
size printed in the snapshot's `latest` block.
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import os
import sqlite3
import sys
from pathlib import Path
from typing import Any

import market_quality as quality
import pig_heat_v2 as v

FIXTURE_DIR = v.SCRIPT_DIR / "fixtures"
FREE_FIXTURE = FIXTURE_DIR / "free-replay-20261221.json"
MACRO_FIXTURE = FIXTURE_DIR / "macro-snapshot-20261221.json"
FIXTURE_CODES = ("sz300498", "bj920970", "sz000048")


def _sha(*parts: Any) -> str:
    return hashlib.sha256("|".join(map(str, parts)).encode()).hexdigest()


def _morning_after(day: str) -> str:
    d = dt.date.fromisoformat(day) + dt.timedelta(days=1)
    return dt.datetime(d.year, d.month, d.day, 9, 16, tzinfo=v.CST).isoformat()


def _heat_rows(entity_id: str, source: str, metric: str, dates: list[str], values: list[Any], run_id: str):
    for d, val in zip(dates, values):
        if val is None:
            continue
        at = _morning_after(d)
        yield (entity_id, source, metric, d, float(val), at, at, run_id, _sha(entity_id, source, metric, d, val))


def _insert_heat(conn: sqlite3.Connection, rows) -> None:
    conn.executemany(
        """INSERT INTO fact_heat_daily (entity_id, source, metric, obs_date, value, quality_flag, schema_tag,
               fetched_at, available_at, is_first_seen, is_latest, run_id, raw_sha256)
           VALUES (?, ?, ?, ?, ?, 'ok', 'v2', ?, ?, 1, 1, ?, ?)""",
        list(rows),
    )


def _insert_bars(conn: sqlite3.Connection, symbol: str, bars: list[dict[str, Any]], source: str, fx: float) -> None:
    conn.executemany(
        """INSERT OR REPLACE INTO fact_market_daily
               (symbol, trade_date, open, high, low, close, adj_close, pct_chg, volume_shares, fx_rate_cny,
                data_source, updated_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        [(symbol, b["trade_date"], b["open"], b["high"], b["low"], b["close"], b["adj_close"], b["pct_chg"],
          b.get("volume_shares"), fx, source, v.iso_now()) for b in bars],
    )


def snapshot_bars(series: dict[str, list[Any]], *, index: bool = False) -> list[dict[str, Any]]:
    """Undo the export: OHLC were published on the QFQ basis, adj/close is the dated factor."""
    bars = []
    for i, d in enumerate(series["dates"]):
        c, adj = series["close"][i], series["adj_close"][i]
        if c is None or adj is None:
            continue
        if index:
            o = h = low = c
        else:
            k = adj / c
            o, h, low = (series[f][i] / k for f in ("open", "high", "low"))
        bars.append({"trade_date": d, "open": o, "high": h, "low": low, "close": c, "adj_close": adj,
                     "pct_chg": series.get("pct_chg", [None] * len(series["dates"]))[i],
                     "volume_shares": (series.get("volume_shares") or [None] * len(series["dates"]))[i]})
    return bars


def clip_snapshot(snap: dict[str, Any], until: str) -> dict[str, Any]:
    """Cut every date-aligned array of a published payload at `until` (inclusive).

    A-share `intraday_last` after the cut would claim a close the daily bars no longer have; the HK one stays
    because it is the payload's only HKD/CNY observation."""
    def cut(node: dict[str, Any], n_all: int, n_keep: int) -> dict[str, Any]:
        return {k: (val[:n_keep] if isinstance(val, list) and len(val) == n_all
                    else cut(val, n_all, n_keep) if isinstance(val, dict) else val) for k, val in node.items()}

    out = dict(snap)
    dates = snap["benchmarks"]["dates"]
    out["benchmarks"] = cut(snap["benchmarks"], len(dates), sum(d <= until for d in dates))
    ents = []
    for e in snap["entities"]:
        sd = e["series"]["dates"]
        e = {**e, "series": cut(e["series"], len(sd), sum(d <= until for d in sd))}
        intra = e.get("intraday_last")
        if intra and intra.get("trade_date", "") > until:
            # HK keeps its last tick because it carries the HKD/CNY rate; re-date it so a replay pinned at
            # `until` never sees a future-dated quote from a newer published snapshot.
            e["intraday_last"] = {**intra, "trade_date": until} if e.get("currency") == "HKD" else None
        ents.append(e)
    out["entities"] = ents
    return out


def fixture_end(fixture: dict[str, Any]) -> str:
    """Last day every fixture stock has a daily bar for."""
    return min(max(b["trade_date"] for b in item["bars"]) for item in fixture["stocks"].values())


def seed_from_snapshot(conn: sqlite3.Connection, cfg: dict[str, Any], snap: dict[str, Any],
                       fixture: dict[str, Any] | None = None, *, until: str | None = None) -> None:
    if until and until < snap["benchmarks"]["dates"][-1]:
        snap = clip_snapshot(snap, until)
    v.sync_dim_entities(conn, cfg)
    run_id = "replay-" + snap["meta"]["updated_at"][:10]
    v.start_sync_log(conn, run_id, "replay", "snapshot")
    until = until or snap["benchmarks"]["dates"][-1]
    by_symbol = {e["symbol"]: e for e in cfg["entities"] if e.get("symbol")}
    fx = snap["meta"]["hkd_cny_rate"]
    with conn:
        bench = snap["benchmarks"]
        for b in cfg["benchmarks"]:
            src = bench[b["key"]]
            bars = snapshot_bars({"dates": bench["dates"], "close": src["close"], "adj_close": src["adj_close"]},
                                 index=True)
            prev = None
            for bar in bars:
                bar["pct_chg"] = None if prev is None else (bar["adj_close"] / prev - 1) * 100
                prev = bar["adj_close"]
            _insert_bars(conn, b["symbol"], bars, "sina_index" if b["symbol"].startswith("sh.000") else "sina_raw+sina_qfq", 1.0)
        for e in snap["entities"]:
            ent = next((x for x in cfg["entities"] if x["entity_id"] == e["entity_id"]), None)
            if ent is None:
                continue
            s, dates = e["series"], e["series"]["dates"]
            pool = e["latest"].get("em_pool_size")
            rows = []
            for metric, field in (("search_score", "xhs_search"), ("user_num", "xhs_user"), ("engage_num", "xhs_engage")):
                rows += _heat_rows(e["entity_id"], "xhs_pgy", metric, dates, s[field], run_id)
            rows += _heat_rows(e["entity_id"], "douyin_idx", "hot_index", dates, s["dy_idx"], run_id)
            rows += _heat_rows(e["entity_id"], "douyin_idx", "search_index", dates, s["dy_search"], run_id)
            if ent["source_mask"].get("em") and pool:
                rows += _heat_rows(e["entity_id"], "em_rank", "rank", dates, s["em_rank"], run_id)
                rows += _heat_rows(e["entity_id"], "em_rank", "pool_size", dates,
                                   [pool if r is not None else None for r in s["em_rank"]], run_id)
            _insert_heat(conn, rows)
            if e["entity_type"] == "stock":
                hk = ent["currency"] == "HKD"
                _insert_bars(conn, ent["symbol"], snapshot_bars(s), "tencent_raw+sina_qfq" if hk else "sina_raw+sina_qfq",
                             fx if hk else 1.0)
                intra = e.get("intraday_last")
                if intra:
                    conn.executemany(
                        """INSERT INTO fact_market_intraday (symbol, trade_date, slot_time, price, pct_chg, fx_rate_cny,
                               captured_at) VALUES (?, ?, ?, ?, ?, ?, ?)""",
                        [(ent["symbol"], intra["trade_date"], t, p, c, fx if hk else 1.0, v.iso_now())
                         for t, p, c in zip(intra["slots"], intra["prices"], intra["pct_chg"])])
        # The fixture only fills stocks the snapshot lacks; a V3 snapshot already carries Wens' EM history.
        in_snapshot = {e["entity_id"] for e in snap["entities"]}
        for code, item in (fixture or {}).get("stocks", {}).items():
            ent = by_symbol[code[:2] + "." + code[2:]]
            if ent["entity_id"] in in_snapshot:
                continue
            bars = [b for b in item["bars"] if b["trade_date"] <= until]
            _insert_bars(conn, ent["symbol"], bars, "sina_raw+sina_qfq", 1.0)
            ranks = [r for r in item.get("em_rank", []) if r["obs_date"] <= until]
            pool = item.get("em_pool_size")
            if ranks and pool:
                dates = [r["obs_date"] for r in ranks]
                _insert_heat(conn, list(_heat_rows(ent["entity_id"], "em_rank", "rank", dates,
                                                   [r["rank"] for r in ranks], run_id))
                             + list(_heat_rows(ent["entity_id"], "em_rank", "pool_size", dates,
                                               [pool] * len(dates), run_id)))
    v.finish_sync_log(conn, run_id, "success")


def fetch_fixture(path: Path = FREE_FIXTURE) -> dict[str, Any]:
    """One-off capture from free endpoints only (Sina daily/factors, EastMoney rank)."""
    cfg = json.loads(v.DEFAULT_CONFIG_PATH.read_bytes())
    sess = v.direct_session()
    now = v.now_cst()
    out: dict[str, Any] = {"captured_at": v.iso_now(), "sources": ["sina_kline", "sina_qfq_js", "eastmoney_stockrank"],
                           "stocks": {}}
    for code in FIXTURE_CODES:
        ent = next(e for e in cfg["entities"] if e.get("tx_quote_code") == code)
        frame = quality.fetch_history(sess, code, now, lambda *_: None, min_bars=quality.MIN_EXT_BARS)
        bars = frame.to_dict("records")
        quality.validate_bars(code, bars, now)
        _, recs = v.fetch_em_rank(sess, ent)
        ranks = sorted(({"obs_date": r["obs_date"], "rank": int(r["value"])} for r in recs if r["metric"] == "rank"),
                       key=lambda r: r["obs_date"])
        pools = {r["value"] for r in recs if r["metric"] == "pool_size"}
        out["stocks"][code] = {
            "entity_id": ent["entity_id"],
            "bars": [{k: (None if b[k] != b[k] else b[k]) for k in
                      ("trade_date", "open", "high", "low", "close", "adj_close", "pct_chg", "volume_shares")}
                     for b in bars[-400:]],
            "em_rank": ranks[-400:],
            "em_pool_size": int(max(pools)) if pools else None,
        }
    path.write_text(json.dumps(out, ensure_ascii=False, separators=(",", ":")) + "\n")
    return out


def load_macro_fixture() -> dict[str, Any]:
    return json.loads(MACRO_FIXTURE.read_bytes())


def replay_export(tmp: Path, cfg: dict[str, Any], *, snapshot: Path | None = None,
                  macro: dict[str, Any] | None = None, flows_builder=None,
                  announcements_builder=None) -> dict[str, Any]:
    """Seed, recompute and export into `tmp`; returns the validated payload."""
    snap = json.loads((snapshot or v.DEFAULT_EXPORT_DIR / "heat-v2.json").read_bytes())
    fixture = json.loads(FREE_FIXTURE.read_bytes())
    conn = v.open_db(tmp / "db" / "pig_heat.sqlite3")
    try:
        # Offline there is nothing to fill days after the fixture capture, so a newer published payload is cut there.
        seed_from_snapshot(conn, cfg, snap, fixture, until=fixture_end(fixture))
        v.recompute_all_composites(conn, cfg)
        v.export_static_v2(conn, cfg, tmp / "export",
                           macro_builder=lambda *_: macro if macro is not None else load_macro_fixture(),
                           flows_builder=flows_builder,
                           announcements_builder=announcements_builder)
    finally:
        conn.close()
    return json.loads((tmp / "export" / "heat-v2.json").read_bytes())


def free_rebuild(tmp: Path, cfg: dict[str, Any], *, snapshot: Path | None = None,
                 macro_builder=None, flows_builder=None,
                 announcements_builder=None) -> dict[str, Any]:
    """Snapshot heat history + live free sources (Sina/Tencent daily, EastMoney rank, macro, flows, announcements) into `tmp`.

    Paid endpoints are replaced by a hard failure, so a regression cannot spend money.
    """
    os.environ.pop("TIKHUB_API_KEY", None)

    def _blocked(*_a: Any, **_k: Any) -> Any:
        raise RuntimeError("paid endpoint called during free rebuild")

    v.paid_post = _blocked
    v.get_tikhub_balance = _blocked
    snap = json.loads((snapshot or v.DEFAULT_EXPORT_DIR / "heat-v2.json").read_bytes())
    conn = v.open_db(tmp / "db" / "pig_heat.sqlite3")
    try:
        seed_from_snapshot(conn, cfg, snap, json.loads(FREE_FIXTURE.read_bytes()))
        res = v.sync_heat_all(conn, tmp, cfg, None, None, skip_xhs=True, skip_douyin=True)
        quality.check(res["paid_requests"] == 0 and not res["errors"], f"free rebuild: {res['errors']}")
        v.export_static_v2(conn, cfg, tmp / "export",
                           macro_builder=macro_builder or v.default_macro_builder,
                           flows_builder=flows_builder or v.default_flows_builder,
                           announcements_builder=announcements_builder or v.default_announcements_builder)
    finally:
        conn.close()
    payload = json.loads((tmp / "export" / "heat-v2.json").read_bytes())
    return {"sync": res, "payload": payload}


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("cmd", choices=["fetch-fixture", "free-rebuild"])
    ap.add_argument("--out", default=None, help="scratch directory for free-rebuild (never the published data/)")
    args = ap.parse_args()
    if args.cmd == "fetch-fixture":
        out = fetch_fixture()
        print({k: (len(x["bars"]), len(x["em_rank"]), x["em_pool_size"]) for k, x in out["stocks"].items()})
    elif args.cmd == "free-rebuild":
        quality.check(bool(args.out), "--out is required")
        tmp = Path(args.out).resolve()
        quality.check(tmp != v.DEFAULT_EXPORT_DIR.resolve() and v.DEFAULT_EXPORT_DIR.resolve() not in tmp.parents,
                      "free-rebuild must not write into the published data directory")
        cfg = json.loads(v.DEFAULT_CONFIG_PATH.read_bytes())
        r = free_rebuild(tmp, cfg)
        d = r["payload"]
        priced = sum(u["close"] is not None for u in d["universe"])
        ranked = sum(u["em_rank"] is not None for u in d["universe"])
        print(json.dumps({"market_date": d["meta"]["market_date"], "universe": len(d["universe"]), "priced": priced,
                          "ranked": ranked, "macro": d["macro"] is not None, "macro_error": d["meta"].get("macro_error"),
                          "paid_requests": r["sync"]["paid_requests"], "ext_warnings": r["sync"]["ext_warnings"]},
                         ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
