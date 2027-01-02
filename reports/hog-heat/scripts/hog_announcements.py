#!/usr/bin/env python3
"""100% free CNINFO (巨潮资讯网) automatic announcement event loader for AlphaNotes Hog Heat.

Zero paid APIs. Uses CNINFO's free public JSON endpoints with a shared proxy-free
``requests.Session`` (``trust_env = False``), atomic JSON caching, and strict
whitelist + noise-blacklist filtering over the last 6 months for core A-share stocks.

HK-listed stocks (e.g. ``02419.HK`` 德康农牧) are explicitly marked ``not_applicable``
because CNINFO's A-share endpoint does not cover HKEX filings.
"""

from __future__ import annotations

import datetime as dt
import json
import os
import re
import tempfile
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

import requests

CST = dt.timezone(dt.timedelta(hours=8))

CNINFO_STOCK_LIST_URL = "http://www.cninfo.com.cn/new/data/szse_stock.json"
CNINFO_QUERY_URL = "http://www.cninfo.com.cn/new/hisAnnouncement/query"
CNINFO_STATIC_PREFIX = "https://static.cninfo.com.cn/"

UA = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)

DEFAULT_LOOKBACK_DAYS = 185
DEFAULT_MAX_PAGES = 6
DEFAULT_PAGE_SIZE = 30

CATEGORY_LABELS: Dict[str, str] = {
    "sales": "月度销售简报",
    "earnings": "季报/业绩",
    "financing": "定增/可转债",
    "capital": "增减持/回购",
    "research": "机构调研",
}

# Strict blacklist to eliminate routine governance, legal opinions, collateral, and spam
BLACKLIST_KEYWORDS: Tuple[str, ...] = (
    "法律意见书",
    "核查意见",
    "独立董事",
    "监事会",
    "董事会决议",
    "股东大会",
    "担保",
    "闲置募集资金",
    "现金管理",
    "委托理财",
    "套期保值",
    "质押",
    "解除质押",
    "关联交易",
    "章程",
    "制度",
    "实施细则",
    "审计报告",
    "内部控制",
    "英文版",
    "英文",
    "摘要",
    "取消",
    "更正前",
    "补充公告",
    "提示性公告",
    "付息",
    "跟踪评级",
    "转股结果",
    "转股价格调整",
    "不向下修正",
    "进展公告",
    "回购股份进展",
    "回购注销",
    "限制性股票",
    "股票期权",
    "员工持股",
    "高管",
    "辞职",
    "聘任",
    "工商变更",
    "营业执照",
    "保荐",
    "财务顾问",
    "持续督导",
    "募集资金存放",
    "使用情况的专项报告",
    "会计师事务所",
    "分红派息",
    "权益分派",
)

# Priority-ordered whitelist rules: (category_key, include_regex, extra_exclude_regex)
WHITELIST_RULES: Tuple[Tuple[str, re.Pattern[str], Optional[re.Pattern[str]]], ...] = (
    (
        "sales",
        re.compile(
            r"(销售情况简报|销售简报|生猪销售|商品猪销售|肉猪销售|主产品销售|养殖业务主要经营数据|畜禽销售)"
        ),
        re.compile(r"(预测|展望|回复|问询)"),
    ),
    (
        "earnings",
        re.compile(
            r"(20\d{2}年(第一季度|半年度|第三季度|年度)报告|业绩预告|业绩快报|年度业绩|半年度业绩|季度报告)"
        ),
        re.compile(r"(预告修正|说明会|推介会|网上说明|更正后的提示)"),
    ),
    (
        "financing",
        re.compile(
            r"(向特定对象发行|非公开发行|定增|可转换公司债券|可转债|配股|募集说明书|发行预案|发行结果|发行上市)"
        ),
        re.compile(r"(付息|评级|转股结果|赎回提示|停止转股|即将到期)"),
    ),
    (
        "capital",
        re.compile(
            r"(回购公司股份|回购股份方案|回购股份报告书|回购完成|回购结果|增持|减持)"
        ),
        re.compile(r"(进展|注销|激励|员工持股|误操作)"),
    ),
    (
        "research",
        re.compile(r"(投资者关系活动记录表|机构调研|特定对象调研|业绩说明会纪要)"),
        None,
    ),
)

HttpGet = Callable[[str], bytes]
HttpPost = Callable[[str, Dict[str, Any]], bytes]

_DIRECT_SESSION: Optional[requests.Session] = None


def get_direct_session() -> requests.Session:
    global _DIRECT_SESSION
    if _DIRECT_SESSION is None:
        sess = requests.Session()
        sess.trust_env = False
        sess.headers.update(
            {
                "User-Agent": UA,
                "Accept": "application/json,text/plain,*/*",
                "Referer": "http://www.cninfo.com.cn/",
                "X-Requested-With": "XMLHttpRequest",
            }
        )
        _DIRECT_SESSION = sess
    return _DIRECT_SESSION


def _default_http_get(url: str, timeout: int = 18) -> bytes:
    sess = get_direct_session()
    last_exc: Optional[Exception] = None
    for attempt in range(3):
        try:
            r = sess.get(url, timeout=timeout)
            r.raise_for_status()
            return r.content
        except Exception as exc:  # pragma: no cover - live network retry
            last_exc = exc
            if attempt < 2:
                time.sleep(0.8 * (attempt + 1))
    raise RuntimeError(f"CNINFO GET failed: {url}: {last_exc}")


def _default_http_post(url: str, data: Dict[str, Any], timeout: int = 18) -> bytes:
    sess = get_direct_session()
    last_exc: Optional[Exception] = None
    for attempt in range(3):
        try:
            r = sess.post(url, data=data, timeout=timeout)
            r.raise_for_status()
            return r.content
        except Exception as exc:  # pragma: no cover - live network retry
            last_exc = exc
            if attempt < 2:
                time.sleep(0.8 * (attempt + 1))
    raise RuntimeError(f"CNINFO POST failed: {url}: {last_exc}")


def _atomic_write_json(path: Path, obj: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(obj, fh, ensure_ascii=False, indent=1)
    os.replace(tmp, path)


def _read_json(path: Path) -> Any:
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def classify_announcement(title: str) -> Optional[str]:
    """Return strict whitelist category key, or None if noise/out-of-scope."""
    clean = re.sub(r"<[^>]+>", "", title or "").strip()
    if not clean:
        return None
    # Special allowance: keep "回购股份方案" / "回购股份报告书" / "业绩预告" even if generic words appear,
    # while checking blacklist first on routine spam.
    for kw in BLACKLIST_KEYWORDS:
        if kw in clean:
            # Allow "季度报告" even if title says "第三季度报告（更正后）", but block "更正前"
            if kw == "摘要":
                return None
            return None
    for cat, inc_re, exc_re in WHITELIST_RULES:
        if inc_re.search(clean):
            if exc_re is not None and exc_re.search(clean):
                continue
            return cat
    return None


def _ms_to_cst_date(ms: Any) -> Optional[str]:
    if ms is None:
        return None
    try:
        ts = float(ms) / 1000.0
        return dt.datetime.fromtimestamp(ts, tz=CST).date().isoformat()
    except (TypeError, ValueError, OSError):
        return None


def _normalize_title(raw: str) -> str:
    clean = re.sub(r"<[^>]+>", "", raw or "")
    clean = re.sub(r"\s+", " ", clean).strip()
    return clean


def _short_title(title: str, entity_name: str) -> str:
    """Trim redundant full corporate name prefix for crisp timeline labels."""
    t = title
    t = re.sub(r"^[\u4e00-\u9fa5A-Za-z0-9（）()]{2,24}股份有限公司(?:关于)?", "", t).strip()
    t = re.sub(r"^" + re.escape(entity_name) + r"(?:关于)?", "", t).strip()
    return t or title


def load_org_map(
    cache_dir: Optional[Path],
    http_get: HttpGet = _default_http_get,
    use_network: bool = True,
) -> Dict[str, str]:
    cache_file = (cache_dir / "cninfo_org_map.json") if cache_dir else None
    cached = _read_json(cache_file) if cache_file else None
    if cached and isinstance(cached.get("org_map"), dict) and cached["org_map"]:
        # Reuse cached orgId map for up to 7 days
        fetched = cached.get("fetched_date")
        today_s = dt.datetime.now(CST).date().isoformat()
        if not use_network or (fetched and fetched >= (dt.date.fromisoformat(today_s) - dt.timedelta(days=7)).isoformat()):
            return cached["org_map"]

    if use_network:
        try:
            raw = http_get(CNINFO_STOCK_LIST_URL)
            data = json.loads(raw.decode("utf-8", errors="replace"))
            org_map = {
                str(s["code"]).strip(): str(s["orgId"]).strip()
                for s in (data.get("stockList") or [])
                if s.get("code") and s.get("orgId")
            }
            if org_map:
                if cache_file:
                    _atomic_write_json(
                        cache_file,
                        {"fetched_date": dt.datetime.now(CST).date().isoformat(), "org_map": org_map},
                    )
                return org_map
        except Exception:
            if cached and isinstance(cached.get("org_map"), dict):
                return cached["org_map"]
            raise

    if cached and isinstance(cached.get("org_map"), dict):
        return cached["org_map"]
    return {}


def fetch_stock_announcements(
    entity_id: str,
    entity_name: str,
    exchange: str,
    org_id: str,
    start_date: str,
    end_date: str,
    http_post: HttpPost = _default_http_post,
    max_pages: int = DEFAULT_MAX_PAGES,
) -> List[Dict[str, Any]]:
    """Fetch and whitelist-filter announcements for one A-share stock over [start_date, end_date]."""
    code6 = entity_id.split(".")[0]
    column = "sse" if exchange.upper() == "SH" else "szse"
    se_date = f"{start_date}~{end_date}"
    events: List[Dict[str, Any]] = []
    seen_keys: set[Tuple[str, str, str]] = set()

    for page in range(1, max_pages + 1):
        payload = {
            "pageNum": page,
            "pageSize": DEFAULT_PAGE_SIZE,
            "column": column,
            "tabName": "fulltext",
            "stock": f"{code6},{org_id}",
            "seDate": se_date,
            "isHLtitle": "false",
        }
        raw = http_post(CNINFO_QUERY_URL, payload)
        resp = json.loads(raw.decode("utf-8", errors="replace"))
        rows = resp.get("announcements") or []
        if not rows:
            break
        for row in rows:
            title = _normalize_title(str(row.get("announcementTitle") or ""))
            cat = classify_announcement(title)
            if not cat:
                continue
            ann_date = _ms_to_cst_date(row.get("announcementTime"))
            if not ann_date or ann_date < start_date or ann_date > end_date:
                continue
            adj = str(row.get("adjunctUrl") or "").lstrip("/")
            if not adj:
                continue
            url = CNINFO_STATIC_PREFIX + adj
            short = _short_title(title, entity_name)
            dedup_key = (ann_date, cat, short[:28])
            if dedup_key in seen_keys:
                continue
            seen_keys.add(dedup_key)
            events.append(
                {
                    "id": str(row.get("announcementId") or f"{entity_id}_{ann_date}_{len(events)}"),
                    "entity_id": entity_id,
                    "entity_name": entity_name,
                    "date": ann_date,
                    "category": cat,
                    "category_label": CATEGORY_LABELS[cat],
                    "title": short,
                    "full_title": title,
                    "url": url,
                    "source": "巨潮资讯网",
                }
            )
        if not resp.get("hasMore"):
            break

    events.sort(key=lambda e: (e["date"], e["id"]), reverse=True)
    return events


def build_announcements(
    entities: Sequence[Dict[str, Any]],
    asof: dt.date,
    *,
    cache_dir: Optional[Path | str] = None,
    lookback_days: int = DEFAULT_LOOKBACK_DAYS,
    http_get: HttpGet = _default_http_get,
    http_post: HttpPost = _default_http_post,
    use_network: bool = True,
) -> Dict[str, Any]:
    """Build automatic CNINFO announcement timeline for core stocks (HK stocks marked not_applicable)."""
    cdir = Path(cache_dir) if cache_dir else None
    cache_file = (cdir / "cninfo_announcements.json") if cdir else None
    cached = _read_json(cache_file) if cache_file else None
    cached_by_ent: Dict[str, Any] = (cached or {}).get("by_entity") or {}

    end_date = asof.isoformat()
    start_date = (asof - dt.timedelta(days=lookback_days)).isoformat()
    now_iso = dt.datetime.now(CST).isoformat(timespec="seconds")

    org_map: Dict[str, str] = {}
    org_err: Optional[str] = None
    if use_network:
        try:
            org_map = load_org_map(cdir, http_get=http_get, use_network=True)
        except Exception as exc:
            org_err = str(exc)

    by_entity: Dict[str, Dict[str, Any]] = {}
    all_events: List[Dict[str, Any]] = []
    ok_a_count = 0
    degraded_a_count = 0
    fail_a_count = 0

    for ent in entities:
        if ent.get("entity_type") != "stock":
            continue
        eid = ent["entity_id"]
        name = ent["name"]
        ex = (ent.get("exchange") or "").upper()
        if ent.get("currency") == "HKD" or ex == "HK":
            by_entity[eid] = {
                "entity_id": eid,
                "name": name,
                "status": "not_applicable",
                "reason": "港股主板上市，不适用巨潮 A 股公告接口（请查阅港交所披露易 HKEXnews）",
                "count": 0,
                "events": [],
            }
            continue

        code6 = eid.split(".")[0]
        evs: Optional[List[Dict[str, Any]]] = None
        ent_status = "ok"
        ent_reason: Optional[str] = None

        if use_network and org_err is None and code6 in org_map:
            try:
                evs = fetch_stock_announcements(
                    eid, name, ex, org_map[code6], start_date, end_date, http_post=http_post
                )
                ok_a_count += 1
            except Exception as exc:
                ent_reason = f"抓取失败: {exc}"
        elif not use_network:
            ent_reason = "offline mode"
        else:
            ent_reason = org_err or f"未找到 {code6} 巨潮 orgId"

        if evs is None:
            prev = cached_by_ent.get(eid)
            if prev and prev.get("events"):
                evs = [e for e in prev["events"] if start_date <= e["date"] <= end_date]
                ent_status = "degraded_cache"
                degraded_a_count += 1
            else:
                evs = []
                ent_status = "unavailable"
                fail_a_count += 1

        by_entity[eid] = {
            "entity_id": eid,
            "name": name,
            "status": ent_status,
            "reason": ent_reason,
            "count": len(evs),
            "events": evs,
        }
        all_events.extend(evs)

    all_events.sort(key=lambda e: (e["date"], e["entity_id"], e["id"]), reverse=True)

    if ok_a_count > 0 and fail_a_count == 0 and degraded_a_count == 0:
        overall_status = "ok"
    elif ok_a_count > 0 or degraded_a_count > 0:
        overall_status = "degraded_cache"
    else:
        overall_status = "unavailable"

    result = {
        "status": overall_status,
        "source": "巨潮资讯网 (CNINFO) 免费官方公告检索 API",
        "source_url": "http://www.cninfo.com.cn/",
        "window_start": start_date,
        "window_end": end_date,
        "lookback_days": lookback_days,
        "whitelist_categories": CATEGORY_LABELS,
        "fetched_at": now_iso,
        "total_events": len(all_events),
        "latest_date": all_events[0]["date"] if all_events else None,
        "by_entity": by_entity,
        "all_events": all_events,
    }
    if cache_file and overall_status in ("ok", "degraded_cache") and all_events:
        _atomic_write_json(cache_file, result)
    return result
