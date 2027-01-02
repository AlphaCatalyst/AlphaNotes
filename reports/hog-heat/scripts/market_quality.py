"""One price basis per complete history. All timestamps are Asia/Shanghai."""

from __future__ import annotations

import datetime as dt
import json
import math
import re
import sys

import pandas as pd

import trading_calendar


BENCHMARKS = {"sse": "sh.000001", "hs300": "sh.000300", "hog_sector": "sz.159865"}
EXCHANGES = {"sz", "sh", "bj", "hk"}
CORE_UNIVERSE = {
    "002714.SZ", "001201.SZ", "300498.SZ", "605296.SH", "02419.HK", "603477.SH", "002840.SZ", "600975.SH",
    "SECTOR_HOG", "SECTOR_PRICE",
}
MIN_EXT_BARS = 120
SINA_DAILY = "https://quotes.sina.cn/cn/api/json_v2.php/CN_MarketDataService.getKLineData"
TX_RAW = "https://web.ifzq.gtimg.cn/appstock/app/kline/kline"


class ClosingPending(ValueError):
    """A not-yet-settled batch must not reach SQLite or the public export."""


def max_move(code):
    """Daily price-limit envelope (percent) by board; validation never loosens beyond the rule."""
    code = code.replace(".", "")
    if code.startswith("hk"):
        return 60
    if code.startswith("bj"):
        return 31
    if code[2:5] in ("300", "301", "688", "689"):
        return 21
    return 15


def check(ok, detail):
    if not ok:
        raise ValueError(f"quality: {detail}")


def valid_fx(fx):
    return fx is not None and 0.5 < fx < 1.5


def quote_time(value):
    digits = re.sub(r"[-/ :]", "", value or "")
    check(len(digits) == 14 and digits.isdigit(), f"quote timestamp {value!r}")
    return dt.datetime.strptime(digits, "%Y%m%d%H%M%S")


def validate_quote(code, quote, now, *, intraday=False):
    stamp = quote_time(quote.get("time_str"))
    age = now.replace(tzinfo=None) - stamp
    check(-dt.timedelta(minutes=2) <= age <= dt.timedelta(days=12), f"{code}: stale/future quote")
    if code == "whHKDCNY":
        check(valid_fx(quote.get("price")) and age <= dt.timedelta(days=4), "invalid FX")
        return stamp
    if intraday:
        check(stamp.date() == now.date() and age <= dt.timedelta(minutes=35), f"{code}: stale tick")
    p, prev, pct = quote.get("price"), quote.get("prev_close"), quote.get("pct_chg")
    check(p and prev and p > 0 and prev > 0 and pct is not None, f"{code}: invalid quote")
    check(abs(100 * (p / prev - 1) - pct) < 0.03, f"{code}: inconsistent change")
    check(abs(pct) < max_move(code), f"{code}: suspicious change")
    return stamp


def em_rank_code(e):
    """EastMoney popularity ranks key some boards differently from F10 (e.g. BJ stocks use SZ)."""
    return e.get("em_rank_code") or e["em_code"]


def is_core(e):
    return e.get("pool", "core") == "core"


def report_period_ok(period):
    return bool(re.fullmatch(r"20\d{2}(Q1|H1|Q3|FY)", period or ""))


def validate_config(cfg):
    check({b["key"]: b["symbol"] for b in cfg["benchmarks"]} == BENCHMARKS, "benchmark mapping")
    ids = set()
    for b in cfg["benchmarks"]:
        check(b["tx_code"] == b["symbol"].replace(".", ""), "benchmark code")
    for e in cfg["entities"]:
        check(e["entity_id"] not in ids, "duplicate entity")
        ids.add(e["entity_id"])
        sym = e["symbol"]
        check(e.get("pool", "core") in {"core", "ext"}, f"{sym}: pool")
        check(e["tx_quote_code"] == sym.replace(".", ""), f"{sym}: quote code")
        if e["entity_type"] == "sector_kw":
            check(sym == BENCHMARKS["hog_sector"] and not e["source_mask"]["em"], "sector mapping")
            continue
        exchange, code = sym.split(".")
        check(exchange in EXCHANGES, f"{sym}: exchange")
        hk = exchange == "hk"
        check(e["entity_id"] == f"{code}.{exchange.upper()}", f"{sym}: entity code")
        check(e["currency"] == ("HKD" if hk else "CNY"), f"{sym}: currency")
        check(e["em_code"] == ("HK|" + code if hk else exchange.upper() + code), f"{sym}: F10 code")
        check(re.fullmatch(r"(SZ|SH|BJ)\d{6}|HK\|\d{5}", em_rank_code(e) or ""), f"{sym}: rank code")
        check(is_core(e) or not (e["source_mask"]["xhs"] or e["source_mask"]["douyin"]),
              f"{sym}: paid social sources are limited to the core pool")
        f = e["fundamentals"]
        bvps = f["bvps_cny" if hk else "bvps_local"]
        check(report_period_ok(f.get("report_period")), f"{sym}: report period")
        check(
            0 <= f["debt_ratio"] <= 1
            and f["total_shares_yi"] > 0
            and (f.get("net_debt_yi") is None or math.isfinite(f["net_debt_yi"])),
            f"{sym}: fundamentals",
        )
        if is_core(e):
            check(
                (f.get("run_rate_heads_wan") or 0) > 0 and 0 < (f.get("parent_share") or 0) <= 1
                and math.isfinite(f.get("net_debt_yi") or math.nan),
                f"{sym}: core fundamentals",
            )
        rev = e.get("hog_revenue") or {}
        share = rev.get("share")
        check(share is None or (0 <= share <= 1 and rev.get("period") and rev.get("source")),
              f"{sym}: hog revenue share")
        check(share is not None or rev.get("reason"), f"{sym}: missing revenue share needs a reason")
        common_equity = f["parent_equity_yi"] - (f.get("other_equity_tools_yi") or 0.0)
        check(
            common_equity > 0 and math.isclose(bvps * f["total_shares_yi"], common_equity, rel_tol=0.01),
            f"{sym}: BVPS/share units",
        )
    check(CORE_UNIVERSE <= ids, "core universe")
    check({e["entity_id"] for e in cfg["entities"] if is_core(e)} == CORE_UNIVERSE, "core pool membership")
    basket = cfg.get("hog_basket")
    if basket:
        stocks = {e["entity_id"] for e in cfg["entities"] if e["entity_type"] == "stock" and e["currency"] == "CNY"}
        check(set(basket["members"]) <= stocks and len(basket["members"]) >= basket["min_members"], "hog basket")


def fetch_history(session, code, now, archive, *, min_bars=250):
    """Sina CN raw bar volumes are shares, Tencent HK raw volumes are shares too.

    Never convert a vendor's additive HFQ prices back to QFQ via a ratio.
    Keep raw OHLC and apply dated multiplicative factors to all four prices.
    """
    hk = code.startswith("hk")
    if hk:
        r = session.get(TX_RAW, params={"param": f"{code},day,,,500,"}, timeout=12)
        r.raise_for_status()
        raw = r.json()["data"][code]["day"]
        rows = [dict(zip(("day", "open", "close", "high", "low", "volume"), row)) for row in raw]
    else:
        r = session.get(
            SINA_DAILY, params={"symbol": code, "scale": 240, "ma": "no", "datalen": 500}, timeout=12
        )
        r.raise_for_status()
        rows = r.json()
    archive(code, rows)
    check(isinstance(rows, list) and len(rows) >= min_bars, f"{code}: short daily response")
    df = pd.DataFrame(rows).rename(columns={"day": "trade_date", "volume": "volume_shares"})
    for field in ("open", "close", "high", "low", "volume_shares"):
        df[field] = pd.to_numeric(df[field], errors="raise")
    # Morning/manual rebuild: a partial HK bar isn't a close.
    if now.time() < (dt.time(16, 10) if hk else dt.time(15, 5)):
        df = df[df.trade_date != now.date().isoformat()].copy()
    if code.startswith("sh000"):
        df["adj_close"] = df.close
    else:
        path = f"stock/hkstock/{code[2:]}" if hk else f"realstock/company/{code}"
        r = session.get(f"https://finance.sina.com.cn/{path}/qfq.js", timeout=12)
        r.raise_for_status()
        prefix, text = r.text.strip().split("=", 1)
        check(prefix.strip() == f"var {code}qfq", f"{code}: wrong adjustment symbol")
        data = json.JSONDecoder().raw_decode(text.strip())[0]
        archive(code + "_factors", data)
        factors = {dt.date.fromisoformat(x["d"]).isoformat(): float(x["f"]) for x in data["data"]}
        check(
            len(factors) == int(data["total"]) and all(math.isfinite(v) and v > 0 for v in factors.values()),
            f"{code}: incomplete factors",
        )
        factor = pd.Series(factors).sort_index().reindex(df.trade_date, method="ffill").to_numpy()
        check(factor[-1] == 1, f"{code}: unanchored adjustment")
        # HK factors are multipliers, mainland factors are divisors.
        df["adj_close"] = df.close * factor if hk else df.close / factor
    df["pct_chg"] = df.adj_close.pct_change(fill_method=None) * 100
    return df


def validate_bars(code, bars, now):
    previous = None
    previous_date = ""
    for bar in bars:
        day = bar["trade_date"]
        date = dt.date.fromisoformat(day)
        check(
            day == date.isoformat() and previous_date < day and date.weekday() < 5 and date <= now.date(),
            f"{code}: bad trading date {day}",
        )
        o, h, low, close, adj = (bar[k] for k in ("open", "high", "low", "close", "adj_close"))
        check(
            all(v is not None and math.isfinite(v) and v > 0 for v in (o, h, low, close, adj))
            and low <= min(o, close) <= max(o, close) <= h,
            f"{code} {day}: OHLC",
        )
        vol = bar.get("volume_shares")
        if vol is not None:
            check(0 <= vol < 1e13 and float(vol).is_integer(), f"{code} {day}: volume")
        if previous is not None:
            pct = (adj / previous - 1) * 100
            check(
                abs(pct) < max_move(code)
                and bar["pct_chg"] is not None
                and abs(pct - bar["pct_chg"]) < 0.025,
                f"{code} {day}: adjustment/change discontinuity {pct:.3f}%",
            )
        previous_date, previous = day, adj
    check(previous and math.isclose(close, adj, rel_tol=1e-7), f"{code}: latest QFQ not anchored")


def close_expectation(code, now, calendar):
    """(quote date, minimum quote time, log note) a settled close must satisfy for one code."""
    if not code.startswith("hk"):
        return now.date(), dt.time(15), None
    session = calendar.hk_session(now.date())
    if session.kind == "full":
        return now.date(), session.close_quote_min, None
    if session.kind == "half":
        note = (f"{code}: 港股半日市（{now.date()} {session.name}），收盘时间戳门槛 "
                f">={session.close_quote_min:%H:%M}")
        return now.date(), session.close_quote_min, note
    previous = calendar.hk_previous_trading_day(now.date())
    prev_session = calendar.hk_session(previous)
    note = (f"{code}: 港股休市（{now.date()} {session.name}），沿用上一港股交易日 {previous} 收盘数据，"
            f"收盘时间戳门槛 >={prev_session.close_quote_min:%H:%M}")
    return previous, prev_session.close_quote_min, note


def verify_batch(snapshot, quotes, now, *, require_close=False, ext_codes=frozenset(), calendar=None):
    """Reject the entire batch before an UPSERT if any series is inconsistent.

    Returns the calendar notes (HK half-day / holiday adaptations) that were applied.
    """
    calendar = calendar or trading_calendar.load_calendar()
    notes = []
    trading = [r["trade_date"] for r in snapshot["sh000300"]]
    check(len(trading) >= 250, "short benchmark history")
    for code, rows in snapshot.items():
        validate_bars(code, rows, now)
        hk = code.startswith("hk")
        settled = now.time() >= (dt.time(16, 10) if hk else dt.time(15, 5))
        last = rows[-1]
        dates = [r["trade_date"] for r in rows]
        check(
            len(rows) >= (MIN_EXT_BARS if code in ext_codes else 250)
            and (now.date() - dt.date.fromisoformat(dates[-1])).days <= 12,
            f"{code}: stale history",
        )
        if code in ext_codes:
            # Extended-pool names may be suspended, but never trade on a mainland holiday.
            check(set(dates[-242:]) <= set(trading), f"{code}: sessions outside the mainland calendar")
        elif not hk:
            check(dates[-242:] == trading[-242:], f"{code}: incomplete common sessions")
        q = quotes[code]
        stamp = validate_quote(code, q, now)
        if require_close:
            # A delayed HK quote may still be pre-auction at 16:20. Check
            # the exchange timestamp in addition to the wall clock and bar.
            expected_date, min_time, note = close_expectation(code, now, calendar)
            if (now.time() < dt.time(16, 30) or stamp.date() != expected_date or stamp.time() < min_time):
                raise ClosingPending(f"{code}: closing quote not settled: {stamp}")
            if note:
                notes.append(note)
                print(f"[quality] {note}", file=sys.stderr)
            if dates[-1] < stamp.date().isoformat():
                raise ClosingPending(f"{code}: quote/day mismatch: {stamp.date()} vs {dates[-1]}")
            check(q.get("volume_shares") and last.get("volume_shares"), f"{code}: missing volume")
            if hk:
                check(q["volume_shares"] == last["volume_shares"], f"{code}: closing volume mismatch")
        if stamp.date() == now.date() and not settled:
            # A forming session can only confirm yesterday's close (except ex dates).
            check(last["trade_date"] < stamp.date().isoformat(), f"{code}: unsettled session")
            continue
        check(dates[-1] == stamp.date().isoformat(), f"{code}: quote/day mismatch")
        check(abs(last["close"] - q["price"]) <= 0.006, f"{code}: close mismatch")
        check(abs(last["pct_chg"] - q["pct_chg"]) <= 0.15, f"{code}: change mismatch")
        if q.get("volume_shares") and last.get("volume_shares"):
            check(
                math.isclose(q["volume_shares"], last["volume_shares"], rel_tol=0.03, abs_tol=100),
                f"{code}: volume unit mismatch",
            )
    return notes


HEAT_SERIES = {
    "xhs_pgy": ("xhs", "xhs_search", "xhs_z"),
    "douyin_idx": ("douyin", "dy_idx", "dy_z"),
    "em_rank": ("em", "em_rank", "em_z"),
}


def heat_gaps(entities, day):
    """Daily observations only; never count unsupported sources or carried scores."""
    gaps = {key: [] for key in HEAT_SERIES}
    for e in entities:
        s = e["series"]
        i = s["dates"].index(day) if day in s["dates"] else None
        for key, (mask, field, _) in HEAT_SERIES.items():
            if e["source_mask"].get(mask) and (i is None or s[field][i] is None):
                gaps[key].append(e["entity_id"])
    return gaps


def validate_macro(macro, now):
    """Independent invariants for the #23 macro block. Returns problems instead of raising so a
    macro failure removes only the macro panes, never the heat/market publication."""
    problems = []
    today = now.date().isoformat()
    try:
        sow = macro["sow"]["points"] if isinstance(macro["sow"], dict) else macro["sow"]
        months = [p["month"] for p in sow]
        if months != sorted(set(months)):
            problems.append("sow months not increasing")
        for p in sow:
            if not 3000 <= p["value_wan"] <= 4500:
                problems.append(f"sow {p['month']}: {p['value_wan']} 万头 is not a national stock")
            if p["kind"] not in ("official", "estimate"):
                problems.append(f"sow {p['month']}: kind")
            if p["kind"] == "official" and (p["month"][5:7] not in ("03", "06", "09", "12") or p["anchor_month"] != p["month"]):
                problems.append(f"sow {p['month']}: official point off a quarter end")
            if p["kind"] == "estimate" and not (p["anchor_month"] < p["month"]):
                problems.append(f"sow {p['month']}: anchor after estimate")
            if not p["published_at"] or p["published_at"] > today:
                problems.append(f"sow {p['month']}: publish date")
        spot = macro["spot"]
        days = [p["date"] for p in spot]
        if days != sorted(set(days)) or (days and days[-1] > today):
            problems.append("spot dates")
        if any(not 4 <= p["price"] <= 40 for p in spot):
            problems.append("spot price outside 4-40 元/kg")
        fut = macro["futures"]
        for c in fut["curve"]:
            if not 4000 <= c["close"] <= 40000 or c["date"] > today:
                problems.append(f"futures {c['contract']}")
        main_days = [p["date"] for p in fut["main"]]
        if main_days != sorted(set(main_days)) or any(not 4000 <= p["close"] <= 40000 for p in fut["main"]):
            problems.append("futures main series")
        anchor = fut.get("anchor_2027")
        if anchor and not 4 <= anchor["simple_mean_kg"] <= 40:
            problems.append("futures 2027 anchor")
        basis_s = fut.get("basis_series")
        if basis_s is not None:
            b_days = [p["date"] for p in basis_s]
            if b_days != sorted(set(b_days)):
                problems.append("futures basis_series dates")
            for p in basis_s:
                if abs((p["spot_kg"] - p["main_kg"]) - p["basis_kg"]) > 0.003:
                    problems.append(f"futures basis math {p['date']}")
                    break
        cal_s = fut.get("calendar_spread")
        if cal_s is not None:
            c_days = [p["date"] for p in cal_s]
            if c_days != sorted(set(c_days)):
                problems.append("futures calendar_spread dates")
            for p in cal_s:
                if abs((p["far_kg"] - p["near_kg"]) - p["spread_kg"]) > 0.003:
                    problems.append(f"futures calendar_spread math {p['date']}")
                    break
        sow_hist = macro.get("sow_history")
        if sow_hist is not None:
            hm = [p["month"] for p in sow_hist]
            if hm != sorted(set(hm)):
                problems.append("sow_history months not increasing")
            for p in sow_hist:
                if not 2500 <= p["value_wan"] <= 6000:
                    problems.append(f"sow_history {p['month']}: {p['value_wan']} out of range")
                    break
                if p.get("kind") not in ("official", "estimate"):
                    problems.append(f"sow_history {p['month']}: invalid kind")
                    break
        feed = macro.get("feed")
        if isinstance(feed, dict):
            for key, lo, hi in (("corn", 1000.0, 5000.0), ("meal", 1500.0, 8000.0)):
                sub = feed.get(key) or {}
                s = sub.get("series") or []
                f_days = [p["date"] for p in s]
                if f_days != sorted(set(f_days)):
                    problems.append(f"feed {key} dates not increasing")
                if any(not (lo <= p["close"] <= hi) for p in s):
                    problems.append(f"feed {key} price out of range")
        hg = macro.get("hog_grain")
        if isinstance(hg, dict) and hg.get("series"):
            hg_s = hg["series"]
            hg_days = [p["date"] for p in hg_s]
            if hg_days != sorted(set(hg_days)) or hg_days[-1] > today:
                problems.append("hog_grain dates invalid")
            for p in hg_s:
                if not (2.0 <= p["ratio"] <= 20.0) or abs(p["hog_price_kg"] / p["corn_price_kg"] - p["ratio"]) > 0.08:
                    problems.append(f"hog_grain math {p['date']}")
                    break
    except (KeyError, TypeError, ValueError) as exc:
        problems.append(f"macro schema: {exc!r}")
    return problems


def validate_flows(flows, cfg=None):
    """Return a list of schema/range/unit problems in the free `flows` payload. Empty means clean."""
    problems = []
    try:
        if not isinstance(flows, dict):
            return ["flows must be a dict"]
        cr = flows.get("crowding") or {}
        c_series = cr.get("series") or []
        c_days = [r["date"] for r in c_series]
        if c_days != sorted(set(c_days)):
            problems.append("flows crowding dates unsorted/duplicated")
        for r in c_series:
            if not (2000.0 <= r["all_a_yi"] <= 60000.0):
                problems.append(f"flows all_a_yi out of range {r['date']}: {r['all_a_yi']}")
                break
            for k in ("basket_pct", "sector_pct"):
                v = r.get(k)
                if v is not None and not (0.0 <= v <= 30.0):
                    problems.append(f"flows {k} out of range {r['date']}: {v}")
                    break

        for code, info in (flows.get("core_turnover") or {}).items():
            s = info.get("series") or []
            t_days = [r["date"] for r in s]
            if t_days != sorted(set(t_days)):
                problems.append(f"flows turnover dates {code}")
                break
            for r in s:
                if r["amount_cny_yi"] < 0 or (r["turnover_pct"] is not None and not (0.0 <= r["turnover_pct"] <= 100.0)):
                    problems.append(f"flows turnover bounds {code} {r['date']}")
                    break

        mg = flows.get("margin") or {}
        for code, info in (mg.get("by_stock") or {}).items():
            if info.get("status") not in ("ok", "not_eligible", "degraded_cache", "unavailable"):
                problems.append(f"flows margin invalid status {code}: {info.get('status')}")
                continue
            s = info.get("series") or []
            m_days = [r["date"] for r in s]
            if m_days != sorted(set(m_days)):
                problems.append(f"flows margin dates {code}")
                break
            if any(r["rzye_yi"] < 0 for r in s):
                problems.append(f"flows margin negative rzye {code}")
                break

        sb = flows.get("southbound") or {}
        if sb.get("status") in ("ok", "degraded_cache"):
            sb_s = sb.get("series") or []
            sb_days = [r["date"] for r in sb_s]
            if sb_days != sorted(set(sb_days)):
                problems.append("flows southbound dates")
            for r in sb_s:
                if not (0.0 < r["hold_ratio_pct"] <= 100.0) or r["hold_shares"] <= 0:
                    problems.append(f"flows southbound bounds {r['date']}")
                    break
    except (KeyError, TypeError, ValueError) as exc:
        problems.append(f"flows schema: {exc!r}")
    return problems


def validate_payload(data, cfg, now):
    """Independently recompute invariants on the *serialized* public values."""
    validate_config(cfg)
    meta, bench = data["meta"], data["benchmarks"]
    dates = bench["dates"]
    check(
        len(dates) == 366 and dates == sorted(set(dates)) and dates[-1] <= now.date().isoformat(), "calendar"
    )
    check(valid_fx(meta["hkd_cny_rate"]) and meta["hkd_cny_date"] <= now.date().isoformat(), "FX timestamp")
    check(meta["price_basis"] == "qfq" and meta["volume_unit"] == "shares", "units")
    check(0 <= (now.date() - dt.date.fromisoformat(meta["market_date"])).days <= 12, "market watermark")
    for info in meta["sources_status"].values():
        if info["latest_date"]:
            age = (now.date() - dt.date.fromisoformat(info["latest_date"])).days
            check(age > 0 and (age <= 2 or info["status"] == "lagging"), "unsettled/late heat")
    for key, symbol in BENCHMARKS.items():
        b = bench[key]
        check(b["symbol"] == symbol and len(b["close"]) == len(b["adj_close"]) == len(dates), key)
        days = [i for i, x in enumerate(b["adj_close"]) if x is not None]
        check(len(days) >= 220 and dates[days[-1]] == b["latest_date"] == meta["market_date"], f"{key}: date")
        check(b["latest_close"] == b["close"][days[-1]] == b["adj_close"][days[-1]], f"{key}: close")
        chain = [b["adj_close"][i] for i in days]
        check(all(x > 0 for x in chain) and all(abs(y / x - 1) < 0.15 for x, y in zip(chain, chain[1:])), key)
        for n in (1, 5, 20):
            check(abs((chain[-1] / chain[-1 - n] - 1) * 100 - b[f"pct_{n}d"]) < 0.02, f"{key}: {n}D")
    check(bench["is_trading_day"] == [v is not None for v in bench["hs300"]["adj_close"]], "session flags")
    hb = bench["hog_basket"]
    check(len(hb["level"]) == len(dates) and set(hb["members"]) == set(cfg["hog_basket"]["members"]), "hog basket")
    check(all((v is None) or bench["is_trading_day"][i] for i, v in enumerate(hb["level"])), "hog basket sessions")
    check(hb["latest_date"] == meta["market_date"], "hog basket date")
    stocks = {e["entity_id"]: e for e in cfg["entities"] if e["entity_type"] == "stock"}
    universe = data["universe"]
    check([u["entity_id"] for u in universe] == [e["entity_id"] for e in sorted(stocks.values(), key=lambda x: x["display_order"])],
          "universe membership")
    for u in universe:
        e, f = stocks[u["entity_id"]], stocks[u["entity_id"]]["fundamentals"]
        rev = e.get("hog_revenue") or {}
        uid = u["entity_id"]
        check(u["hog_rev_share"] == rev.get("share") and u["report_period"] == f["report_period"]
              and u["pool"] == e.get("pool", "core")
              and u["parent_equity_yi"] == f.get("parent_equity_yi")
              and u["other_equity_tools_yi"] == f.get("other_equity_tools_yi"), f"{uid}: universe passthrough")
        if u["close"] is None:
            check(u["pb"] is None and u["mcap_yi_cny"] is None and u["price_date"] is None, f"{uid}: missing price")
        else:
            fx = meta["hkd_cny_rate"] if e["currency"] == "HKD" else 1.0
            check(abs(u["pb"] - u["close"] * fx / (f.get("bvps_cny") or f["bvps_local"])) < 0.002
                  and abs(u["mcap_yi_cny"] - u["close"] * fx * f["total_shares_yi"]) < 0.01
                  and u["price_date"] <= now.date().isoformat(), f"{uid}: universe valuation")
            if e["currency"] == "CNY":
                check(u["price_date"] <= meta["market_date"]
                      and u["price_stale"] == (u["price_date"] < meta["market_date"]), f"{uid}: universe price date")
        check((u["ret_20d"] is None) == (u["ret_start"] is None), f"{uid}: universe return window")
        check(u["rs_20d_basket"] is None or u["ret_20d"] is not None, f"{uid}: universe relative strength")
        if u["em_rank"] is not None:
            check(1 <= u["em_rank"] <= u["em_pool_size"] and abs(u["em_pct"] - u["em_rank"] / u["em_pool_size"]) < 1e-4
                  and u["em_date"] < now.date().isoformat(), f"{uid}: universe rank")
        if u.get("cash_yi") is not None and u.get("short_debt_yi"):
            exp_r = round(u["cash_yi"] / u["short_debt_yi"], 2)
            check(u.get("cash_short_debt_ratio") is not None and abs(u["cash_short_debt_ratio"] - exp_r) <= 0.02,
                  f"{uid}: universe cash_short_debt_ratio")
        if u.get("cost_stale") or u.get("cost_latest_kg") is None:
            check(u.get("stress_runway_months") is None and u.get("stress_monthly_burn_yi") is None,
                  f"{uid}: universe stale/missing cost leaked into stress_runway_months")
    note = meta["research_note"]
    check(note["as_of"] <= now.date().isoformat() and note["sources"] and note["invalidation"], "research note")
    if data.get("macro") is not None:
        problems = validate_macro(data["macro"], now)
        check(not problems, "macro: " + "; ".join(problems))
    expected = {e["entity_id"]: e for e in cfg["entities"] if is_core(e)}
    check(
        len(data["entities"]) == len(expected)
        and {e["entity_id"] for e in data["entities"]} == set(expected),
        "incomplete entities",
    )
    dy = {}
    for e in data["entities"]:
        code, s, latest = e["tx_quote_code"], e["series"], e["latest"]
        config = expected[e["entity_id"]]
        check(
            all(
                e[k] == config[k]
                for k in ("symbol", "currency", "tx_quote_code", "source_mask", "entity_type")
            ),
            f"{code}: config",
        )
        check(s["dates"] == dates and all(len(arr) == len(dates) for arr in s.values()), f"{code}: alignment")
        sales = e.get("monthly_sales", [])
        months = [r["month"] for r in sales]
        check(months == sorted(set(months)) and all(
            r["heads_wan"] and r["heads_wan"] > 0 and r["notice_date"][:7] > r["month"]
            and r["source"].startswith("https://static.cninfo.com.cn/") for r in sales), f"{code}: monthly sales")
        for i, day in enumerate(dates):
            score, h, rank = s["score"][i], s["h"][i], s["em_rank"][i]
            check(
                (score is None and h is None)
                or (
                    s["coverage"][i] >= 0.59
                    and h is not None
                    and score is not None
                    and 0 <= score <= 100
                    and abs(score - 50 * (1 + math.erf(h / math.sqrt(2)))) < 0.26
                ),
                f"{code}: heat score {day}",
            )
            if rank is not None:
                check(rank > 0 and 0 < s["em_pct"][i] <= 1, f"{code}: rank {day}")
            for k in ("xhs_search", "xhs_user", "xhs_engage", "dy_idx", "dy_search"):
                check(s[k][i] is None or s[k][i] >= 0, f"{code}: negative {k}")
            if s["dy_idx"][i] is not None:
                dy.setdefault(day, []).append(s["dy_idx"][i])
        if latest["heat_date"]:
            i = dates.index(latest["heat_date"])
            check(
                dates[i] < now.date().isoformat()
                and s["score"][i] == latest["score"]
                and s["em_rank"][i] == latest["em_rank"]
                and s["dy_idx"][i] == latest["dy_idx"]
                and s["coverage"][i] == e["coverage"],
                f"{code}: heat date mismatch",
            )
            if latest["em_rank"] is not None:
                check(
                    1 <= latest["em_rank"] <= latest["em_pool_size"]
                    and abs(latest["em_rank"] / latest["em_pool_size"] - latest["em_pct_rank"]) < 0.0001,
                    f"{code}: rank pool",
                )
        for i in range(len(dates)):
            h, mask, rel = s["h"][i], s["mask"][i], s["release"][i]
            check((h is None) == (rel is None) and (h is None or bin(mask).count("1") >= 2), f"{code}: mask {dates[i]}")
            check(mask is None or mask & ~e["full_mask"] == 0, f"{code}: unsupported source in mask {dates[i]}")
            if h is not None:
                parts = [s[k][i] for k in ("contrib_xhs", "contrib_dy", "contrib_em") if s[k][i] is not None]
                check(len(parts) == bin(mask).count("1") and abs(sum(parts) - h) < 0.03, f"{code}: contributions {dates[i]}")
                check(s["first_avail"][i] and s["first_avail"][i][:10] > dates[i], f"{code}: first release {dates[i]}")
        if e["entity_type"] != "stock":
            check(
                s["close"] == bench["hog_sector"]["close"] and latest["rs_20d_sector"] is None, "ETF mapping"
            )
            continue
        valid = [i for i, v in enumerate(s["adj_close"]) if v is not None]
        ext = e.get("pool") == "ext"
        check(len(valid) >= (MIN_EXT_BARS if ext else 200) and dates[valid[-1]] == latest["price_date"],
              f"{code}: short history")
        check(
            latest["close"] == s["close"][valid[-1]] == s["adj_close"][valid[-1]]
            and latest["pct_1d"] == s["pct_chg"][valid[-1]],
            f"{code}: price date mismatch",
        )
        if ext:
            check(all(bench["is_trading_day"][i] for i in valid), f"{code}: sessions outside the calendar")
        elif not code.startswith("hk"):
            check(valid == [i for i, flag in enumerate(bench["is_trading_day"]) if flag], f"{code}: sessions")
        else:
            check(valid == [i for i, flag in enumerate(bench["is_trading_day_hk"]) if flag], f"{code}: HK sessions")
        intra = e.get("intraday_last")
        if intra:
            check(
                intra["trade_date"] <= now.date().isoformat()
                and intra["slots"] == sorted(set(intra["slots"]))
                and len(intra["slots"]) == len(intra["prices"]) == len(intra["pct_chg"])
                and all(p > 0 for p in intra["prices"]),
                f"{code}: intraday data",
            )
            if not code.startswith("hk") and intra["slots"][-1] >= "15:10":
                check(intra["trade_date"] <= latest["price_date"], f"{code}: daily behind EOD")
                if intra["trade_date"] == latest["price_date"]:
                    check(
                        abs(intra["prices"][-1] - latest["close"]) <= 0.006
                        and abs(intra["pct_chg"][-1] - latest["pct_1d"]) <= 0.15,
                        f"{code}: EOD mismatch",
                    )
        for i in valid:
            check(
                s["low"][i]
                <= min(s["open"][i], s["qfq_close"][i])
                <= max(s["open"][i], s["qfq_close"][i])
                <= s["high"][i]
                and abs(s["qfq_close"][i] - s["adj_close"][i]) < 0.006,
                f"{code}: bad candle {dates[i]}",
            )
            vol = s["volume_shares"][i]
            check(vol is None or (type(vol) is int and 0 <= vol < 1e12), f"{code}: volume")
        for i, j in zip(valid, valid[1:]):
            change = (s["adj_close"][j] / s["adj_close"][i] - 1) * 100
            check(
                abs(change) < max_move(code) and abs(change - s["pct_chg"][j]) < 0.05,
                f"{code}: QFQ break {dates[j]}",
            )
        basket = s.get("basket_ex_self", bench["hog_basket"]["level"])
        check(e["in_hog_basket"] == (e["entity_id"] in bench["hog_basket"]["members"]), f"{code}: basket membership")
        for b, field, start, end in (
            (bench["hog_sector"]["adj_close"], "rs_20d_sector", "rs_start", "rs_end"),
            (bench["hs300"]["adj_close"], "rs_20d_hs300", "rs_start", "rs_end"),
            (basket, "rs_20d_basket", "rs_basket_start", "rs_basket_end"),
        ):
            common = [i for i in valid if b[i] is not None]
            x, y = common[-21], common[-1]
            rs = (s["adj_close"][y] / s["adj_close"][x]) / (b[y] / b[x]) - 1
            check(
                abs(rs - latest[field]) < 0.0002
                and latest[start] == dates[x]
                and latest[end] == dates[y],
                f"{code}: {field} inconsistent",
            )
        f, v = config["fundamentals"], e["valuation"]
        fx = meta["hkd_cny_rate"] if e["currency"] == "HKD" else 1.0
        cap = latest["close"] * fx * f["total_shares_yi"]
        pb = latest["close"] * fx / (f.get("bvps_cny") or f["bvps_local"])
        check(
            abs(v["mcap_yi_cny"] - cap) < 0.015
            and abs(v["pb_latest"] - pb) < 0.01
            and v["report_period"] == f["report_period"]
            and v["notice_date"] == f["notice_date"]
            and v["price_date"] == latest["price_date"],
            f"{code}: valuation",
        )
        if f.get("net_debt_yi") is not None:
            check(abs(v["ev_yi_cny"] - cap - f["net_debt_yi"]) < 0.015, f"{code}: EV")
        if f.get("net_debt_yi") is not None and f.get("run_rate_heads_wan"):
            check(abs(v["ev_per_head_yuan"] - (cap + f["net_debt_yi"]) * 1e4 / f["run_rate_heads_wan"]) < 1,
                  f"{code}: EV per head")
        if f.get("cost_latest_kg") is not None and f.get("cost_month"):
            y, m = map(int, f["cost_month"].split("-"))
            month_end = dt.date(y + m // 12, m % 12 + 1, 1) - dt.timedelta(days=1)
            stale = (dt.date.fromisoformat(meta["market_date"]) - month_end).days > 90
            check(v["cost_stale"] == stale, f"{code}: cost staleness")
        elif f.get("cost_latest_kg") is not None:
            check(v["cost_stale"] is True, f"{code}: undated cost must be marked stale")
        if v["cost_stale"] or v.get("cost_latest_kg") is None:
            check(
                all(r.get("est_head_profit_yuan") is None for r in e.get("monthly_sales", [])),
                f"{code}: stale/missing cost leaked into monthly_sales est_head_profit_yuan",
            )
            check(
                v.get("stress_runway_months") is None and v.get("stress_monthly_burn_yi") is None,
                f"{code}: stale/missing cost leaked into stress_runway_months",
            )
        if v.get("cash_yi") is not None and v.get("short_debt_yi"):
            exp_ratio = round(v["cash_yi"] / v["short_debt_yi"], 2)
            check(
                v.get("cash_short_debt_ratio") is not None and abs(v["cash_short_debt_ratio"] - exp_ratio) <= 0.02,
                f"{code}: cash_short_debt_ratio mismatch",
            )
    # Universe vs core entity rs_20d_basket parity (including HK stocks like 02419.HK)
    univ_by_id = {u["entity_id"]: u for u in universe}
    for e in data["entities"]:
        if e["entity_type"] != "stock":
            continue
        u = univ_by_id.get(e["entity_id"])
        e_rs = e["latest"].get("rs_20d_basket")
        u_rs = u.get("rs_20d_basket") if u else None
        if e_rs is not None:
            check(
                u_rs is not None and abs(e_rs - u_rs) < 0.0002,
                f"{e['entity_id']}: universe rs_20d_basket ({u_rs}) != entity ({e_rs})",
            )
    if data.get("flows") is not None:
        flows_probs = validate_flows(data["flows"], cfg)
        check(not flows_probs, f"flows validation: {flows_probs}")
    check(not any(len(vals) >= 2 and max(vals) == 0 for vals in dy.values()), "all-zero Douyin")
    check(meta["sources_status"]["douyin_idx"]["latest_date"] == max(dy, default=None), "Douyin watermark")
    if "heat_observation_date" in meta:
        published = dt.datetime.fromisoformat(meta["updated_at"])
        day = meta["heat_observation_date"]
        check(day == (published.date() - dt.timedelta(days=1)).isoformat(), "heat observation date")
        gaps = heat_gaps(data["entities"], day)
        for key, (_, field, _) in HEAT_SERIES.items():
            info = meta["sources_status"][key]
            check(info["missing_entities"] == gaps[key], f"{key}: missing entity mismatch")
            latest = max((d for e in data["entities"] for d, value in zip(dates, e["series"][field])
                          if value is not None), default=None)
            check(info["latest_date"] == latest and (not latest or latest <= day), f"{key}: source date")
            check(not gaps[key] or info["status"] != "ok", f"{key}: undeclared gaps")
        if day in dates:
            i = dates.index(day)
            for e in data["entities"]:
                s = e["series"]
                for _, field, z in HEAT_SERIES.values():
                    check(s[field][i] is not None or s[z][i] is None, f"{field}: fabricated z")
                count = sum(s[z][i] is not None for _, _, z in HEAT_SERIES.values())
                check(count >= 2 or s["score"][i] is None, "insufficient observations for score")
