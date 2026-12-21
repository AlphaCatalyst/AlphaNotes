"""One price basis per complete history. All timestamps are Asia/Shanghai."""

from __future__ import annotations

import datetime as dt
import json
import math
import re

import pandas as pd


BENCHMARKS = {"sse": "sh.000001", "hs300": "sh.000300", "hog_sector": "sz.159865"}
SINA_DAILY = "https://quotes.sina.cn/cn/api/json_v2.php/CN_MarketDataService.getKLineData"
TX_RAW = "https://web.ifzq.gtimg.cn/appstock/app/kline/kline"


class ClosingPending(ValueError):
    """A not-yet-settled batch must not reach SQLite or the public export."""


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
    check(abs(pct) < (60 if code.startswith("hk") else 15), f"{code}: suspicious change")
    return stamp


def validate_config(cfg):
    check({b["key"]: b["symbol"] for b in cfg["benchmarks"]} == BENCHMARKS, "benchmark mapping")
    ids = set()
    for b in cfg["benchmarks"]:
        check(b["tx_code"] == b["symbol"].replace(".", ""), "benchmark code")
    for e in cfg["entities"]:
        check(e["entity_id"] not in ids, "duplicate entity")
        ids.add(e["entity_id"])
        sym = e["symbol"]
        check(e["tx_quote_code"] == sym.replace(".", ""), f"{sym}: quote code")
        if e["entity_type"] == "sector_kw":
            check(sym == BENCHMARKS["hog_sector"] and not e["source_mask"]["em"], "sector mapping")
            continue
        exchange, code = sym.split(".")
        hk = exchange == "hk"
        check(e["entity_id"] == f"{code}.{exchange.upper()}", f"{sym}: entity code")
        check(e["currency"] == ("HKD" if hk else "CNY"), f"{sym}: currency")
        check(e["em_code"] == ("HK|" + code if hk else exchange.upper() + code), f"{sym}: rank code")
        f = e["fundamentals"]
        bvps = f["bvps_cny" if hk else "bvps_local"]
        check(
            0 <= f["debt_ratio"] <= 1
            and f["run_rate_heads_wan"] > 0
            and f["total_shares_yi"] > 0
            and 0 < f["parent_share"] <= 1
            and math.isfinite(f["net_debt_yi"]),
            f"{sym}: fundamentals",
        )
        check(
            math.isclose(bvps * f["total_shares_yi"], f["parent_equity_yi"], rel_tol=0.01),
            f"{sym}: BVPS/share units",
        )
    check(len(ids) == 9 and sum(e["entity_type"] == "stock" for e in cfg["entities"]) == 7, "universe")


def fetch_history(session, code, now, archive):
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
    check(isinstance(rows, list) and len(rows) >= 250, f"{code}: short daily response")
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
                abs(pct) < (60 if code.startswith("hk") else 15)
                and bar["pct_chg"] is not None
                and abs(pct - bar["pct_chg"]) < 0.025,
                f"{code} {day}: adjustment/change discontinuity {pct:.3f}%",
            )
        previous_date, previous = day, adj
    check(previous and math.isclose(close, adj, rel_tol=1e-7), f"{code}: latest QFQ not anchored")


def verify_batch(snapshot, quotes, now, *, require_close=False):
    """Reject the entire batch before an UPSERT if any series is inconsistent."""
    trading = [r["trade_date"] for r in snapshot["sh000300"]]
    check(len(trading) >= 250, "short benchmark history")
    for code, rows in snapshot.items():
        validate_bars(code, rows, now)
        hk = code.startswith("hk")
        settled = now.time() >= (dt.time(16, 10) if hk else dt.time(15, 5))
        last = rows[-1]
        dates = [r["trade_date"] for r in rows]
        check(
            len(rows) >= 250 and (now.date() - dt.date.fromisoformat(dates[-1])).days <= 12,
            f"{code}: stale history",
        )
        if not hk:
            check(dates[-242:] == trading[-242:], f"{code}: incomplete common sessions")
        q = quotes[code]
        stamp = validate_quote(code, q, now)
        if require_close:
            # A delayed HK quote may still be pre-auction at 16:20. Check
            # the exchange timestamp in addition to the wall clock and bar.
            if (now.time() < dt.time(16, 30) or stamp.date() != now.date()
                    or stamp.time() < (dt.time(16, 8) if hk else dt.time(15))):
                raise ClosingPending(f"{code}: closing quote not settled: {stamp}")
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
    expected = {e["entity_id"]: e for e in cfg["entities"]}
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
        if e["entity_type"] != "stock":
            check(
                s["close"] == bench["hog_sector"]["close"] and latest["rs_20d_sector"] is None, "ETF mapping"
            )
            continue
        valid = [i for i, v in enumerate(s["adj_close"]) if v is not None]
        check(len(valid) >= 200 and dates[valid[-1]] == latest["price_date"], f"{code}: short history")
        check(
            latest["close"] == s["close"][valid[-1]] == s["adj_close"][valid[-1]]
            and latest["pct_1d"] == s["pct_chg"][valid[-1]],
            f"{code}: price date mismatch",
        )
        if not code.startswith("hk"):
            check(valid == [i for i, flag in enumerate(bench["is_trading_day"]) if flag], f"{code}: sessions")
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
                abs(change) < (60 if code.startswith("hk") else 15) and abs(change - s["pct_chg"][j]) < 0.05,
                f"{code}: QFQ break {dates[j]}",
            )
        for key, field in (("hog_sector", "rs_20d_sector"), ("hs300", "rs_20d_hs300")):
            b = bench[key]["adj_close"]
            common = [i for i in valid if b[i] is not None]
            x, y = common[-21], common[-1]
            rs = (s["adj_close"][y] / s["adj_close"][x]) / (b[y] / b[x]) - 1
            check(
                abs(rs - latest[field]) < 0.0002
                and latest["rs_start"] == dates[x]
                and latest["rs_end"] == dates[y],
                f"{code}: {field} inconsistent",
            )
        f, v = config["fundamentals"], e["valuation"]
        fx = meta["hkd_cny_rate"] if e["currency"] == "HKD" else 1.0
        cap = latest["close"] * fx * f["total_shares_yi"]
        pb = latest["close"] * fx / (f.get("bvps_cny") or f["bvps_local"])
        check(
            abs(v["mcap_yi_cny"] - cap) < 0.015
            and abs(v["pb_latest"] - pb) < 0.01
            and abs(v["ev_yi_cny"] - cap - f["net_debt_yi"]) < 0.015
            and abs(v["ev_per_head_yuan"] - (cap + f["net_debt_yi"]) * 1e4 / f["run_rate_heads_wan"]) < 1,
            f"{code}: valuation",
        )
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
