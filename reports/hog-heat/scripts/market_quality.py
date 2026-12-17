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
        check(0 <= f["debt_ratio"] <= 1 and f["run_rate_heads_wan"] > 0 and f["total_shares_yi"] > 0
              and 0 < f["parent_share"] <= 1 and math.isfinite(f["net_debt_yi"]), f"{sym}: fundamentals")
        check(math.isclose(bvps * f["total_shares_yi"], f["parent_equity_yi"], rel_tol=.01),
              f"{sym}: BVPS/share units")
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
        r = session.get(SINA_DAILY, params={"symbol": code, "scale": 240, "ma": "no", "datalen": 500}, timeout=12)
        r.raise_for_status()
        rows = r.json()
    archive(code, rows)
    check(isinstance(rows, list) and len(rows) >= 250, f"{code}: short daily response")
    df = pd.DataFrame(rows).rename(columns={"day": "trade_date", "volume": "volume_shares"})
    for field in ("open", "close", "high", "low", "volume_shares"):
        df[field] = pd.to_numeric(df[field], errors="raise")
    # EOD is scheduled before Hong Kong closes: a partial HK bar isn't a close.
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
        check(len(factors) == int(data["total"]) and all(math.isfinite(v) and v > 0 for v in factors.values()),
              f"{code}: incomplete factors")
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
        check(day == date.isoformat() and previous_date < day and date.weekday() < 5 and date <= now.date(),
              f"{code}: bad trading date {day}")
        o, h, low, close, adj = (bar[k] for k in ("open", "high", "low", "close", "adj_close"))
        check(all(v is not None and math.isfinite(v) and v > 0 for v in (o, h, low, close, adj))
              and low <= min(o, close) <= max(o, close) <= h, f"{code} {day}: OHLC")
        vol = bar.get("volume_shares")
        if vol is not None:
            check(0 <= vol < 1e13 and float(vol).is_integer(), f"{code} {day}: volume")
        if previous is not None:
            pct = (adj / previous - 1) * 100
            check(abs(pct) < (60 if code.startswith("hk") else 15)
                  and bar["pct_chg"] is not None and abs(pct - bar["pct_chg"]) < .025,
                  f"{code} {day}: adjustment/change discontinuity {pct:.3f}%")
        previous_date, previous = day, adj
    check(previous and math.isclose(close, adj, rel_tol=1e-7), f"{code}: latest QFQ not anchored")


def verify_batch(snapshot, quotes, now):
    """Reject the entire batch before an UPSERT if any series is inconsistent."""
    trading = [r["trade_date"] for r in snapshot["sh000300"]]
    check(len(trading) >= 250, "short benchmark history")
    for code, rows in snapshot.items():
        validate_bars(code, rows, now)
        hk = code.startswith("hk")
        settled = now.time() >= (dt.time(16, 10) if hk else dt.time(15, 5))
        last = rows[-1]
        dates = [r["trade_date"] for r in rows]
        check(len(rows) >= 250 and (now.date() - dt.date.fromisoformat(dates[-1])).days <= 12,
              f"{code}: stale history")
        if not hk:
            check(dates[-242:] == trading[-242:], f"{code}: incomplete common sessions")
        q = quotes[code]
        stamp = validate_quote(code, q, now)
        if stamp.date() == now.date() and not settled:
            # A forming session can only confirm yesterday's close (except ex dates).
            check(last["trade_date"] < stamp.date().isoformat(), f"{code}: unsettled session")
            continue
        check(dates[-1] == stamp.date().isoformat(), f"{code}: quote/day mismatch")
        check(abs(last["close"] - q["price"]) <= 0.006, f"{code}: close mismatch")
        check(abs(last["pct_chg"] - q["pct_chg"]) <= .15, f"{code}: change mismatch")
        if q.get("volume_shares") and last.get("volume_shares"):
            check(math.isclose(q["volume_shares"], last["volume_shares"], rel_tol=.03, abs_tol=100),
                  f"{code}: volume unit mismatch")
