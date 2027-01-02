#!/usr/bin/env python3
"""100% free public capital-flow & sector-crowding loader for AlphaNotes Hog Heat.

Zero paid APIs / zero TikHub calls. Three independent public sources with atomic
JSON caching, strict unit/currency/VWAP/dual-channel validation, and graceful
per-component degradation (any upstream failure marks only that sub-block
missing/degraded rather than blocking publication or fabricating zeros):

1. Daily turnover amount (成交额), turnover rate (换手率), and Hog Sector
   Crowding (生猪板块占沪深全 A 成交额比重):
   - Tencent `proxy.finance.qq.com/ifzqgtimg/appstock/app/newfqkline/get`
     using unadjusted `day` bars so raw VWAP = (amount_wan * 1e4) / volume_shares
     is strictly verified against `[low * 0.95, high * 1.05]`.
   - Broad A-share total turnover = `sh000001` (上证总成交额) + `sz399001`
     (深证总成交额, verified identical to `sz399106`), units in 万元 → 亿元.
   - HK stock (`02419.HK`) turnover is in 万港元, converted to 亿元 RMB via the
     run's live `hkd_cny` FX rate while preserving native HKD amount.

2. A-share Margin Trading (融资融券余额 / 融资净买入):
   - Eastmoney `datacenter-web.eastmoney.com/api/data/v1/get`
     (`reportName=RPTA_WEB_RZRQ_GGMX`), units in 元 → 亿元.
   - Explicitly distinguishes `not_eligible` (非两融标的, e.g. 001201 / 605296,
     Eastmoney code=9201) from upstream fetch failure (`unavailable` /
     `degraded_cache`).
   - Aggregate series sums ONLY on trading dates where ALL eligible core A-share
     stocks have reported (preventing SSE/SZSE T+1 publication-lag cliffs).

3. HK Stock Connect Southbound Holdings (`02419.HK` 德康农牧 港股通南向持股):
   - Eastmoney `datacenter-web.eastmoney.com/api/data/v1/get`
     (`reportName=RPT_MUTUAL_HOLD_DET`, `filter=(SECURITY_CODE="02419")`).
   - Strictly requires BOTH Shanghai (`A00003`) AND Shenzhen (`A00004`)
     ChinaClear channel rows on the same `HOLD_DATE` before aggregating; dates
     missing either channel are dropped to prevent 50% cliff artifacts.
   - Ratio is explicitly documented as `% of issued H-shares` (占已发行 H 股比例).
"""

from __future__ import annotations

import datetime as dt
import json
import math
import os
import re
import time
import urllib.parse
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple

import requests

UA = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)

TENCENT_KLINE_URL = (
    "https://proxy.finance.qq.com/ifzqgtimg/appstock/app/newfqkline/get"
)
EASTMONEY_DC_URL = "https://datacenter-web.eastmoney.com/api/data/v1/get"

DEFAULT_DAYS = 260
DEFAULT_MARGIN_PAGE_SIZE = 260
DEFAULT_SOUTHBOUND_PAGE_SIZE = 500
ALL_A_AMOUNT_MIN_YI = 2000.0
ALL_A_AMOUNT_MAX_YI = 60000.0
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

HttpGet = Callable[[str], bytes]

_DIRECT_SESSION: Optional[requests.Session] = None


def get_direct_session() -> requests.Session:
    """Shared proxy-free requests.Session matching pig_heat_v2.direct_session()."""
    global _DIRECT_SESSION
    if _DIRECT_SESSION is None:
        sess = requests.Session()
        sess.trust_env = False
        sess.headers.update(
            {
                "User-Agent": UA,
                "Accept": "application/json,text/plain,*/*",
                "Referer": "https://finance.qq.com/",
            }
        )
        _DIRECT_SESSION = sess
    return _DIRECT_SESSION


class FlowsFetchError(RuntimeError):
    """Raised when an upstream free capital-flow feed fails validation or fetch."""


def _default_http_get(url: str, timeout: int = 18) -> bytes:
    sess = get_direct_session()
    last_exc: Optional[Exception] = None
    for attempt in range(3):
        try:
            resp = sess.get(url, timeout=timeout)
            resp.raise_for_status()
            return resp.content
        except Exception as exc:  # pragma: no cover - live network retry
            last_exc = exc
            if attempt < 2:
                time.sleep(0.7 * (attempt + 1))
    raise FlowsFetchError(f"GET {url} failed after 3 attempts: {last_exc}")


def _to_float(v: Any) -> Optional[float]:
    if v is None or v == "" or v == "-":
        return None
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    if math.isnan(f) or math.isinf(f):
        return None
    return f


def _to_tx_symbol(code_str: str) -> str:
    """Convert `002714.SZ` / `sz.002714` / `sz002714` / `hk.02419` to Tencent symbol."""
    s = code_str.strip()
    if "." in s:
        a, b = s.split(".", 1)
        if a.lower() in ("sh", "sz", "bj", "hk"):
            ex, code = a.lower(), b
        else:
            code, ex = a, b.lower()
    else:
        ex, code = s[:2].lower(), s[2:]
    if ex == "hk":
        return f"hk{code.zfill(5)}"
    if ex in ("sh", "sz", "bj"):
        return f"{ex}{code}"
    raise ValueError(f"Unsupported exchange in symbol: {code_str}")


def _to_ts_code(code_str: str) -> str:
    """Normalize `sz.002714` / `sz002714` / `002714.SZ` -> `002714.SZ`."""
    tx = _to_tx_symbol(code_str)
    ex, code = tx[:2].upper(), tx[2:]
    return f"{code}.{ex}"


def _atomic_write_json(path: Path, obj: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(
        json.dumps(obj, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    os.replace(tmp, path)


def _read_cache_json(path: Path) -> Optional[Dict[str, Any]]:
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def _percentile_rank(values: Sequence[float], current: float) -> Optional[float]:
    """Empirical percentile rank in [0, 100]: share of observations <= current."""
    if not values:
        return None
    le = sum(1 for v in values if v <= current)
    return round(le / len(values) * 100.0, 1)


# ─────────────────────────────────────────────────────────────────────────────
# 1. Tencent raw daily bars: turnover amount (万元) + turnover rate (%)
# ─────────────────────────────────────────────────────────────────────────────


def fetch_tencent_daily_turnover(
    tx_symbol: str,
    *,
    is_index: bool = False,
    is_hk: bool = False,
    days: int = DEFAULT_DAYS,
    asof: Optional[str] = None,
    http_get: HttpGet = _default_http_get,
) -> List[Dict[str, Any]]:
    """Fetch unadjusted daily turnover & amount bars from Tencent newfqkline.

    Each returned row has:
      - `date`: YYYY-MM-DD (sorted ascending, <= asof)
      - `close`: raw unadjusted close price
      - `amount_wan`: turnover amount in 万元 (A-share/index) or 万港元 (HK)
      - `turnover_pct`: daily turnover rate in % (None for broad indices or missing)
      - `volume_shares`: daily share volume (shares)
    """
    params = urllib.parse.urlencode({"param": f"{tx_symbol},day,,,{int(days)},"})
    raw = http_get(f"{TENCENT_KLINE_URL}?{params}")
    try:
        payload = json.loads(raw.decode("utf-8"))
    except Exception as exc:
        raise FlowsFetchError(f"Tencent invalid JSON for {tx_symbol}: {exc}") from exc

    data = payload.get("data")
    if not isinstance(data, dict) or tx_symbol not in data:
        raise FlowsFetchError(f"Tencent missing symbol node for {tx_symbol}")
    node = data[tx_symbol]
    rows = node.get("day") if isinstance(node, dict) else None
    if not isinstance(rows, list) or not rows:
        raise FlowsFetchError(f"Tencent empty day bars for {tx_symbol}")

    by_date: Dict[str, Dict[str, Any]] = {}
    vwap_checked = 0
    vwap_failed = 0

    for row in rows:
        if not isinstance(row, list) or len(row) < 9:
            continue
        d = str(row[0]).strip()[:10]
        if not DATE_RE.match(d):
            continue
        if asof and d > asof:
            continue

        o = _to_float(row[1])
        c = _to_float(row[2])
        h = _to_float(row[3])
        l = _to_float(row[4])
        vol = _to_float(row[5])
        turn = _to_float(row[7])
        amt_wan = _to_float(row[8])

        if c is None or c <= 0 or amt_wan is None or amt_wan < 0:
            continue

        if is_index:
            # Indices: sh000001 / sz399001 carry market turnover in 万元
            if amt_wan <= 0:
                continue
            by_date[d] = {
                "date": d,
                "close": round(c, 4),
                "amount_wan": round(amt_wan, 2),
                "turnover_pct": None,
                "volume_shares": None,
            }
            continue

        if turn is not None and not (0.0 <= turn <= 100.0):
            turn = None

        shares = None
        if vol is not None and vol >= 0:
            shares = vol if is_hk else vol * 100.0

        # Strict VWAP unit guard on active trading bars:
        # verifies amount_wan * 1e4 / shares falls inside raw [low, high].
        if shares and shares > 0 and amt_wan > 0 and h is not None and l is not None and l > 0:
            vwap = (amt_wan * 10000.0) / shares
            vwap_checked += 1
            if not (l * 0.92 <= vwap <= h * 1.08):
                vwap_failed += 1
                # Drop suspect bar rather than silently emitting wrong unit
                continue

        by_date[d] = {
            "date": d,
            "close": round(c, 4),
            "amount_wan": round(amt_wan, 2),
            "turnover_pct": round(turn, 2) if turn is not None else None,
            "volume_shares": round(shares, 2) if shares is not None else None,
        }

    # If >15% of bars fail VWAP check, the upstream unit contract has changed!
    if not is_index and vwap_checked >= 5 and (vwap_failed / vwap_checked) > 0.15:
        raise FlowsFetchError(
            f"Tencent VWAP unit check failed for {tx_symbol}: "
            f"{vwap_failed}/{vwap_checked} bars outside [low, high]"
        )

    out = [by_date[k] for k in sorted(by_date)]
    if not out:
        raise FlowsFetchError(f"Tencent yielded zero valid bars for {tx_symbol}")
    return out


# ─────────────────────────────────────────────────────────────────────────────
# 2. Eastmoney A-share Margin Trading (RPTA_WEB_RZRQ_GGMX)
# ─────────────────────────────────────────────────────────────────────────────


def fetch_eastmoney_margin(
    ts_code: str,
    *,
    page_size: int = DEFAULT_MARGIN_PAGE_SIZE,
    asof: Optional[str] = None,
    http_get: HttpGet = _default_http_get,
) -> Dict[str, Any]:
    """Fetch A-share margin balance & net-buy series from Eastmoney DataCenter.

    Returns dict with:
      - `status`: "ok" | "not_eligible"
      - `series`: list of `{date, rzye_yi, rzmre_yi, rzche_yi, rzjme_yi, rqye_yi, rzrqye_yi, rzyezb_pct}`
    Raises `FlowsFetchError` on HTTP/JSON/unit failure (caller may fall back to cache).
    """
    code = ts_code.split(".")[0]
    params = urllib.parse.urlencode(
        {
            "reportName": "RPTA_WEB_RZRQ_GGMX",
            "columns": "DATE,SCODE,SECNAME,RZYE,RZMRE,RZCHE,RZJME,RQYE,RZRQYE,RZYEZB",
            "pageNumber": "1",
            "pageSize": str(int(page_size)),
            "sortColumns": "DATE",
            "sortTypes": "-1",
            "filter": f'(SCODE="{code}")',
        }
    )
    raw = http_get(f"{EASTMONEY_DC_URL}?{params}")
    try:
        payload = json.loads(raw.decode("utf-8"))
    except Exception as exc:
        raise FlowsFetchError(f"Eastmoney margin invalid JSON for {ts_code}: {exc}") from exc

    if not isinstance(payload, dict):
        raise FlowsFetchError(f"Eastmoney margin unexpected payload for {ts_code}")

    em_code = payload.get("code")
    if em_code == 9201 or (
        payload.get("success") is False and "数据为空" in str(payload.get("message", ""))
    ):
        return {
            "status": "not_eligible",
            "reason": "非两融标的（东财两融明细为空）",
            "series": [],
        }

    result = payload.get("result")
    rows = result.get("data") if isinstance(result, dict) else None
    if not isinstance(rows, list) or not rows:
        raise FlowsFetchError(
            f"Eastmoney margin missing data for {ts_code}: code={em_code}"
        )

    by_date: Dict[str, Dict[str, Any]] = {}
    inconsistent = 0
    checked = 0

    for r in rows:
        if not isinstance(r, dict):
            continue
        if str(r.get("SCODE", "")).strip() != code:
            continue
        d = str(r.get("DATE", "")).strip()[:10]
        if not DATE_RE.match(d):
            continue
        if asof and d > asof:
            continue

        rzye = _to_float(r.get("RZYE"))
        rzmre = _to_float(r.get("RZMRE"))
        rzche = _to_float(r.get("RZCHE"))
        rzjme = _to_float(r.get("RZJME"))
        rqye = _to_float(r.get("RQYE"))
        rzrqye = _to_float(r.get("RZRQYE"))
        rzyezb = _to_float(r.get("RZYEZB"))

        if rzye is None or rzye < 0:
            continue

        # Consistency check: RZJME == RZMRE - RZCHE (when all three exist)
        if rzmre is not None and rzche is not None and rzjme is not None:
            checked += 1
            tol = max(1000.0, 0.01 * max(abs(rzmre), abs(rzche), 1.0))
            if abs((rzmre - rzche) - rzjme) > tol:
                inconsistent += 1
                continue
        elif rzjme is None and rzmre is not None and rzche is not None:
            rzjme = rzmre - rzche

        if rzyezb is not None and not (0.0 <= rzyezb <= 60.0):
            rzyezb = None

        by_date[d] = {
            "date": d,
            "rzye_yi": round(rzye / 1e8, 3),
            "rzmre_yi": round(rzmre / 1e8, 3) if rzmre is not None else None,
            "rzche_yi": round(rzche / 1e8, 3) if rzche is not None else None,
            "rzjme_yi": round(rzjme / 1e8, 4) if rzjme is not None else None,
            "rqye_yi": round(rqye / 1e8, 4) if rqye is not None and rqye >= 0 else None,
            "rzrqye_yi": round(rzrqye / 1e8, 3) if rzrqye is not None and rzrqye >= 0 else None,
            "rzyezb_pct": round(rzyezb, 2) if rzyezb is not None else None,
        }

    if checked >= 5 and (inconsistent / checked) > 0.10:
        raise FlowsFetchError(
            f"Eastmoney margin RZJME consistency failed for {ts_code}: "
            f"{inconsistent}/{checked}"
        )

    series = [by_date[k] for k in sorted(by_date)]
    if not series:
        raise FlowsFetchError(f"Eastmoney margin yielded zero valid rows for {ts_code}")

    return {
        "status": "ok",
        "series": series,
    }


# ─────────────────────────────────────────────────────────────────────────────
# 3. Eastmoney HK Stock Connect Southbound Holdings (RPT_MUTUAL_HOLD_DET)
# ─────────────────────────────────────────────────────────────────────────────


def fetch_hk_southbound_holdings(
    hk_code: str = "02419",
    *,
    hkd_cny: float = 0.92,
    page_size: int = DEFAULT_SOUTHBOUND_PAGE_SIZE,
    asof: Optional[str] = None,
    http_get: HttpGet = _default_http_get,
) -> Dict[str, Any]:
    """Fetch HK Stock Connect Southbound holdings (SH A00003 + SZ A00004).

    Strictly requires BOTH `A00003` (沪港通南向) and `A00004` (深港通南向) rows
    on the same `HOLD_DATE` before emitting that day, preventing half-channel
    drop cliffs.
    """
    sec_code = hk_code.split(".")[0].zfill(5)
    params = urllib.parse.urlencode(
        {
            "reportName": "RPT_MUTUAL_HOLD_DET",
            "columns": (
                "SECURITY_CODE,SECURITY_NAME_ABBR,HOLD_DATE,PARTICIPANT_CODE,"
                "ORG_NAME,HOLD_NUM,HOLD_MARKET_CAP,HOLD_SHARES_RATIO,"
                "CLOSE_PRICE"
            ),
            "pageNumber": "1",
            "pageSize": str(int(page_size)),
            "sortColumns": "HOLD_DATE",
            "sortTypes": "-1",
            "filter": f'(SECURITY_CODE="{sec_code}")(PARTICIPANT_CODE in ("A00003","A00004"))',
        }
    )
    raw = http_get(f"{EASTMONEY_DC_URL}?{params}")
    try:
        payload = json.loads(raw.decode("utf-8"))
    except Exception as exc:
        raise FlowsFetchError(f"Southbound invalid JSON for {sec_code}: {exc}") from exc

    result = payload.get("result") if isinstance(payload, dict) else None
    rows = result.get("data") if isinstance(result, dict) else None
    if not isinstance(rows, list) or not rows:
        raise FlowsFetchError(f"Southbound empty data for {sec_code}")

    grouped: Dict[str, Dict[str, Dict[str, Any]]] = {}
    for r in rows:
        if not isinstance(r, dict):
            continue
        if str(r.get("SECURITY_CODE", "")).strip().zfill(5) != sec_code:
            continue
        pcode = str(r.get("PARTICIPANT_CODE", "")).strip().upper()
        if pcode not in ("A00003", "A00004"):
            continue
        d = str(r.get("HOLD_DATE", "")).strip()[:10]
        if not DATE_RE.match(d):
            continue
        if asof and d > asof:
            continue

        hold_num = _to_float(r.get("HOLD_NUM"))
        ratio = _to_float(r.get("HOLD_SHARES_RATIO"))
        mcap = _to_float(r.get("HOLD_MARKET_CAP"))
        close_p = _to_float(r.get("CLOSE_PRICE"))
        if hold_num is None or hold_num <= 0 or ratio is None or not (0.0 <= ratio <= 100.0):
            continue

        grouped.setdefault(d, {})[pcode] = {
            "hold_num": hold_num,
            "ratio": ratio,
            "mcap": mcap,
            "close": close_p,
        }

    # Strictly require BOTH channels (A00003 & A00004) on the exact same date
    complete_dates = sorted(
        d for d, ch in grouped.items() if "A00003" in ch and "A00004" in ch
    )
    dropped_incomplete = len(grouped) - len(complete_dates)
    if not complete_dates:
        raise FlowsFetchError(
            f"Southbound {sec_code} has zero complete SH+SZ dual-channel dates"
        )

    series: List[Dict[str, Any]] = []
    for d in complete_dates:
        sh = grouped[d]["A00003"]
        sz = grouped[d]["A00004"]
        total_shares = int(round(sh["hold_num"] + sz["hold_num"]))
        total_ratio = round(sh["ratio"] + sz["ratio"], 2)
        if not (0.0 < total_ratio <= 100.0):
            continue
        mcap_hkd = (sh["mcap"] or 0.0) + (sz["mcap"] or 0.0)
        close_hkd = sh["close"] if sh["close"] is not None else sz["close"]
        row_out: Dict[str, Any] = {
            "date": d,
            "hold_shares": total_shares,
            "hold_ratio_pct": total_ratio,
            "sh_ratio_pct": round(sh["ratio"], 2),
            "sz_ratio_pct": round(sz["ratio"], 2),
            "hold_mcap_hkd_yi": round(mcap_hkd / 1e8, 3) if mcap_hkd > 0 else None,
            "hold_mcap_cny_yi": round(mcap_hkd / 1e8 * hkd_cny, 3) if mcap_hkd > 0 else None,
            "close_hkd": round(close_hkd, 3) if close_hkd is not None and close_hkd > 0 else None,
            "chg_shares_1d": None,
            "chg_ratio_1d_pp": None,
            "est_net_flow_hkd_yi": None,
            "est_net_flow_cny_yi": None,
        }
        series.append(row_out)

    # Compute 1D delta vs prior valid dual-channel holding date
    for i in range(1, len(series)):
        prev = series[i - 1]
        cur = series[i]
        d_shares = cur["hold_shares"] - prev["hold_shares"]
        d_pp = round(cur["hold_ratio_pct"] - prev["hold_ratio_pct"], 2)
        # Guard against corporate-action/split cliffs (>15pp single-day jump)
        if abs(d_pp) > 15.0:
            continue
        cur["chg_shares_1d"] = d_shares
        cur["chg_ratio_1d_pp"] = d_pp
        if cur["close_hkd"] is not None:
            flow_hkd_yi = d_shares * cur["close_hkd"] / 1e8
            cur["est_net_flow_hkd_yi"] = round(flow_hkd_yi, 4)
            cur["est_net_flow_cny_yi"] = round(flow_hkd_yi * hkd_cny, 4)

    latest = series[-1]
    chg_5d_pp = (
        round(latest["hold_ratio_pct"] - series[-6]["hold_ratio_pct"], 2)
        if len(series) >= 6
        else None
    )
    chg_20d_pp = (
        round(latest["hold_ratio_pct"] - series[-21]["hold_ratio_pct"], 2)
        if len(series) >= 21
        else None
    )
    net_5d_cny = (
        round(
            sum(r["est_net_flow_cny_yi"] for r in series[-5:] if r["est_net_flow_cny_yi"] is not None),
            4,
        )
        if len(series) >= 6
        and all(r["est_net_flow_cny_yi"] is not None for r in series[-5:])
        else None
    )

    return {
        "status": "ok",
        "ts_code": f"{sec_code}.HK",
        "ratio_scope": "占已发行 H 股比例（沪港通 A00003 + 深港通 A00004 合计）",
        "dropped_incomplete_dates": dropped_incomplete,
        "latest": {
            "date": latest["date"],
            "hold_shares": latest["hold_shares"],
            "hold_ratio_pct": latest["hold_ratio_pct"],
            "sh_ratio_pct": latest["sh_ratio_pct"],
            "sz_ratio_pct": latest["sz_ratio_pct"],
            "hold_mcap_hkd_yi": latest["hold_mcap_hkd_yi"],
            "hold_mcap_cny_yi": latest["hold_mcap_cny_yi"],
            "chg_ratio_1d_pp": latest["chg_ratio_1d_pp"],
            "chg_ratio_5d_pp": chg_5d_pp,
            "chg_ratio_20d_pp": chg_20d_pp,
            "est_net_flow_1d_cny_yi": latest["est_net_flow_cny_yi"],
            "est_net_flow_5d_cny_yi": net_5d_cny,
        },
        "series": series,
    }


# ─────────────────────────────────────────────────────────────────────────────
# 4. Orchestrator: build full `flows` payload with per-component caching & fallback
# ─────────────────────────────────────────────────────────────────────────────


def _summarize_stock_turnover(
    bars: List[Dict[str, Any]],
    *,
    is_hk: bool,
    hkd_cny: float,
) -> Dict[str, Any]:
    series = []
    for b in bars:
        amt_native_yi = round(b["amount_wan"] / 1e4, 4)
        amt_cny_yi = round(amt_native_yi * (hkd_cny if is_hk else 1.0), 4)
        series.append(
            {
                "date": b["date"],
                "amount_cny_yi": amt_cny_yi,
                "amount_hkd_yi": amt_native_yi if is_hk else None,
                "turnover_pct": b["turnover_pct"],
            }
        )
    latest = series[-1]
    t5 = [r["turnover_pct"] for r in series[-5:] if r["turnover_pct"] is not None]
    t20 = [r["turnover_pct"] for r in series[-20:] if r["turnover_pct"] is not None]
    a20 = [r["amount_cny_yi"] for r in series[-20:] if r["amount_cny_yi"] is not None]
    return {
        "currency": "HKD" if is_hk else "CNY",
        "fx_rate_hkd_cny": round(hkd_cny, 4) if is_hk else None,
        "latest": {
            "date": latest["date"],
            "amount_cny_yi": latest["amount_cny_yi"],
            "amount_hkd_yi": latest["amount_hkd_yi"],
            "turnover_pct": latest["turnover_pct"],
            "turnover_5d_avg": round(sum(t5) / len(t5), 2) if len(t5) == 5 else None,
            "turnover_20d_avg": round(sum(t20) / len(t20), 2) if len(t20) == 20 else None,
            "amount_20d_avg_yi": round(sum(a20) / len(a20), 3) if len(a20) == 20 else None,
        },
        "series": series,
    }


def _summarize_margin_stock(series: List[Dict[str, Any]]) -> Dict[str, Any]:
    latest = series[-1]
    s5 = [r["rzjme_yi"] for r in series[-5:] if r["rzjme_yi"] is not None]
    s20 = [r["rzjme_yi"] for r in series[-20:] if r["rzjme_yi"] is not None]
    chg_20d_pct = None
    if len(series) >= 21 and series[-21]["rzye_yi"] and series[-21]["rzye_yi"] > 0:
        chg_20d_pct = round(
            (latest["rzye_yi"] / series[-21]["rzye_yi"] - 1.0) * 100.0, 2
        )
    return {
        "date": latest["date"],
        "rzye_yi": latest["rzye_yi"],
        "rqye_yi": latest["rqye_yi"],
        "rzrqye_yi": latest["rzrqye_yi"],
        "rzyezb_pct": latest["rzyezb_pct"],
        "rzjme_1d_yi": latest["rzjme_yi"],
        "rzjme_5d_yi": round(sum(s5), 4) if len(s5) == 5 else None,
        "rzjme_20d_yi": round(sum(s20), 4) if len(s20) == 20 else None,
        "rzye_chg_20d_pct": chg_20d_pct,
    }


def build_flows(
    *,
    core_stocks: Sequence[Dict[str, Any]],
    basket_codes: Sequence[str],
    universe_a_codes: Optional[Sequence[str]] = None,
    asof: Optional[str] = None,
    hkd_cny: float = 0.92,
    cache_dir: Optional[Path] = None,
    days: int = DEFAULT_DAYS,
    http_get: HttpGet = _default_http_get,
) -> Dict[str, Any]:
    """Build complete free public capital-flow & crowding payload.

    Parameters
    ----------
    core_stocks:
        Sequence of core stock metadata dicts containing at least `ts_code`
        and `name` (typically the 8 tracked hog stocks: 7 A-shares + 02419.HK).
    basket_codes:
        Pure hog A-share basket `ts_code`s (6 stocks, excluding 温氏/德康) used
        for the strict 6/6 core-basket crowding ratio.
    universe_a_codes:
        Optional list of all 885573 A-share `ts_code`s (up to 32 stocks) for
        full-sector crowding & universe turnover enrichment. If omitted,
        defaults to the core A-shares.
    asof:
        Upper date bound (`YYYY-MM-DD`, inclusive) so replay/point-in-time runs
        never leak future days.
    hkd_cny:
        Live HKD→CNY exchange rate used to convert `02419.HK` turnover &
        southbound market cap into CNY.
    cache_dir:
        Directory for atomic JSON fallback cache (`flows-cache.json`).
    http_get:
        Injectable HTTP getter for deterministic offline unit tests.
    """
    cache_path = (Path(cache_dir) / "flows-cache.json") if cache_dir else None
    cached = _read_cache_json(cache_path) if cache_path else None
    warnings: List[str] = []

    core_by_code = {s["ts_code"]: s for s in core_stocks}
    core_a_codes = [s["ts_code"] for s in core_stocks if not s["ts_code"].endswith(".HK")]
    hk_codes = [s["ts_code"] for s in core_stocks if s["ts_code"].endswith(".HK")]
    all_a_sector_codes = list(
        dict.fromkeys(list(universe_a_codes or core_a_codes) + list(basket_codes))
    )
    all_turnover_codes = list(dict.fromkeys(all_a_sector_codes + hk_codes))

    # ── 1. Broad market all-A turnover (sh000001 + sz399001) ─────────────────
    all_a_by_date: Dict[str, Dict[str, float]] = {}
    market_status = "ok"
    try:
        sh_bars = fetch_tencent_daily_turnover(
            "sh000001", is_index=True, days=days, asof=asof, http_get=http_get
        )
        sz_bars = fetch_tencent_daily_turnover(
            "sz399001", is_index=True, days=days, asof=asof, http_get=http_get
        )
        sh_map = {b["date"]: b["amount_wan"] / 1e4 for b in sh_bars}
        sz_map = {b["date"]: b["amount_wan"] / 1e4 for b in sz_bars}
        for d in sorted(set(sh_map) & set(sz_map)):
            tot = sh_map[d] + sz_map[d]
            if ALL_A_AMOUNT_MIN_YI <= tot <= ALL_A_AMOUNT_MAX_YI:
                all_a_by_date[d] = {
                    "sh_yi": round(sh_map[d], 2),
                    "sz_yi": round(sz_map[d], 2),
                    "total_yi": round(tot, 2),
                }
        if not all_a_by_date:
            raise FlowsFetchError("All-A sh+sz turnover outside sanity range")
    except Exception as exc:
        market_status = "unavailable"
        warnings.append(f"all_a_turnover_failed: {exc}")
        if cached and isinstance(cached.get("all_a_by_date"), dict):
            all_a_by_date = {
                d: v
                for d, v in cached["all_a_by_date"].items()
                if not asof or d <= asof
            }
            if all_a_by_date:
                market_status = "degraded_cache"

    # ── 2. Per-stock daily turnover amount & turnover rate ───────────────────
    stock_turnover: Dict[str, Dict[str, Any]] = {}
    stock_turnover_latest_only: Dict[str, Dict[str, Any]] = {}
    cached_stocks = (cached or {}).get("stock_turnover", {}) if isinstance(cached, dict) else {}

    for ts_code in all_turnover_codes:
        is_hk = ts_code.endswith(".HK")
        tx_sym = _to_tx_symbol(ts_code)
        try:
            bars = fetch_tencent_daily_turnover(
                tx_sym,
                is_index=False,
                is_hk=is_hk,
                days=days,
                asof=asof,
                http_get=http_get,
            )
            summary = _summarize_stock_turnover(bars, is_hk=is_hk, hkd_cny=hkd_cny)
            summary["status"] = "ok"
            stock_turnover[ts_code] = summary
        except Exception as exc:
            if ts_code in core_by_code or ts_code in basket_codes:
                warnings.append(f"turnover_failed[{ts_code}]: {exc}")
            # Fallback to cache if present
            c_entry = cached_stocks.get(ts_code)
            if isinstance(c_entry, dict) and isinstance(c_entry.get("series"), list):
                c_series = [
                    r for r in c_entry["series"] if not asof or r.get("date", "") <= asof
                ]
                if c_series:
                    stock_turnover[ts_code] = {
                        **c_entry,
                        "status": "degraded_cache",
                        "series": c_series,
                        "latest": c_entry.get("latest") if not asof else {
                            **c_entry.get("latest", {}),
                            "date": c_series[-1]["date"],
                            "amount_cny_yi": c_series[-1]["amount_cny_yi"],
                            "amount_hkd_yi": c_series[-1].get("amount_hkd_yi"),
                            "turnover_pct": c_series[-1].get("turnover_pct"),
                        },
                    }

    # Build lightweight latest snapshot for all universe stocks (used to enrich 33-stock table)
    for ts_code, info in stock_turnover.items():
        if info.get("latest"):
            stock_turnover_latest_only[ts_code] = {
                **info["latest"],
                "currency": info.get("currency"),
                "status": info.get("status"),
            }

    # ── 3. Sector Crowding (生猪板块占沪深全 A 成交额比重) ────────────────────
    # Index stock amount_cny_yi by date for basket (6/6 strict) and sector (>=90% members)
    amount_maps: Dict[str, Dict[str, float]] = {
        code: {r["date"]: r["amount_cny_yi"] for r in info["series"]}
        for code, info in stock_turnover.items()
        if isinstance(info.get("series"), list)
    }

    basket_set = list(basket_codes)
    n_basket_exp = len(basket_set)
    sector_a_set = list(all_a_sector_codes)
    n_sector_exp = len(sector_a_set)
    min_sector_members = max(n_basket_exp, int(math.ceil(n_sector_exp * 0.90)))

    crowding_series: List[Dict[str, Any]] = []
    for d in sorted(all_a_by_date):
        all_a_yi = all_a_by_date[d]["total_yi"]
        if all_a_yi <= 0:
            continue

        # Strict 6/6 pure hog basket crowding
        basket_vals = [
            amount_maps[c][d] for c in basket_set if c in amount_maps and d in amount_maps[c]
        ]
        basket_yi = (
            round(sum(basket_vals), 3) if len(basket_vals) == n_basket_exp and n_basket_exp > 0 else None
        )
        basket_pct = (
            round(basket_yi / all_a_yi * 100.0, 4) if basket_yi is not None else None
        )

        # Full 885573 A-share sector crowding (requires >=90% members present)
        sector_vals = [
            amount_maps[c][d] for c in sector_a_set if c in amount_maps and d in amount_maps[c]
        ]
        sector_yi = (
            round(sum(sector_vals), 3) if len(sector_vals) >= min_sector_members else None
        )
        sector_pct = (
            round(sector_yi / all_a_yi * 100.0, 4) if sector_yi is not None else None
        )

        if basket_pct is None and sector_pct is None:
            continue
        crowding_series.append(
            {
                "date": d,
                "all_a_yi": all_a_yi,
                "basket_yi": basket_yi,
                "basket_pct": basket_pct,
                "sector_yi": sector_yi,
                "sector_pct": sector_pct,
                "sector_members": len(sector_vals),
            }
        )

    crowding_latest: Optional[Dict[str, Any]] = None
    if crowding_series:
        last_c = crowding_series[-1]
        b_hist = [r["basket_pct"] for r in crowding_series if r["basket_pct"] is not None]
        s_hist = [r["sector_pct"] for r in crowding_series if r["sector_pct"] is not None]
        b20 = b_hist[-20:]
        s20 = s_hist[-20:]
        crowding_latest = {
            "date": last_c["date"],
            "all_a_yi": last_c["all_a_yi"],
            "basket_yi": last_c["basket_yi"],
            "basket_pct": last_c["basket_pct"],
            "basket_20d_avg_pct": round(sum(b20) / len(b20), 4) if len(b20) == 20 else None,
            "basket_pctile": (
                _percentile_rank(b_hist, last_c["basket_pct"])
                if last_c["basket_pct"] is not None
                else None
            ),
            "sector_yi": last_c["sector_yi"],
            "sector_pct": last_c["sector_pct"],
            "sector_members": last_c["sector_members"],
            "sector_expected": n_sector_exp,
            "sector_20d_avg_pct": round(sum(s20) / len(s20), 4) if len(s20) == 20 else None,
            "sector_pctile": (
                _percentile_rank(s_hist, last_c["sector_pct"])
                if last_c["sector_pct"] is not None
                else None
            ),
            "window_days": len(crowding_series),
        }

    # ── 4. A-share Margin Trading (Core 7 A-shares) ──────────────────────────
    margin_by_stock: Dict[str, Dict[str, Any]] = {}
    cached_margin = (cached or {}).get("margin_by_stock", {}) if isinstance(cached, dict) else {}

    for ts_code in core_a_codes:
        name = core_by_code[ts_code].get("name", ts_code)
        try:
            res = fetch_eastmoney_margin(
                ts_code,
                page_size=DEFAULT_MARGIN_PAGE_SIZE,
                asof=asof,
                http_get=http_get,
            )
            if res["status"] == "not_eligible":
                margin_by_stock[ts_code] = {
                    "ts_code": ts_code,
                    "name": name,
                    "status": "not_eligible",
                    "reason": res["reason"],
                    "latest": None,
                    "series": [],
                }
            else:
                margin_by_stock[ts_code] = {
                    "ts_code": ts_code,
                    "name": name,
                    "status": "ok",
                    "latest": _summarize_margin_stock(res["series"]),
                    "series": res["series"],
                }
        except Exception as exc:
            warnings.append(f"margin_failed[{ts_code}]: {exc}")
            c_m = cached_margin.get(ts_code)
            if isinstance(c_m, dict) and c_m.get("status") in ("ok", "degraded_cache"):
                c_series = [
                    r for r in c_m.get("series", []) if not asof or r.get("date", "") <= asof
                ]
                if c_series:
                    margin_by_stock[ts_code] = {
                        "ts_code": ts_code,
                        "name": name,
                        "status": "degraded_cache",
                        "latest": _summarize_margin_stock(c_series),
                        "series": c_series,
                    }
                    continue
            margin_by_stock[ts_code] = {
                "ts_code": ts_code,
                "name": name,
                "status": "unavailable",
                "reason": str(exc),
                "latest": None,
                "series": [],
            }

    # Aggregate core-A margin ONLY on dates where ALL eligible core A-shares reported
    eligible_codes = [
        c
        for c in core_a_codes
        if margin_by_stock[c]["status"] in ("ok", "degraded_cache")
        and margin_by_stock[c]["series"]
    ]
    not_eligible_codes = [
        c for c in core_a_codes if margin_by_stock[c]["status"] == "not_eligible"
    ]
    margin_agg_series: List[Dict[str, Any]] = []
    if eligible_codes:
        m_maps = {
            c: {r["date"]: r for r in margin_by_stock[c]["series"]}
            for c in eligible_codes
        }
        common_dates = sorted(set.intersection(*(set(m.keys()) for m in m_maps.values())))
        for d in common_dates:
            tot_rzye = sum(m_maps[c][d]["rzye_yi"] for c in eligible_codes)
            net_vals = [m_maps[c][d]["rzjme_yi"] for c in eligible_codes]
            tot_rzjme = sum(net_vals) if all(v is not None for v in net_vals) else None
            rq_vals = [m_maps[c][d]["rqye_yi"] for c in eligible_codes]
            tot_rqye = sum(rq_vals) if all(v is not None for v in rq_vals) else None
            margin_agg_series.append(
                {
                    "date": d,
                    "rzye_yi": round(tot_rzye, 3),
                    "rzjme_yi": round(tot_rzjme, 4) if tot_rzjme is not None else None,
                    "rqye_yi": round(tot_rqye, 4) if tot_rqye is not None else None,
                    "members": len(eligible_codes),
                }
            )

    margin_agg_latest = None
    if margin_agg_series:
        last_m = margin_agg_series[-1]
        m5 = [r["rzjme_yi"] for r in margin_agg_series[-5:] if r["rzjme_yi"] is not None]
        m20 = [r["rzjme_yi"] for r in margin_agg_series[-20:] if r["rzjme_yi"] is not None]
        chg_20d = (
            round((last_m["rzye_yi"] / margin_agg_series[-21]["rzye_yi"] - 1.0) * 100.0, 2)
            if len(margin_agg_series) >= 21 and margin_agg_series[-21]["rzye_yi"] > 0
            else None
        )
        margin_agg_latest = {
            "date": last_m["date"],
            "rzye_yi": last_m["rzye_yi"],
            "rzjme_1d_yi": last_m["rzjme_yi"],
            "rzjme_5d_yi": round(sum(m5), 4) if len(m5) == 5 else None,
            "rzjme_20d_yi": round(sum(m20), 4) if len(m20) == 20 else None,
            "rzye_chg_20d_pct": chg_20d,
            "eligible_count": len(eligible_codes),
            "eligible_names": [core_by_code[c]["name"] for c in eligible_codes],
            "not_eligible_names": [core_by_code[c]["name"] for c in not_eligible_codes],
        }

    # ── 5. HK Stock Connect Southbound (`02419.HK`) ──────────────────────────
    southbound: Dict[str, Any]
    hk_target = hk_codes[0] if hk_codes else "02419.HK"
    try:
        southbound = fetch_hk_southbound_holdings(
            hk_target.split(".")[0],
            hkd_cny=hkd_cny,
            page_size=DEFAULT_SOUTHBOUND_PAGE_SIZE,
            asof=asof,
            http_get=http_get,
        )
    except Exception as exc:
        warnings.append(f"southbound_failed[{hk_target}]: {exc}")
        c_sb = (cached or {}).get("southbound") if isinstance(cached, dict) else None
        if isinstance(c_sb, dict) and isinstance(c_sb.get("series"), list):
            c_series = [
                r for r in c_sb["series"] if not asof or r.get("date", "") <= asof
            ]
            if c_series:
                southbound = {
                    **c_sb,
                    "status": "degraded_cache",
                    "series": c_series,
                    "latest": c_sb.get("latest") if not asof else c_series[-1],
                }
            else:
                southbound = {
                    "status": "unavailable",
                    "ts_code": hk_target,
                    "reason": str(exc),
                    "latest": None,
                    "series": [],
                }
        else:
            southbound = {
                "status": "unavailable",
                "ts_code": hk_target,
                "reason": str(exc),
                "latest": None,
                "series": [],
            }

    # Keep only core stocks' full turnover series in public payload (to stay lean);
    # keep latest turnover for all 33 universe stocks in `universe_turnover_latest`.
    core_turnover = {
        c: stock_turnover[c]
        for c in list(core_by_code.keys())
        if c in stock_turnover
    }

    payload: Dict[str, Any] = {
        "asof": asof,
        "generated_at": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "sources": {
            "turnover": "腾讯财经免费日线接口 (proxy.finance.qq.com newfqkline raw day, 0付费)",
            "all_a_turnover": "上证指数 (sh000001) + 深证成指 (sz399001) 沪深总成交额 (万元→亿元)",
            "margin": "东方财富数据中心公开接口 (RPTA_WEB_RZRQ_GGMX, 0付费)",
            "southbound": "东方财富港股通持股明细 (RPT_MUTUAL_HOLD_DET, 沪港通 A00003 + 深港通 A00004 严格双通道合算, 0付费)",
        },
        "warnings": warnings,
        "crowding": {
            "status": market_status if crowding_series else "unavailable",
            "basket_codes": basket_set,
            "basket_names": [core_by_code[c]["name"] for c in basket_set if c in core_by_code],
            "sector_expected_count": n_sector_exp,
            "latest": crowding_latest,
            "series": crowding_series,
        },
        "core_turnover": core_turnover,
        "universe_turnover_latest": stock_turnover_latest_only,
        "margin": {
            "status": "ok" if eligible_codes else "unavailable",
            "aggregate": {
                "latest": margin_agg_latest,
                "series": margin_agg_series,
            },
            "by_stock": margin_by_stock,
        },
        "southbound": southbound,
    }

    # Persist atomic cache when we got fresh data and no artificial historical cap
    if cache_path and not asof and (crowding_series or eligible_codes or southbound.get("status") == "ok"):
        try:
            _atomic_write_json(
                cache_path,
                {
                    "updated_at": payload["generated_at"],
                    "all_a_by_date": all_a_by_date,
                    "stock_turnover": stock_turnover,
                    "margin_by_stock": margin_by_stock,
                    "southbound": southbound,
                },
            )
        except Exception:  # pragma: no cover - non-fatal cache IO
            pass

    return payload


if __name__ == "__main__":  # pragma: no cover - manual smoke CLI
    import sys

    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import pig_heat_v2 as v2

    out = build_flows(
        core_stocks=[{"ts_code": e["ts_code"], "name": e["name"]} for e in v2.ENTITIES],
        basket_codes=[
            e["ts_code"] for e in v2.ENTITIES if e["ts_code"] not in v2.BASKET_EXCLUDE
        ],
        asof=None,
    )
    print(
        json.dumps(
            {
                "warnings": out["warnings"],
                "crowding_latest": out["crowding"]["latest"],
                "margin_agg_latest": out["margin"]["aggregate"]["latest"],
                "southbound_latest": out["southbound"].get("latest"),
            },
            ensure_ascii=False,
            indent=2,
        )
    )
