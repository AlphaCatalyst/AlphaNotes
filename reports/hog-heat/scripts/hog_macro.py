#!/usr/bin/env python3
"""Issue #23 macro hog module: sow stock, hog spot and hog futures (free sources only).

Output is the top-level ``macro`` object for ``heat-v2.json``::

    macro = {
      "schema_version": "1.0", "generated_at", "as_of",
      "sow":      [{month, value_wan, kind, source, published_at, anchor_month, ...}],
      "sow_vintages": [{as_of, trigger, points:[...]}],
      "spot":     [{date, price, source, fetched_at}],
      "futures":  {curve:[{contract, close, date, ...}], main:[{date, close}], anchor_2027:{...}, ...},
      "meta":     {sow:{...}, spot:{...}, futures:{...}, warnings:[...]},
    }

Layers that must never be mixed:
  * official  : 农业农村部 quarter-end national sow stock (absolute, 万头).
  * estimate  : official anchor x chained monthly MoM of ONE institutional sample
                (上海钢联综合养殖场样本). The sample's own headcount is never shown.
  * spot      : 农信网 行情宝 全国 生猪(外三元) 元/公斤, daily incl. weekends, with a
                cross-check on 玄田数据 (same breed, different aggregator).
  * futures   : 大商所 生猪 LH, 元/吨 (÷1000 = 元/公斤), via Sina nf_LH* / InnerFutures.

No paid API is used anywhere. All network access goes through an injectable
``http_get`` callable so the whole module is testable offline.
"""

from __future__ import annotations

import argparse
import csv
import datetime as dt
import json
import math
import os
import re
import statistics
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Callable

CST = dt.timezone(dt.timedelta(hours=8))
MODULE_DIR = Path(__file__).resolve().parent
REPO_ROOT = MODULE_DIR.parents[2]
DEFAULT_INPUTS = MODULE_DIR / "hog_macro_inputs.json"
DEFAULT_MOA_CSV = REPO_ROOT / "reports" / "hog-cycle-asf-2027" / "data" / "processed" / "moa_sows_monthly.csv"
SCHEMA_VERSION = "1.0"

SOW_NORMAL_BASELINE_WAN = 3900.0
SOW_LAG_MONTHS = 10

NDRC_COLUMN_ID = "1836667772799598593"
NDRC_LIST_URL = (
    f"https://www.jgjcndrc.org.cn/prod-api/portal/artPageByColumn/{NDRC_COLUMN_ID}"
    "?pageNum=1&pageSize={page_size}"
)
NDRC_ARTICLE_URL = "https://www.jgjcndrc.org.cn/prod-api/portal/article/{article_id}"
NDRC_PAGE_URL = f"https://www.jgjcndrc.org.cn/list?clmId={NDRC_COLUMN_ID}"
NDRC_DETAIL_URL = f"https://www.jgjcndrc.org.cn/detail?clmId={NDRC_COLUMN_ID}&tId={{article_id}}"
NDRC_THRESHOLDS = {
    "warning_level1": 5.0,
    "warning_level1_label": "5:1 一级预警（过度下跌·触发收储）",
    "breakeven": 6.0,
    "breakeven_label": "6:1 盈亏平衡参考线（三级预警）",
}
FEED_BOUNDS = {
    "C0": {"name": "玉米主连", "min": 1000.0, "max": 5000.0},
    "M0": {"name": "豆粕主连", "min": 1500.0, "max": 8000.0},
}

NXIN_URL = (
    "https://hqb.nxin.com/hqb/chq.shtml?type=0&date=0&queryPriceVo.goodsId=1"
    "&queryPriceVo.areaId=100000&queryPriceVo.whatTime=365"
)
YANGZHU_URL = "https://xt.yangzhu.vip/data/getzhujiahitsdata?ptype=1&areano=-1&datetype=0"
SINA_DAILY_URL = (
    "https://stock2.finance.sina.com.cn/futures/api/jsonp.php/var%20_{sym}=/"
    "InnerFuturesNewService.getDailyKLine?symbol={sym}"
)
SINA_RT_URL = "https://hq.sinajs.cn/list={codes}"
SINA_REFERER = "https://finance.sina.com.cn"

SPOT_SOURCE = "农信网行情宝·全国生猪(外三元)"
SPOT_XCHECK_SOURCE = "玄田数据·全国外三元"
SPOT_DESC = {
    "region": "全国",
    "breed": "生猪(外三元)",
    "unit": "元/公斤",
    "quote_basis": "活猪出栏报价，日度，含周末与节假日；不是猪肉零售价，也不是期货价",
    "frequency": "daily",
    "primary_source": SPOT_SOURCE,
    "primary_url": NXIN_URL,
    "crosscheck_source": SPOT_XCHECK_SOURCE,
    "crosscheck_url": YANGZHU_URL,
}
SPOT_MIN, SPOT_MAX = 4.0, 40.0
SPOT_SPIKE = 0.20
SPOT_STALE_DAYS = 3
SPOT_XCHECK_TOL = 0.05

FUT_PRICE_MIN, FUT_PRICE_MAX = 4000.0, 40000.0
FUT_STALE_DAYS = 7
FUT_DELIVERY_MONTHS = (1, 3, 5, 7, 9, 11)
FUT_MAIN_DAYS = 400
FUT_SPIKE = 0.10


class MacroDataError(ValueError):
    """Raised when data fails validation and must not reach the export."""


HttpGet = Callable[[str, dict], str]


def now_cst() -> dt.datetime:
    return dt.datetime.now(CST)


def iso(ts: dt.datetime) -> str:
    return ts.astimezone(CST).isoformat(timespec="seconds")


def parse_date(s: str) -> dt.date:
    return dt.date.fromisoformat(s)


_DIRECT_SESSION = None


def _get_direct_session():
    global _DIRECT_SESSION
    if _DIRECT_SESSION is None:
        import requests

        sess = requests.Session()
        sess.trust_env = False
        sess.headers["User-Agent"] = (
            "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
        )
        _DIRECT_SESSION = sess
    return _DIRECT_SESSION


def default_http_get(url: str, headers: dict | None = None, *, retries: int = 3, timeout: int = 20) -> str:
    """Direct (proxy-free) GET with retries. Returns text decoded as UTF-8 (BOM stripped)."""
    sess = _get_direct_session()
    last: Exception | None = None
    for i in range(retries):
        try:
            r = sess.get(url, headers=headers or {}, timeout=timeout)
            r.raise_for_status()
            enc = "gbk" if "hq.sinajs.cn" in url else "utf-8"
            return r.content.decode(enc, errors="replace").lstrip("\ufeff")
        except Exception as exc:  # network layer: retry then surface
            last = exc
            time.sleep(1.0 * (i + 1))
    raise MacroDataError(f"http failed: {url}: {last}")


def default_http_post(url: str, *, retries: int = 3, timeout: int = 20) -> str:
    sess = _get_direct_session()
    last: Exception | None = None
    for i in range(retries):
        try:
            r = sess.post(url, timeout=timeout)
            r.raise_for_status()
            return r.content.decode("utf-8", errors="replace").lstrip("\ufeff")
        except Exception as exc:
            last = exc
            time.sleep(1.0 * (i + 1))
    raise MacroDataError(f"http post failed: {url}: {last}")


def _get_http(http_get: HttpGet | None) -> HttpGet:
    return http_get or (lambda url, headers=None: default_http_get(url, headers))


# ----------------------------------------------------------------------------- cache

class Cache:
    """Tiny JSON file cache; every write is atomic. ``dir=None`` disables persistence."""

    def __init__(self, directory: Path | str | None):
        self.dir = Path(directory) if directory else None
        if self.dir:
            self.dir.mkdir(parents=True, exist_ok=True)

    def load(self, name: str) -> Any | None:
        if not self.dir:
            return None
        p = self.dir / name
        if not p.exists():
            return None
        try:
            return json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None

    def save(self, name: str, obj: Any) -> None:
        if not self.dir:
            return
        fd, tmp = tempfile.mkstemp(dir=self.dir, prefix=f".{name}.")
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(obj, fh, ensure_ascii=False, indent=1, sort_keys=True)
        os.replace(tmp, self.dir / name)


# ============================================================================ SOW

def month_add(month: str, n: int) -> str:
    y, m = int(month[:4]), int(month[5:7])
    idx = y * 12 + (m - 1) + n
    return f"{idx // 12:04d}-{idx % 12 + 1:02d}"


def month_range(start: str, end: str) -> list[str]:
    out, cur = [], start
    while cur <= end:
        out.append(cur)
        cur = month_add(cur, 1)
    return out


def load_sow_inputs(path: Path | str | None = None) -> dict:
    return validate_sow_inputs(json.loads(Path(path or DEFAULT_INPUTS).read_text(encoding="utf-8")))


def validate_sow_inputs(inp: dict) -> dict:
    seen = set()
    prev_val = None
    for a in inp["official_anchors"]["points"]:
        m, v = a["month"], a["value_wan"]
        if not re.fullmatch(r"\d{4}-\d{2}", m) or int(m[5:7]) not in (3, 6, 9, 12):
            raise MacroDataError(f"official anchor {m}: not a quarter-end month")
        if m in seen:
            raise MacroDataError(f"official anchor {m}: duplicated")
        seen.add(m)
        if not (2500 <= v <= 6000):
            raise MacroDataError(f"official anchor {m}: {v} 万头 outside plausible range")
        if prev_val is not None and abs(v / prev_val - 1) > 0.08:
            raise MacroDataError(f"official anchor {m}: >8% QoQ jump ({prev_val} -> {v})")
        prev_val = v
    months = [x["month"] for x in inp["mysteel_sample"]["months"]]
    if len(set(months)) != len(months):
        raise MacroDataError("mysteel sample: duplicated month")
    lv = {x["month"]: x.get("sample_wan") for x in inp["mysteel_sample"]["months"]}
    for x in inp["mysteel_sample"]["months"]:
        mom = x.get("mom_pct")
        if mom is not None and abs(mom) > 6:
            raise MacroDataError(f"mysteel {x['month']}: MoM {mom}% implausible")
        prev = lv.get(month_add(x["month"], -1))
        cur = x.get("sample_wan")
        if mom is not None and prev and cur:
            implied = (cur / prev - 1) * 100
            if abs(implied - mom) > 0.05:
                raise MacroDataError(
                    f"mysteel {x['month']}: level ratio {implied:.3f}% disagrees with MoM {mom}%")
    return inp


def _mom_table(inp: dict) -> dict[str, dict]:
    """month -> {ratio, first_public, origin}. MoM preferred; else ratio of adjacent levels."""
    rows = {x["month"]: x for x in inp["mysteel_sample"]["months"]}
    out: dict[str, dict] = {}
    for m, x in rows.items():
        ratio = None
        origin = None
        if x.get("mom_pct") is not None:
            ratio, origin = 1 + x["mom_pct"] / 100, "mom_pct"
        else:
            prev = rows.get(month_add(m, -1))
            if prev and prev.get("sample_wan") and x.get("sample_wan"):
                ratio, origin = x["sample_wan"] / prev["sample_wan"], "level_ratio"
        if ratio is not None:
            out[m] = {"ratio": ratio, "first_public": x["first_public"], "origin": origin,
                      "mom_pct": round((ratio - 1) * 100, 4)}
    return out


def sow_series_asof(inp: dict, asof: dt.date, start_month: str = "2025-12") -> dict:
    """Series visible on ``asof``: official anchors replace estimates, estimates chain forward."""
    anchors = {}
    for a in inp["official_anchors"]["points"]:
        pub = parse_date(a["published_at"]) if a.get("published_at") else None
        if pub is None or pub <= asof:
            anchors[a["month"]] = (a["value_wan"], a.get("published_at"))
    moms = {m: v for m, v in _mom_table(inp).items() if parse_date(v["first_public"]) <= asof}
    last_month = asof.strftime("%Y-%m")
    points: list[dict] = []
    gaps: list[str] = []
    prev: dict | None = None
    for m in month_range(start_month, last_month):
        if m in anchors:
            val, pub = anchors[m]
            cur = {"month": m, "value_wan": round(float(val), 1), "kind": "official",
                   "published_at": pub, "anchor_month": m, "mom_pct": None}
        elif prev is not None and m in moms:
            ratio = moms[m]["ratio"]
            pub = max(prev["published_at"] or "0000-00-00", moms[m]["first_public"])
            cur = {"month": m, "value_wan": round(prev["_raw"] * ratio, 1), "kind": "estimate",
                   "published_at": pub, "anchor_month": prev["anchor_month"],
                   "mom_pct": moms[m]["mom_pct"]}
            cur["_raw"] = prev["_raw"] * ratio
            points.append(cur)
            prev = cur
            continue
        else:
            if m != last_month:
                gaps.append(m)
            prev = None
            continue
        cur["_raw"] = float(val)
        points.append(cur)
        prev = cur
    return {"points": points, "gaps": gaps}


def _clean_points(points: list[dict], source_official: str, source_estimate: str) -> list[dict]:
    out = []
    for p in points:
        out.append({
            "month": p["month"],
            "value_wan": p["value_wan"],
            "kind": p["kind"],
            "source": source_official if p["kind"] == "official" else source_estimate,
            "published_at": p["published_at"],
            "anchor_month": p["anchor_month"],
            "mom_pct": p["mom_pct"],
        })
    return out


def build_sow(inp: dict, asof: dt.date, start_month: str = "2025-12") -> dict:
    """Return {"sow": [...], "vintages": [...], "meta": {...}} for ``asof``."""
    anchor_src = f"{inp['official_anchors']['source']}·全国能繁母猪季末存栏"
    est_src = f"{inp['mysteel_sample']['source']}月环比锚定推算"

    events: dict[str, list[str]] = {}
    for a in inp["official_anchors"]["points"]:
        if a.get("published_at") and a["month"] >= start_month:
            events.setdefault(a["published_at"], []).append(f"官方 {a['month']} {a['value_wan']:g} 万头公布")
    for m, v in _mom_table(inp).items():
        if m >= start_month:
            events.setdefault(v["first_public"], []).append(f"钢联样本 {m} 环比 {v['mom_pct']:+.2f}% 首次公开")
    vintages: list[dict] = []
    last_sig = None
    for d in sorted(events):
        if parse_date(d) > asof:
            continue
        ser = sow_series_asof(inp, parse_date(d), start_month)
        sig = [(p["month"], p["value_wan"], p["kind"]) for p in ser["points"]]
        if sig == last_sig:
            continue
        last_sig = sig
        vintages.append({
            "as_of": d,
            "trigger": events[d],
            "points": [{"month": p["month"], "value_wan": p["value_wan"], "kind": p["kind"],
                        "anchor_month": p["anchor_month"]} for p in ser["points"]],
        })

    cur = sow_series_asof(inp, asof, start_month)
    # Display rule (issue #23): an estimate keeps the value computed from the anchor that
    # preceded it; only months after a new official point are re-chained. This is exactly
    # what chaining from the latest anchor at-or-before each month yields.
    points = _clean_points(cur["points"], anchor_src, est_src)

    calibration = []
    for a in inp["official_anchors"]["points"]:
        if a["month"] < start_month or not a.get("published_at") or parse_date(a["published_at"]) > asof:
            continue
        before = _estimate_before_official(inp, a["month"], start_month)
        if before is not None:
            calibration.append({
                "anchor_month": a["month"], "official_wan": a["value_wan"],
                "estimate_before_official_wan": round(before, 1),
                "error_pct": round((before / a["value_wan"] - 1) * 100, 2),
                "published_at": a["published_at"],
            })
    warnings = []
    for c in calibration:
        if abs(c["error_pct"]) > 3.0:
            warnings.append(f"sow: 机构样本推算与官方 {c['anchor_month']} 偏差 {c['error_pct']:+.2f}% (>3%)，请复核样本口径")
    latest_official = max((p for p in points if p["kind"] == "official"), key=lambda p: p["month"], default=None)
    latest_point = points[-1] if points else None
    meta = {
        "unit": "万头",
        "scope_official": inp["official_anchors"]["scope"],
        "scope_estimate": inp["mysteel_sample"]["scope"],
        "method": "estimate[m] = value[m-1] x (机构样本本月/上月); 官方季末点覆盖同月估算, 此前月份不回补",
        "latest_official_month": latest_official["month"] if latest_official else None,
        "latest_official_published_at": latest_official["published_at"] if latest_official else None,
        "latest_point_month": latest_point["month"] if latest_point else None,
        "latest_point_kind": latest_point["kind"] if latest_point else None,
        "gaps": cur["gaps"],
        "gap_policy": "机构环比缺失的月份不补零变化，该月及其后（至下一官方点）不出估算点",
        "calibration": calibration,
        "sources": {
            "official": inp["official_anchors"]["source_url"],
            "estimate_sample": inp["mysteel_sample"]["source_url"],
        },
        "warnings": warnings,
    }
    return {"sow": points, "vintages": vintages, "meta": meta}


def _estimate_before_official(inp: dict, month: str, start_month: str) -> float | None:
    """What the pure-estimate chain (built from the previous anchor) said for an anchor month."""
    stripped = json.loads(json.dumps(inp))
    stripped["official_anchors"]["points"] = [
        a for a in stripped["official_anchors"]["points"] if a["month"] != month]
    ser = sow_series_asof(stripped, dt.date(2100, 1, 1), start_month)
    for p in ser["points"]:
        if p["month"] == month and p["kind"] == "estimate":
            return p["_raw"]
    return None


def build_sow_history(
    inp: dict,
    sow_recent: list[dict],
    asof: dt.date,
    *,
    moa_csv_path: Path | str | None = None,
    min_month: str = "2021-01",
) -> dict:
    """Long-horizon official MOA national sow history (2021+) + YoY + 10-month lag mapping.

    Reuses the repo's verified MOA monthly/quarterly CSV when present, overlays official/estimate
    points from `build_sow` without ever mixing sample headcount with national stock.
    """
    csv_path = Path(moa_csv_path) if moa_csv_path else DEFAULT_MOA_CSV
    if not csv_path.exists():
        repo_ref = (inp.get("official_anchors") or {}).get("repo_ref")
        if repo_ref:
            cand = REPO_ROOT / repo_ref
            if cand.exists():
                csv_path = cand

    by_month: dict[str, dict[str, Any]] = {}
    asof_ym = asof.strftime("%Y-%m")
    csv_used = False

    if csv_path.exists():
        csv_used = True
        with csv_path.open("r", encoding="utf-8") as fh:
            for row in csv.DictReader(fh):
                m = (row.get("month") or "").strip()
                raw_val = (row.get("sow_wan") or "").strip()
                if not re.fullmatch(r"\d{4}-\d{2}", m) or m < min_month or m > asof_ym or not raw_val:
                    continue
                try:
                    val = round(float(raw_val), 1)
                except ValueError:
                    continue
                if not (2500.0 <= val <= 6000.0):
                    continue
                yoy_raw = (row.get("sow_yoy_pct") or "").strip()
                mom_raw = (row.get("sow_mom_pct") or "").strip()
                yoy = round(float(yoy_raw), 2) if yoy_raw else None
                mom = round(float(mom_raw), 2) if mom_raw else None
                scope = (row.get("scope") or "农业农村部官方全国能繁存栏").strip()
                url = (row.get("url") or "").strip().split(" ")[0] or None
                by_month[m] = {
                    "month": m,
                    "value_wan": val,
                    "kind": "official",
                    "scope": scope,
                    "mom_pct": mom,
                    "yoy_pct": yoy,
                    "yoy_source": "official" if yoy is not None else None,
                    "normal_baseline_wan": SOW_NORMAL_BASELINE_WAN,
                    "shifted_month_10m": month_add(m, SOW_LAG_MONTHS),
                    "source": "农业农村部官方全国能繁母猪存栏",
                    "source_url": url,
                }

    # Overlay official anchors & recent Mysteel chained estimates from build_sow()
    for p in sow_recent:
        m = p["month"]
        if m < min_month or m > asof_ym:
            continue
        if m in by_month and by_month[m]["kind"] == "official":
            # Keep official CSV record (which includes official YoY/URL) while refreshing value if identical
            continue
        by_month[m] = {
            "month": m,
            "value_wan": round(float(p["value_wan"]), 1),
            "kind": p["kind"],
            "scope": "农业农村部全国能繁季末存栏" if p["kind"] == "official" else "上海钢联综合样本月环比锚定推算",
            "mom_pct": p.get("mom_pct"),
            "yoy_pct": None,
            "yoy_source": None,
            "normal_baseline_wan": SOW_NORMAL_BASELINE_WAN,
            "shifted_month_10m": month_add(m, SOW_LAG_MONTHS),
            "source": p["source"],
            "source_url": (inp.get("official_anchors") or {}).get("source_url")
            if p["kind"] == "official"
            else (inp.get("mysteel_sample") or {}).get("source_url"),
        }

    # Fill derived YoY strictly when an exact 12-month-prior national absolute level exists
    ordered_months = sorted(by_month)
    for m in ordered_months:
        rec = by_month[m]
        if rec["yoy_pct"] is None:
            prev12 = by_month.get(month_add(m, -12))
            if prev12 and prev12["value_wan"] > 0:
                rec["yoy_pct"] = round((rec["value_wan"] / prev12["value_wan"] - 1.0) * 100.0, 2)
                rec["yoy_source"] = "derived"

    points = [by_month[m] for m in ordered_months]
    official_pts = [p for p in points if p["kind"] == "official"]
    latest_off = official_pts[-1] if official_pts else None
    latest_any = points[-1] if points else None

    meta = {
        "status": "ok" if points else "unavailable",
        "csv_reused": csv_used,
        "unit": "万头",
        "normal_baseline_wan": SOW_NORMAL_BASELINE_WAN,
        "normal_baseline_note": "农业农村部《生猪产能调控实施方案（2024年修订）》全国正常保有量 3,900 万头（2021–2023 年旧基准为 4,100 万头）",
        "lag_months": SOW_LAG_MONTHS,
        "lag_note": "能繁母猪配种至商品猪出栏约 10 个月（妊娠 4 个月 + 育肥 6 个月），右移 10 个月对照当期现货或远月期货",
        "start_month": points[0]["month"] if points else None,
        "end_month": latest_any["month"] if latest_any else None,
        "n_official": len(official_pts),
        "n_estimate": len(points) - len(official_pts),
        "latest_official_month": latest_off["month"] if latest_off else None,
        "latest_official_wan": latest_off["value_wan"] if latest_off else None,
        "latest_official_yoy_pct": latest_off["yoy_pct"] if latest_off else None,
        "latest_point_month": latest_any["month"] if latest_any else None,
        "latest_point_wan": latest_any["value_wan"] if latest_any else None,
        "latest_point_yoy_pct": latest_any["yoy_pct"] if latest_any else None,
        "source": "农业农村部月/季末全国绝对量（2021 起）+ 上海钢联样本月环比锚定推算（近期）",
    }
    return {"points": points, "meta": meta}


# ============================================================================ SPOT

def _unwrap(v: Any) -> float | None:
    if isinstance(v, dict):
        v = v.get("y")
    elif isinstance(v, str) and v.lstrip().startswith("{"):
        m = re.search(r"['\"]y['\"]\s*:\s*(-?\d+(?:\.\d+)?)", v)
        v = m.group(1) if m else None
    if v in (None, ""):
        return None
    try:
        x = float(v)
    except (TypeError, ValueError):
        return None
    return x if math.isfinite(x) else None


def parse_nxin(text: str, today: dt.date) -> list[dict]:
    """data1 = current calendar year, data2 = previous year, labels are MM-DD."""
    try:
        j = json.loads(text.lstrip("\ufeff"))
        block = j["pig"][0]
        labels, d1, d2 = block["date"], block["data1"], block["data2"]
    except (ValueError, KeyError, IndexError, TypeError) as exc:
        raise MacroDataError(f"nxin: unexpected payload ({exc})")
    rows = []
    for series, year in ((d1, today.year), (d2, today.year - 1)):
        for md, raw in zip(labels, series):
            price = _unwrap(raw)
            if price is None:
                continue
            try:
                d = dt.date(year, int(md[:2]), int(md[3:5]))
            except ValueError:
                continue
            rows.append({"date": d.isoformat(), "price": price})
    return sorted(rows, key=lambda r: r["date"])


def parse_yangzhu(text: str) -> list[dict]:
    try:
        j = json.loads(text.lstrip("\ufeff"))
        data = j["data"]
    except (ValueError, KeyError, TypeError) as exc:
        raise MacroDataError(f"yangzhu: unexpected payload ({exc})")
    rows = []
    for r in data:
        price = _unwrap(r.get("pigprice"))
        try:
            d = parse_date(r["pricedate"])
        except (KeyError, ValueError, TypeError):
            continue
        if price is not None:
            rows.append({"date": d.isoformat(), "price": price})
    return sorted(rows, key=lambda r: r["date"])


def validate_spot(rows: list[dict], asof: dt.date) -> tuple[list[dict], list[dict]]:
    """Drop impossible/future/duplicate points and isolated spikes. Returns (clean, rejected)."""
    clean, rejected = [], []
    seen = set()
    for r in rows:
        d = parse_date(r["date"])
        if d > asof:
            rejected.append({**r, "reason": "future_date"})
        elif not (SPOT_MIN <= r["price"] <= SPOT_MAX):
            rejected.append({**r, "reason": "price_out_of_range"})
        elif r["date"] in seen:
            rejected.append({**r, "reason": "duplicate_date"})
        else:
            seen.add(r["date"])
            clean.append(r)
    final = []
    for i, r in enumerate(clean):
        prev = clean[i - 1]["price"] if i > 0 else None
        nxt = clean[i + 1]["price"] if i + 1 < len(clean) else None
        jump_prev = prev is not None and abs(r["price"] / prev - 1) > SPOT_SPIKE
        jump_next = nxt is not None and abs(r["price"] / nxt - 1) > SPOT_SPIKE
        if (jump_prev and jump_next) or (jump_prev and nxt is None):
            rejected.append({**r, "reason": "isolated_spike"})
            continue
        final.append(r)
    return final, rejected


def spot_crosscheck(primary: list[dict], secondary: list[dict], window: int = 30) -> dict:
    sec = {r["date"]: r["price"] for r in secondary}
    diffs = []
    for r in primary[-window:]:
        if r["date"] in sec and sec[r["date"]] > 0:
            diffs.append(abs(r["price"] / sec[r["date"]] - 1))
    if not diffs:
        return {"n_overlap": 0, "median_abs_diff_pct": None, "ok": None}
    med = statistics.median(diffs)
    return {"n_overlap": len(diffs), "median_abs_diff_pct": round(med * 100, 2),
            "max_abs_diff_pct": round(max(diffs) * 100, 2), "ok": med <= SPOT_XCHECK_TOL}


def merge_spot_cache(cache_obj: dict | None, fresh: list[dict], source: str, fetched_at: str) -> dict:
    """First-seen ``fetched_at`` per (date, value); a revised value gets a new stamp and keeps history."""
    obj = cache_obj or {"points": {}}
    pts = obj["points"]
    for r in fresh:
        old = pts.get(r["date"])
        if old is None:
            pts[r["date"]] = {"price": r["price"], "source": source, "fetched_at": fetched_at}
        elif abs(old["price"] - r["price"]) > 1e-9:
            hist = old.get("revised_from", []) + [{"price": old["price"], "fetched_at": old["fetched_at"]}]
            pts[r["date"]] = {"price": r["price"], "source": source, "fetched_at": fetched_at,
                              "revised_from": hist}
    obj["points"] = pts
    return obj


def build_spot(asof: dt.date, cache: Cache, http_get: HttpGet | None = None,
               fetched_at: dt.datetime | None = None, use_network: bool = True) -> dict:
    get = _get_http(http_get)
    stamp = iso(fetched_at or now_cst())
    warnings: list[str] = []
    status = "ok"
    cobj = cache.load("spot.json") or {"points": {}}
    rejected: list[dict] = []
    xcheck: dict = {"n_overlap": 0, "median_abs_diff_pct": None, "ok": None}
    network_error = None

    if use_network:
        try:
            raw = parse_nxin(get(NXIN_URL, {}), asof)
            clean, rejected = validate_spot(raw, asof)
            if not clean:
                raise MacroDataError("nxin: no valid points after validation")
            cobj = merge_spot_cache(cobj, clean, SPOT_SOURCE, stamp)
            cobj["last_ok_fetch"] = stamp
            try:
                sec_raw = parse_yangzhu(get_post_or_get(http_get, YANGZHU_URL))
                sec_clean, _ = validate_spot(sec_raw, asof)
                xcheck = spot_crosscheck(clean, sec_clean)
                if xcheck["ok"] is False:
                    warnings.append(
                        f"spot: 农信网与玄田数据近 {xcheck['n_overlap']} 日重合点中位偏差 "
                        f"{xcheck['median_abs_diff_pct']}% (>{SPOT_XCHECK_TOL*100:.0f}%)，请人工复核")
            except MacroDataError as exc:
                warnings.append(f"spot: 交叉校验源不可用 ({exc})")
        except MacroDataError as exc:
            network_error = str(exc)
            status = "degraded_cache"
            warnings.append(f"spot: 主源抓取失败，使用本地缓存 ({exc})")
    else:
        status = "degraded_cache"
        network_error = "offline mode"

    points = [{"date": d, "price": round(v["price"], 2), "source": v["source"], "fetched_at": v["fetched_at"]}
              for d, v in sorted(cobj["points"].items()) if parse_date(d) <= asof]
    if not points:
        raise MacroDataError("spot: no data available (network failed and cache empty)")
    cache.save("spot.json", cobj)

    latest = points[-1]
    lag = (asof - parse_date(latest["date"])).days
    if lag > SPOT_STALE_DAYS:
        status = "stale"
        warnings.append(f"spot: 最近有效日期 {latest['date']}，已滞后 {lag} 天，不得当作当日价格展示")
    meta = {
        **SPOT_DESC,
        "status": status,
        "latest_date": latest["date"],
        "latest_price": latest["price"],
        "latest_fetched_at": latest["fetched_at"],
        "lag_days_vs_asof": lag,
        "n_points": len(points),
        "first_date": points[0]["date"],
        "label": f"日度报价（非盘中实时），最近有效日期 {latest['date']}",
        "year_mapping_note": "农信网 data1=当年、data2=上一年（MM-DD 标签），因此只能直接取得最近约两年",
        "rejected_points": rejected,
        "crosscheck": xcheck,
        "network_error": network_error,
        "warnings": warnings,
    }
    return {"spot": points, "meta": meta}


def get_post_or_get(http_get: HttpGet | None, url: str) -> str:
    """玄田 endpoint is POST-only in production; tests inject http_get which is used for both."""
    if http_get is not None:
        return http_get(url, {})
    return default_http_post(url)


# ========================================================================= FUTURES

def parse_sina_daily(text: str) -> list[dict]:
    m = re.search(r"=\s*\((.*)\)\s*;?\s*$", text.strip(), re.S)
    if not m:
        raise MacroDataError("sina daily: no jsonp body")
    body = m.group(1).strip()
    if body in ("null", ""):
        return []
    try:
        arr = json.loads(body)
    except ValueError as exc:
        raise MacroDataError(f"sina daily: bad json ({exc})")
    rows = []
    for x in arr:
        try:
            rows.append({
                "date": x["d"], "open": float(x["o"]), "high": float(x["h"]), "low": float(x["l"]),
                "close": float(x["c"]), "volume": float(x.get("v") or 0),
                "open_interest": float(x.get("p") or 0), "settle": float(x.get("s") or 0),
            })
        except (KeyError, ValueError, TypeError):
            raise MacroDataError(f"sina daily: malformed bar {x!r}")
    return rows


def validate_futures_bars(sym: str, bars: list[dict], warn_last: int = FUT_MAIN_DAYS) -> list[str]:
    """Raises on structurally invalid data; returns soft warnings (large single-day moves in the last ``warn_last`` bars)."""
    warnings = []
    prev_date = None
    prev_close = None
    for i, b in enumerate(bars):
        d = parse_date(b["date"])
        if prev_date is not None and d <= prev_date:
            raise MacroDataError(f"{sym}: dates not strictly ascending at {b['date']}")
        prev_date = d
        for k in ("open", "high", "low", "close"):
            if not (FUT_PRICE_MIN <= b[k] <= FUT_PRICE_MAX):
                raise MacroDataError(f"{sym} {b['date']}: {k}={b[k]} outside {FUT_PRICE_MIN:.0f}-{FUT_PRICE_MAX:.0f} 元/吨")
        tol = 1e-6
        if not (b["low"] - tol <= b["close"] <= b["high"] + tol and b["low"] - tol <= b["open"] <= b["high"] + tol):
            raise MacroDataError(f"{sym} {b['date']}: OHLC inconsistent")
        if prev_close and i >= len(bars) - warn_last and abs(b["close"] / prev_close - 1) > FUT_SPIKE:
            warnings.append(f"{sym} {b['date']}: 单日 {100*(b['close']/prev_close-1):+.1f}% (连续合约可能换月)")
        prev_close = b["close"]
    return warnings


def candidate_contracts(asof: dt.date, back: int = 1, ahead: int = 18) -> list[str]:
    cur = asof.strftime("%Y-%m")
    out = []
    for n in range(-back, ahead + 1):
        ym = month_add(cur, n)
        if int(ym[5:7]) in FUT_DELIVERY_MONTHS:
            out.append(f"LH{ym[2:4]}{ym[5:7]}")
    return out


def contract_delivery_month(sym: str) -> str:
    return f"20{sym[2:4]}-{sym[4:6]}"


def parse_sina_realtime(text: str) -> dict[str, dict]:
    """nf_LH* quote lines -> {code: {...}}. Field layout verified against the daily bars."""
    out = {}
    for m in re.finditer(r'var hq_str_(nf_\w+)="([^"]*)"', text):
        code, body = m.group(1), m.group(2)
        f = body.split(",")
        if len(f) < 18 or not f[0]:
            continue
        try:
            out[code] = {
                "name": f[0], "time": f[1], "open": float(f[2]), "high": float(f[3]), "low": float(f[4]),
                "last": float(f[8]), "settle": float(f[9]), "prev_settle": float(f[10]),
                "open_interest": float(f[13]), "volume": float(f[14]), "date": f[17],
            }
        except ValueError:
            continue
    return out


def build_futures(asof: dt.date, cache: Cache, http_get: HttpGet | None = None,
                  use_network: bool = True, fetched_at: dt.datetime | None = None) -> dict:
    get = _get_http(http_get)
    stamp = iso(fetched_at or now_cst())
    warnings: list[str] = []
    status = "ok"
    bars_by_sym: dict[str, list[dict]] = {}
    sym_status: dict[str, str] = {}

    def load(sym: str) -> list[dict] | None:
        c = cache.load(f"fut_{sym}.json")
        return c["bars"] if c else None

    def fetch(sym: str) -> list[dict] | None:
        if use_network:
            try:
                bars = parse_sina_daily(get(SINA_DAILY_URL.format(sym=sym), {}))
                if bars:
                    warnings.extend(validate_futures_bars(sym, bars))
                    cache.save(f"fut_{sym}.json", {"bars": bars, "fetched_at": stamp})
                    sym_status[sym] = "live"
                return bars
            except MacroDataError as exc:
                warnings.append(f"futures: {sym} 抓取/校验失败 ({exc})，使用缓存")
                sym_status[sym] = "degraded_cache"
        else:
            sym_status[sym] = "degraded_cache"
        cached = load(sym)
        if cached:
            sym_status.setdefault(sym, "degraded_cache")
            return cached
        return None

    for sym in candidate_contracts(asof):
        bars = fetch(sym)
        if not bars:
            continue
        bars = [b for b in bars if parse_date(b["date"]) <= asof]
        if not bars:
            continue
        lag = (asof - parse_date(bars[-1]["date"])).days
        if lag > FUT_STALE_DAYS:
            continue
        bars_by_sym[sym] = bars

    if not bars_by_sym:
        raise MacroDataError("futures: no active LH contract found")

    main_bars = fetch("LH0")
    if not main_bars:
        raise MacroDataError("futures: LH0 main continuous unavailable")
    main_bars = [b for b in main_bars if parse_date(b["date"]) <= asof]

    realtime: dict[str, dict] = {}
    if use_network:
        try:
            codes = ",".join(f"nf_{s}" for s in list(bars_by_sym) + ["LH0"])
            realtime = parse_sina_realtime(get(SINA_RT_URL.format(codes=codes), {"Referer": SINA_REFERER}))
        except MacroDataError as exc:
            warnings.append(f"futures: 新浪实时行情不可用 ({exc})")

    curve = []
    for sym in sorted(bars_by_sym, key=contract_delivery_month):
        b = bars_by_sym[sym][-1]
        curve.append({
            "contract": sym,
            "close": b["close"],
            "date": b["date"],
            "close_kg": round(b["close"] / 1000, 3),
            "settle": b["settle"],
            "settle_kg": round(b["settle"] / 1000, 3),
            "open_interest": b["open_interest"],
            "volume": b["volume"],
            "delivery_month": contract_delivery_month(sym),
        })
        rt = realtime.get(f"nf_{sym}")
        if rt and rt["date"] == b["date"] and abs(rt["settle"] - b["settle"]) > 0.5 and rt["settle"] > 0:
            warnings.append(f"futures: {sym} 日线结算 {b['settle']} 与实时 {rt['settle']} 不一致")

    main_oi_contract = max(curve, key=lambda c: c["open_interest"])
    main_last = main_bars[-1]
    cross_ok = None
    if main_last["date"] == main_oi_contract["date"]:
        cross_ok = abs(main_last["close"] - main_oi_contract["close"]) < 0.5
        if not cross_ok:
            warnings.append(
                f"futures: LH0 收盘 {main_last['close']} 与持仓最大合约 {main_oi_contract['contract']} "
                f"收盘 {main_oi_contract['close']} 不一致")
    main_series = [{"date": b["date"], "close": b["close"]} for b in main_bars[-FUT_MAIN_DAYS:]]

    anchor = build_anchor_2027(curve)
    spread_info = build_calendar_spread(curve, bars_by_sym)
    lag = (asof - parse_date(main_last["date"])).days
    if lag > FUT_STALE_DAYS:
        status = "stale"
        warnings.append(f"futures: 最近交易日 {main_last['date']} 滞后 {lag} 天")
    elif any(v == "degraded_cache" for v in sym_status.values()):
        status = "degraded_cache"

    meta = {
        "status": status,
        "exchange": "大连商品交易所 (DCE) 生猪期货 LH",
        "contract_unit": "元/吨；÷1000 = 元/公斤；1 手 = 16 吨",
        "price_unit": "元/吨",
        "source": "新浪财经 nf_LH* 实时 + InnerFuturesNewService.getDailyKLine 日线",
        "source_url_daily": SINA_DAILY_URL.format(sym="LH2701"),
        "source_url_realtime": SINA_RT_URL.format(codes="nf_LH0,nf_LH2701"),
        "main_symbol": "LH0",
        "main_definition": "新浪主力连续（按持仓量换月，换月日会出现价差跳变，不是同一合约的连续行情）",
        "main_contract_by_open_interest": main_oi_contract["contract"],
        "latest_trade_date": main_last["date"],
        "lag_days_vs_asof": lag,
        "n_contracts": len(curve),
        "lh0_matches_max_oi_contract": cross_ok,
        "realtime": {k: v for k, v in realtime.items()},
        "symbol_status": sym_status,
        "fetched_at": stamp,
        "warnings": warnings,
    }
    futures_obj: dict[str, Any] = {
        "curve": curve,
        "main": main_series,
        "anchor_2027": anchor,
    }
    if spread_info:
        futures_obj.update(spread_info)
    return {"futures": futures_obj, "meta": meta}


def _month_diff(ym_a: str, ym_b: str) -> int:
    ya, ma = int(ym_a[:4]), int(ym_a[5:7])
    yb, mb = int(ym_b[:4]), int(ym_b[5:7])
    return (yb - ya) * 12 + (mb - ma)


def build_calendar_spread(
    curve: list[dict],
    bars_by_sym: dict[str, list[dict]],
) -> dict[str, Any] | None:
    """Build far-minus-near calendar spread series (e.g. LH2709 - LH2703) strictly on common dates."""
    if len(curve) < 2:
        return None
    max_oi = max((c["open_interest"] for c in curve), default=0)
    near_oi_floor = max(1000, int(max_oi * 0.15))
    liquid = [c for c in curve if c["open_interest"] >= near_oi_floor]
    if len(liquid) < 2:
        liquid = sorted(curve, key=lambda c: c["delivery_month"])

    # Near = earliest liquid delivery month (avoids near-expiry illiquid front month)
    near_c = min(liquid, key=lambda c: c["delivery_month"])
    near_sym = near_c["contract"]
    near_bars = bars_by_sym.get(near_sym, [])
    near_map = {b["date"]: round(b["close"] / 1000, 3) for b in near_bars}

    # Far = contract >= 4 months after near (preferring peak-cycle 09 contract when liquid)
    far_candidates = []
    for c in curve:
        if c["contract"] == near_sym:
            continue
        gap = _month_diff(near_c["delivery_month"], c["delivery_month"])
        if gap < 4:
            continue
        bars = bars_by_sym.get(c["contract"], [])
        common = sum(1 for b in bars if b["date"] in near_map)
        if common < 10:
            continue
        far_candidates.append((c, gap, common))

    if not far_candidates:
        # Fallback: farthest contract with >= 5 common dates
        for c in reversed(curve):
            if c["contract"] == near_sym:
                continue
            bars = bars_by_sym.get(c["contract"], [])
            common = sum(1 for b in bars if b["date"] in near_map)
            if common >= 5:
                far_candidates.append((c, _month_diff(near_c["delivery_month"], c["delivery_month"]), common))
                break
    if not far_candidates:
        return None

    # Prefer liquid 09 contract (classic autumn peak vs spring trough), else highest OI among >=4m contracts
    sep_liquid = [
        x for x in far_candidates
        if x[0]["delivery_month"].endswith("-09") and x[0]["open_interest"] >= 1000
    ]
    if sep_liquid:
        far_c = sep_liquid[0][0]
    else:
        far_c = max(far_candidates, key=lambda x: (x[0]["open_interest"] >= 1000, x[1], x[0]["open_interest"]))[0]

    far_sym = far_c["contract"]
    far_bars = bars_by_sym.get(far_sym, [])
    far_map = {b["date"]: round(b["close"] / 1000, 3) for b in far_bars}

    common_dates = sorted(set(near_map) & set(far_map))[-FUT_MAIN_DAYS:]
    cal_spread = [
        {
            "date": d,
            "near_kg": near_map[d],
            "far_kg": far_map[d],
            "spread_kg": round(far_map[d] - near_map[d], 3),
        }
        for d in common_dates
    ]
    if not cal_spread:
        return None

    latest = cal_spread[-1]
    chg_20d = (
        round(latest["spread_kg"] - cal_spread[-21]["spread_kg"], 3)
        if len(cal_spread) >= 21
        else None
    )
    return {
        "near_series": [
            {"date": b["date"], "close": b["close"], "close_kg": round(b["close"] / 1000, 3)}
            for b in near_bars[-FUT_MAIN_DAYS:]
        ],
        "far_series": [
            {"date": b["date"], "close": b["close"], "close_kg": round(b["close"] / 1000, 3)}
            for b in far_bars[-FUT_MAIN_DAYS:]
        ],
        "spread_pair": {
            "near": near_sym,
            "far": far_sym,
            "near_delivery_month": near_c["delivery_month"],
            "far_delivery_month": far_c["delivery_month"],
            "label": f"{far_sym} − {near_sym}",
            "latest_date": latest["date"],
            "latest_near_kg": latest["near_kg"],
            "latest_far_kg": latest["far_kg"],
            "latest_spread_kg": latest["spread_kg"],
            "chg_20d_kg": chg_20d,
        },
        "calendar_spread": cal_spread,
    }


def build_basis_series(
    spot_rows: list[dict],
    main_rows: list[dict],
    near_rows: list[dict] | None = None,
) -> list[dict]:
    """Exact same-date spot-minus-futures basis time series (元/公斤)."""
    spot_map = {r["date"]: r["price"] for r in spot_rows if r.get("price") is not None}
    main_map = {r["date"]: round(r["close"] / 1000, 3) for r in main_rows if r.get("close") is not None}
    near_map = (
        {r["date"]: r["close_kg"] for r in near_rows if r.get("close_kg") is not None}
        if near_rows
        else {}
    )
    common = sorted(set(spot_map) & set(main_map))[-FUT_MAIN_DAYS:]
    out = []
    for d in common:
        sp = round(float(spot_map[d]), 3)
        mk = main_map[d]
        nk = near_map.get(d)
        out.append({
            "date": d,
            "spot_kg": sp,
            "main_kg": mk,
            "basis_kg": round(sp - mk, 3),
            "near_kg": nk,
            "basis_near_kg": round(sp - nk, 3) if nk is not None else None,
        })
    return out


def build_anchor_2027(curve: list[dict]) -> dict | None:
    """Forward price anchor for 2027 = open-interest-weighted mean close over all LH27xx contracts."""
    cs = [c for c in curve if c["contract"].startswith("LH27")]
    if not cs:
        return None
    w = sum(c["open_interest"] for c in cs)
    if w > 0:
        wavg = sum(c["close"] * c["open_interest"] for c in cs) / w
    else:
        wavg = sum(c["close"] for c in cs) / len(cs)
    sm = sum(c["close"] for c in cs) / len(cs)
    return {
        "method": "持仓量加权平均收盘价，覆盖全部 LH27xx（2027 年交割月）合约",
        "contracts": [c["contract"] for c in cs],
        "date": max(c["date"] for c in cs),
        "price_ton": round(wavg, 1),
        "price_kg": round(wavg / 1000, 3),
        "simple_mean_ton": round(sm, 1),
        "simple_mean_kg": round(sm / 1000, 3),
        "open_interest_total": w,
        "unit_note": "price_ton 元/吨；price_kg = price_ton / 1000 元/公斤",
    }


# ================================================================= FEED & NDRC HOG-GRAIN

def _validate_feed_bars(sym: str, bars: list[dict], lo: float, hi: float) -> None:
    prev_d = None
    for b in bars:
        d = parse_date(b["date"])
        if prev_d is not None and d <= prev_d:
            raise MacroDataError(f"feed {sym}: dates not ascending at {b['date']}")
        prev_d = d
        for k in ("open", "high", "low", "close"):
            if not (lo <= b[k] <= hi):
                raise MacroDataError(f"feed {sym} {b['date']}: {k}={b[k]} outside [{lo}, {hi}]")
        tol = 1e-6
        if not (b["low"] - tol <= b["close"] <= b["high"] + tol and b["low"] - tol <= b["open"] <= b["high"] + tol):
            raise MacroDataError(f"feed {sym} {b['date']}: OHLC inconsistent")


def build_feed(
    asof: dt.date,
    cache: Cache,
    http_get: HttpGet | None = None,
    use_network: bool = True,
    fetched_at: dt.datetime | None = None,
) -> dict:
    """Free DCE Corn (C0) & Soybean Meal (M0) main continuous daily closes via Sina.

    Degrades gracefully per symbol (`status='unavailable'` / `'degraded_cache'`) without blocking macro.
    """
    get = _get_http(http_get)
    stamp = iso(fetched_at or now_cst())
    warnings: list[str] = []
    out_syms: dict[str, Any] = {}
    statuses: list[str] = []

    for sym, key in (("C0", "corn"), ("M0", "meal")):
        spec = FEED_BOUNDS[sym]
        sym_status = "ok"
        bars: list[dict] | None = None
        if use_network:
            try:
                raw_bars = parse_sina_daily(get(SINA_DAILY_URL.format(sym=sym), {}))
                raw_bars = [b for b in raw_bars if parse_date(b["date"]) <= asof][-max(FUT_MAIN_DAYS, 500):]
                if not raw_bars:
                    raise MacroDataError(f"feed {sym}: empty bars")
                _validate_feed_bars(sym, raw_bars, spec["min"], spec["max"])
                cache.save(f"feed_{sym}.json", {"bars": raw_bars, "fetched_at": stamp})
                bars = raw_bars
            except Exception as exc:
                sym_status = "degraded_cache"
                warnings.append(f"feed {sym}: 实时抓取失败 ({exc})，尝试本地缓存")
        else:
            sym_status = "degraded_cache"

        if bars is None:
            cached = cache.load(f"feed_{sym}.json")
            if cached and cached.get("bars"):
                bars = cached["bars"]
            else:
                sym_status = "unavailable"
                out_syms[key] = {
                    "symbol": sym,
                    "name": spec["name"],
                    "status": "unavailable",
                    "unit": "元/吨",
                    "series": [],
                }
                statuses.append("unavailable")
                continue

        bars = [b for b in bars if parse_date(b["date"]) <= asof]
        if not bars:
            out_syms[key] = {
                "symbol": sym,
                "name": spec["name"],
                "status": "unavailable",
                "unit": "元/吨",
                "series": [],
            }
            statuses.append("unavailable")
            continue

        tail = bars[-FUT_MAIN_DAYS:]
        latest = tail[-1]
        c20 = round((latest["close"] / tail[-21]["close"] - 1.0) * 100.0, 2) if len(tail) >= 21 else None
        c60 = round((latest["close"] / tail[-61]["close"] - 1.0) * 100.0, 2) if len(tail) >= 61 else None
        lag = (asof - parse_date(latest["date"])).days
        if lag > FUT_STALE_DAYS and sym_status == "ok":
            sym_status = "stale"
        out_syms[key] = {
            "symbol": sym,
            "name": spec["name"],
            "status": sym_status,
            "unit": "元/吨",
            "latest_date": latest["date"],
            "latest_close": round(latest["close"], 1),
            "chg_20d_pct": c20,
            "chg_60d_pct": c60,
            "n_points": len(tail),
            "series": [{"date": b["date"], "close": round(b["close"], 1)} for b in tail],
        }
        statuses.append(sym_status)

    if all(s == "ok" for s in statuses):
        overall = "ok"
    elif all(s == "unavailable" for s in statuses):
        overall = "unavailable"
    elif any(s == "stale" for s in statuses):
        overall = "stale"
    else:
        overall = "degraded_cache"

    return {
        "feed": {
            "status": overall,
            "basis_note": "大商所玉米 C0 / 豆粕 M0 主力连续收盘价（元/吨），作为饲料原料成本趋势代理，非猪场现货到厂价",
            "source": "新浪财经 InnerFuturesNewService.getDailyKLine（免费公开期货日线）",
            "source_url_corn": SINA_DAILY_URL.format(sym="C0"),
            "source_url_meal": SINA_DAILY_URL.format(sym="M0"),
            "fetched_at": stamp,
            **out_syms,
        },
        "warnings": warnings,
    }


def _strip_html(s: str) -> str:
    txt = re.sub(r"<[^>]+>", "", s)
    txt = txt.replace("&nbsp;", " ").replace("\u3000", " ")
    return re.sub(r"\s+", " ", txt).strip()


def _parse_first_float(s: str) -> float | None:
    m = re.search(r"-?\d+(?:\.\d+)?", s)
    if not m:
        return None
    try:
        v = float(m.group(0))
        return v if math.isfinite(v) else None
    except ValueError:
        return None


def parse_ndrc_article_row(
    article_id: str,
    title: str,
    pub_date: str | None,
    html_content: str,
) -> dict[str, Any] | None:
    """Parse one NDRC Price Monitoring Center weekly hog-grain ratio article HTML."""
    tm = re.search(r"(\d{4})\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*日", title or "")
    if not tm:
        return None
    try:
        rep_date = dt.date(int(tm.group(1)), int(tm.group(2)), int(tm.group(3))).isoformat()
    except ValueError:
        return None

    rows = []
    for tr in re.findall(r"<tr[^>]*>(.*?)</tr>", html_content or "", re.S | re.I):
        cells = [_strip_html(c) for c in re.findall(r"<t[dh][^>]*>(.*?)</t[dh]>", tr, re.S | re.I)]
        if cells:
            rows.append(cells)

    hog_idx = corn_idx = ratio_idx = None
    data_row: list[str] | None = None
    for idx, cells in enumerate(rows):
        joined = " ".join(cells)
        if "生猪价格" in joined and "玉米价格" in joined and "猪粮比" in joined:
            for ci, c in enumerate(cells):
                if "生猪" in c and "二元" not in c and hog_idx is None:
                    hog_idx = ci
                elif "玉米" in c and corn_idx is None:
                    corn_idx = ci
                elif "猪粮比" in c and ratio_idx is None:
                    ratio_idx = ci
            if idx + 1 < len(rows):
                data_row = rows[idx + 1]
            break

    if data_row is None or hog_idx is None or corn_idx is None or ratio_idx is None:
        return None
    if max(hog_idx, corn_idx, ratio_idx) >= len(data_row):
        return None

    hog_price = _parse_first_float(data_row[hog_idx])
    corn_price = _parse_first_float(data_row[corn_idx])
    ratio = _parse_first_float(data_row[ratio_idx])
    if hog_price is None or corn_price is None or ratio is None:
        return None
    if not (4.0 <= hog_price <= 40.0 and 1.0 <= corn_price <= 5.0 and 2.0 <= ratio <= 20.0):
        return None
    # Verify internal arithmetic consistency (allow rounding to 2 decimals)
    if abs(hog_price / corn_price - ratio) > 0.08:
        return None

    return {
        "date": rep_date,
        "hog_price_kg": round(hog_price, 2),
        "corn_price_kg": round(corn_price, 2),
        "ratio": round(ratio, 2),
        "article_id": str(article_id),
        "pub_date": (pub_date or "")[:10] or None,
        "title": title.strip(),
        "url": NDRC_DETAIL_URL.format(article_id=article_id),
    }


def build_hog_grain(
    asof: dt.date,
    cache: Cache,
    http_get: HttpGet | None = None,
    use_network: bool = True,
    fetched_at: dt.datetime | None = None,
    max_weeks: int = 56,
) -> dict:
    """Official weekly hog-grain ratio from NDRC Price Monitoring Center (www.jgjcndrc.org.cn).

    Incrementally caches parsed weekly articles by `articleId`. If upstream is unreachable and
    cache is empty, degrades honestly to `status='unavailable'` (never mixes spot / corn futures).
    """
    get = _get_http(http_get)
    stamp = iso(fetched_at or now_cst())
    warnings: list[str] = []
    status = "ok"
    reason: str | None = None

    cobj = cache.load("ndrc_hog_grain.json") or {"articles": {}}
    articles_cache: dict[str, dict[str, Any]] = dict(cobj.get("articles") or {})

    if use_network:
        try:
            list_raw = get(NDRC_LIST_URL.format(page_size=max_weeks), {})
            list_json = json.loads(list_raw)
            items = list_json.get("data") or []
            if not isinstance(items, list) or not items:
                raise MacroDataError("ndrc list empty")
            new_fetched = 0
            for item in items[:max_weeks]:
                aid = str(item.get("articleId") or "").strip()
                title = str(item.get("articleTitle") or "").strip()
                if not aid or "全国生猪出场价格" not in title:
                    continue
                if aid in articles_cache:
                    continue
                try:
                    art_raw = get(NDRC_ARTICLE_URL.format(article_id=aid), {})
                    art_json = json.loads(art_raw)
                    art = art_json.get("data") or {}
                    parsed = parse_ndrc_article_row(
                        aid,
                        art.get("articleTitle") or title,
                        art.get("pubDate") or item.get("pubDate"),
                        art.get("articleContent") or "",
                    )
                    if parsed:
                        articles_cache[aid] = parsed
                        new_fetched += 1
                except Exception:
                    continue
            if articles_cache:
                cache.save("ndrc_hog_grain.json", {"articles": articles_cache, "last_ok_fetch": stamp})
            elif new_fetched == 0:
                raise MacroDataError("ndrc parsed zero valid weekly tables")
        except Exception as exc:
            reason = f"发改委价格监测中心抓取失败: {exc}"
            if articles_cache:
                status = "degraded_cache"
                warnings.append(f"hog_grain: {reason}，沿用本地缓存")
            else:
                status = "unavailable"
                warnings.append(f"hog_grain: {reason}（严格不跨源混拼现货/期货）")
    else:
        status = "degraded_cache" if articles_cache else "unavailable"
        reason = "offline mode"

    # Deduplicate by report date (keep latest pub_date / article_id), filter <= asof
    by_date: dict[str, dict[str, Any]] = {}
    for rec in articles_cache.values():
        d = rec.get("date")
        if not d or parse_date(d) > asof:
            continue
        prev = by_date.get(d)
        if prev is None or str(rec.get("article_id", "")) > str(prev.get("article_id", "")):
            by_date[d] = rec

    series = [by_date[d] for d in sorted(by_date)]
    if not series:
        return {
            "hog_grain": {
                "status": "unavailable",
                "reason": reason or "暂无发改委官方周报数据",
                "source": "国家发展改革委价格监测中心·全国生猪出场价格及主要批发市场玉米价格周报",
                "source_url": NDRC_PAGE_URL,
                "thresholds": NDRC_THRESHOLDS,
                "basis_note": "猪粮比价 = 全国生猪出场价格 ÷ 主要批发市场玉米价格（官方周度口径，严禁跨源混拼）",
                "series": [],
            },
            "warnings": warnings,
        }

    latest = series[-1]
    lag = (asof - parse_date(latest["date"])).days
    if lag > 21 and status == "ok":
        status = "stale"
        warnings.append(f"hog_grain: 发改委猪粮比价最新日期 {latest['date']}，滞后 {lag} 天")

    zone = "normal"
    if latest["ratio"] < NDRC_THRESHOLDS["warning_level1"]:
        zone = "level1_warning"
    elif latest["ratio"] < NDRC_THRESHOLDS["breakeven"]:
        zone = "below_breakeven"

    return {
        "hog_grain": {
            "status": status,
            "reason": reason,
            "source": "国家发展改革委价格监测中心·全国生猪出场价格及主要批发市场玉米价格周报",
            "source_url": NDRC_PAGE_URL,
            "latest_url": latest.get("url"),
            "latest_date": latest["date"],
            "latest_ratio": latest["ratio"],
            "latest_hog_price_kg": latest["hog_price_kg"],
            "latest_corn_price_kg": latest["corn_price_kg"],
            "zone": zone,
            "lag_days_vs_asof": lag,
            "n_weeks": len(series),
            "thresholds": NDRC_THRESHOLDS,
            "basis_note": "猪粮比价 = 全国生猪出场价格 ÷ 主要批发市场玉米价格（发改委价格监测中心周度口径，5:1 为一级预警/收储线，6:1 为盈亏平衡参考线）",
            "fetched_at": stamp,
            "series": series,
        },
        "warnings": warnings,
    }


# ========================================================================= ASSEMBLY

def build_macro(asof: dt.date | None = None, *, cache_dir: Path | str | None = None,
                inputs_path: Path | str | None = None, http_get: HttpGet | None = None,
                use_network: bool = True, now: dt.datetime | None = None,
                sow_layout: str = "split", start_month: str = "2025-12",
                moa_csv_path: Path | str | None = None) -> dict:
    """Assemble the ``macro`` object. ``sow_layout``:
       "split"  -> macro.sow (array) + macro.sow_vintages (array)    [default]
       "nested" -> macro.sow = {"points": [...], "vintages": [...]}
    """
    ts = now or now_cst()
    asof = asof or ts.date()
    cache = Cache(cache_dir)
    inp = load_sow_inputs(inputs_path)
    sow = build_sow(inp, asof, start_month)
    sow_hist = build_sow_history(inp, sow["sow"], asof, moa_csv_path=moa_csv_path)
    spot = build_spot(asof, cache, http_get, ts, use_network)
    fut = build_futures(asof, cache, http_get, use_network, ts)
    feed = build_feed(asof, cache, http_get, use_network, ts)
    hog_grain = build_hog_grain(asof, cache, http_get, use_network, ts)

    basis_series = build_basis_series(
        spot["spot"],
        fut["futures"]["main"],
        fut["futures"].get("near_series"),
    )
    fut["futures"]["basis_series"] = basis_series
    if basis_series:
        bl = basis_series[-1]
        fut["futures"]["basis_latest"] = {
            "date": bl["date"],
            "spot_kg": bl["spot_kg"],
            "main_kg": bl["main_kg"],
            "basis_kg": bl["basis_kg"],
            "near_kg": bl["near_kg"],
            "basis_near_kg": bl["basis_near_kg"],
            "chg_20d_kg": (
                round(bl["basis_kg"] - basis_series[-21]["basis_kg"], 3)
                if len(basis_series) >= 21
                else None
            ),
        }

    basis = None
    main_last = fut["futures"]["main"][-1] if fut["futures"]["main"] else None
    if main_last and spot["spot"]:
        s = spot["spot"][-1]
        basis = {
            "spot_date": s["date"], "spot_kg": s["price"],
            "futures_main_date": main_last["date"], "futures_main_kg": round(main_last["close"] / 1000, 3),
            "basis_kg": round(s["price"] - main_last["close"] / 1000, 3),
            "note": "现货(元/公斤)减主力连续期货收盘(元/吨÷1000)；日期可能相差，仅作参考",
        }
    macro: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "generated_at": iso(ts),
        "as_of": asof.isoformat(),
        "sow_history": sow_hist["points"],
        "spot": spot["spot"],
        "futures": fut["futures"],
        "feed": feed["feed"],
        "hog_grain": hog_grain["hog_grain"],
    }
    if sow_layout == "nested":
        macro["sow"] = {"points": sow["sow"], "vintages": sow["vintages"]}
    else:
        macro["sow"] = sow["sow"]
        macro["sow_vintages"] = sow["vintages"]
    warnings = (
        sow["meta"].pop("warnings")
        + spot["meta"].pop("warnings")
        + fut["meta"].pop("warnings")
        + feed["warnings"]
        + hog_grain["warnings"]
    )
    macro["meta"] = {
        "sow": sow["meta"],
        "sow_history": sow_hist["meta"],
        "spot": spot["meta"],
        "futures": fut["meta"],
        "spot_futures_basis": basis,
        "warnings": warnings,
    }
    return macro


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Build the heat-v2.json `macro` block (free sources only)")
    ap.add_argument("--asof", help="YYYY-MM-DD (default: today, Asia/Shanghai)")
    ap.add_argument("--cache-dir", default=str(MODULE_DIR / "cache"))
    ap.add_argument("--inputs", default=str(DEFAULT_INPUTS))
    ap.add_argument("--out", default="-")
    ap.add_argument("--offline", action="store_true", help="skip network, use cache only")
    ap.add_argument("--sow-layout", choices=["split", "nested"], default="split")
    a = ap.parse_args(argv)
    asof = parse_date(a.asof) if a.asof else None
    macro = build_macro(asof, cache_dir=a.cache_dir, inputs_path=a.inputs,
                        use_network=not a.offline, sow_layout=a.sow_layout)
    text = json.dumps(macro, ensure_ascii=False, indent=1)
    if a.out == "-":
        print(text)
    else:
        Path(a.out).write_text(text + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
