#!/usr/bin/env python3
"""Sync pig-stock social heat (TikHub XHS PGY) + A-share daily bars and build static JSON.

Design principles:
- Zero secrets or machine-specific paths in code; all credentials/paths come from env or CLI args.
- Strict budget guardrail (monthly hard cap + optional per-run cap) and billing-safe HTTP (no blind retries).
- Auto-mark unsupported/empty keywords to avoid wasted paid calls.
- Deduplicate & upsert every 91-day window by (source, keyword, date) so history grows indefinitely.
- Output pure public aggregated JSON to reports/hog-heat/data/heat-latest.json.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import math
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

CST = ZoneInfo("Asia/Shanghai")
ROOT = Path(__file__).resolve().parents[1]
DEFAULT_CONFIG = ROOT / "config" / "keywords.json"
DEFAULT_OUTPUT = ROOT / "data" / "heat-latest.json"
DEFAULT_STATE_DIR = ROOT / "_local"
TIKHUB_PGY_URL = "https://api.tikhub.io/api/v1/xiaohongshu/pgy/get_keyword_daily"
TIKHUB_USER_INFO_URL = "https://api.tikhub.io/api/v1/tikhub/user/get_user_info"
EM_KLINE_URL = "https://push2his.eastmoney.com/api/qt/stock/kline/get"
TX_KLINE_URL = "https://web.ifzq.gtimg.cn/appstock/app/fqkline/get"
CALL_GAP_S = 1.2


def now_cst() -> dt.datetime:
    return dt.datetime.now(CST)


def load_env_key(env_path: Path | None) -> str | None:
    if os.environ.get("TIKHUB_API_KEY"):
        return os.environ["TIKHUB_API_KEY"].strip()
    raw_path = env_path or (Path(os.environ["TIKHUB_ENV_PATH"]) if os.environ.get("TIKHUB_ENV_PATH") else None)
    if raw_path is None or not raw_path.is_file():
        return None
    for line in raw_path.read_text(encoding="utf-8").splitlines():
        s = line.strip()
        if not s or s.startswith("#") or "=" not in s:
            continue
        k, v = s.split("=", 1)
        if k.strip() == "TIKHUB_API_KEY":
            return v.strip().strip('"').strip("'")
    return None


def _to_float(val: Any) -> float | None:
    if val is None or val == "":
        return None
    try:
        x = float(val)
        return x if math.isfinite(x) else None
    except (TypeError, ValueError):
        return None


def _round_or_none(val: float | None, digits: int = 2) -> float | None:
    if val is None or not math.isfinite(val):
        return None
    return round(float(val), digits)


def _atomic_write_json(path: Path, payload: Any, *, indent: int | None = 2) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=indent), encoding="utf-8")
    os.replace(tmp, path)


def load_history(state_dir: Path) -> pd.DataFrame:
    cols = [
        "source", "keyword", "date", "search_score", "user_num",
        "note_num", "imp_num", "read_num", "engage_num", "fetched_at",
    ]
    pq = state_dir / "keyword_daily.parquet"
    if pq.is_file():
        df = pd.read_parquet(pq)
        for c in cols:
            if c not in df.columns:
                df[c] = np.nan
        return df[cols].copy()
    return pd.DataFrame(columns=cols)


def save_history(state_dir: Path, df: pd.DataFrame) -> None:
    state_dir.mkdir(parents=True, exist_ok=True)
    pq = state_dir / "keyword_daily.parquet"
    tmp = pq.with_suffix(".parquet.tmp")
    out = df.drop_duplicates(["source", "keyword", "date"], keep="last").sort_values(
        ["source", "keyword", "date"]
    ).reset_index(drop=True)
    out.to_parquet(tmp, index=False)
    os.replace(tmp, pq)


def load_fetch_state(state_dir: Path) -> dict[str, Any]:
    path = state_dir / "fetch_state.json"
    if path.is_file():
        return json.loads(path.read_text(encoding="utf-8"))
    return {}


def save_fetch_state(state_dir: Path, state: dict[str, Any]) -> None:
    _atomic_write_json(state_dir / "fetch_state.json", state, indent=2)


def monthly_spent_usd(state_dir: Path, month_prefix: str) -> tuple[int, float]:
    log_path = state_dir / "usage_log.jsonl"
    if not log_path.is_file():
        return 0, 0.0
    calls = 0
    spent = 0.0
    for line in log_path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            continue
        if str(row.get("at", "")).startswith(month_prefix) and row.get("billed", True):
            calls += 1
            spent += float(row.get("cost_usd", 0.0))
    return calls, round(spent, 4)


def append_usage_log(state_dir: Path, record: dict[str, Any]) -> None:
    state_dir.mkdir(parents=True, exist_ok=True)
    log_path = state_dir / "usage_log.jsonl"
    with log_path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, ensure_ascii=False) + "\n")


def parse_pgy_daily(payload: dict[str, Any], keyword: str, fetched_at: str, source: str = "xhs_pgy") -> list[dict[str, Any]]:
    inner = payload.get("data")
    if isinstance(inner, dict) and isinstance(inner.get("data"), dict):
        daily = inner["data"].get("dailyData") or []
    elif isinstance(inner, dict) and isinstance(inner.get("dailyData"), list):
        daily = inner["dailyData"]
    else:
        daily = []
    rows = []
    for item in daily:
        if not isinstance(item, dict):
            continue
        d = item.get("dateKey")
        if not d:
            continue
        rows.append({
            "source": source,
            "keyword": keyword,
            "date": str(d)[:10],
            "search_score": _to_float(item.get("searchScore")),
            "user_num": _to_float(item.get("userNum")),
            "note_num": _to_float(item.get("noteNum")),
            "imp_num": _to_float(item.get("impNum")),
            "read_num": _to_float(item.get("readNum")),
            "engage_num": _to_float(item.get("engageNum")),
            "fetched_at": fetched_at,
        })
    return rows


def seed_from_sample(sample_path: Path, state_dir: Path, config: dict[str, Any]) -> dict[str, Any]:
    raw_items = json.loads(sample_path.read_text(encoding="utf-8"))
    allowed = {k["keyword"]: k for k in config["keywords"]}
    hist = load_history(state_dir)
    state = load_fetch_state(state_dir)
    added_rows = []
    seeded = []
    for item in raw_items:
        kw = (item.get("body") or {}).get("search_word")
        if not kw or kw not in allowed:
            continue
        resp = item.get("response") or {}
        fetched_at = now_cst().isoformat(timespec="seconds")
        rows = parse_pgy_daily(resp, kw, fetched_at)
        valid = [r for r in rows if r["search_score"] is not None or r["user_num"] is not None]
        if valid:
            added_rows.extend(rows)
            dates = sorted(r["date"] for r in rows)
            state[f"xhs_pgy:{kw}"] = {
                "source": "xhs_pgy",
                "keyword": kw,
                "status": "ok",
                "last_fetched_at": fetched_at,
                "last_date": dates[-1],
                "first_date": dates[0],
                "days_count": len(dates),
                "seeded_from_sample": True,
                "consecutive_errors": 0,
            }
            seeded.append({"keyword": kw, "days": len(dates), "range": f"{dates[0]}..{dates[-1]}"})
    if added_rows:
        added_df = pd.DataFrame(added_rows)
        hist = added_df if hist.empty else pd.concat([hist, added_df], ignore_index=True)
        save_history(state_dir, hist)
        save_fetch_state(state_dir, state)
    return {"seeded": seeded}


def check_tikhub_balance(api_key: str) -> dict[str, Any] | None:
    try:
        req = urllib.request.Request(
            TIKHUB_USER_INFO_URL,
            headers={"Authorization": f"Bearer {api_key}", "User-Agent": "AlphaNotes-PigHeat/1.0"},
        )
        with urllib.request.urlopen(req, timeout=20) as resp:
            d = json.loads(resp.read().decode("utf-8"))
        ud = d.get("user_data") or {}
        return {
            "balance": ud.get("balance"),
            "free_credit": ud.get("free_credit"),
            "is_active": ud.get("is_active"),
        }
    except Exception:
        return None


def fetch_pgy_keyword(api_key: str, keyword: str) -> tuple[int, dict[str, Any], float]:
    """Single billing-safe POST request (never blindly retries HTTP 200/4xx/5xx)."""
    body = json.dumps({"search_word": keyword}, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        TIKHUB_PGY_URL,
        data=body,
        method="POST",
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            "User-Agent": "AlphaNotes-PigHeat/1.0",
        },
    )
    t0 = time.monotonic()
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            status = resp.status
            payload = json.loads(resp.read().decode("utf-8"))
            return status, payload, round(time.monotonic() - t0, 2)
    except urllib.error.HTTPError as exc:
        try:
            err_body = json.loads(exc.read().decode("utf-8", errors="replace"))
        except Exception:
            err_body = {"error": str(exc)}
        return exc.code, err_body, round(time.monotonic() - t0, 2)


def is_keyword_due(item: dict[str, Any], entry: dict[str, Any] | None, today: dt.date, *, force: bool, probe_missing: bool) -> tuple[bool, str]:
    if not item.get("enabled", True):
        return False, "disabled"
    if entry and entry.get("status") == "unsupported" and not force:
        return False, "unsupported"
    if force:
        return True, "forced"
    if entry is None or entry.get("last_fetched_at") is None:
        return True, "never_fetched"
    if probe_missing:
        return False, "already_fetched"
    last_ts = dt.datetime.fromisoformat(entry["last_fetched_at"])
    last_day = last_ts.astimezone(CST).date()
    gap = (today - last_day).days
    if gap <= 0:
        return False, "fetched_today"
    if entry.get("status") == "error":
        return True, "retry_after_error"
    mode = item.get("schedule_mode", "trading_day")
    wd = today.weekday()  # 0=Mon .. 6=Sun
    if mode == "trading_day":
        return (wd < 5 and gap >= 1), "trading_day_due" if wd < 5 else "weekend_skip"
    if mode == "twice_weekly":
        return (wd in (0, 3) or gap >= 4), "twice_weekly_due" if (wd in (0, 3) or gap >= 4) else "not_due_day"
    if mode == "every_2d":
        return gap >= 2, "every_2d_due" if gap >= 2 else "not_due"
    if mode == "weekly":
        return (wd == 0 or gap >= 7), "weekly_due" if (wd == 0 or gap >= 7) else "not_due"
    return gap >= 1, "default_due"


def _direct_opener() -> urllib.request.OpenerDirector:
    """Bypass local HTTP proxies for domestic market data endpoints."""
    return urllib.request.build_opener(urllib.request.ProxyHandler({}))


def fetch_em_kline(code: str, exchange: str, start_yyyymmdd: str, end_yyyymmdd: str) -> pd.DataFrame:
    secid = ("1." if exchange == "sh" else "0.") + code
    params = urllib.parse.urlencode({
        "secid": secid,
        "fields1": "f1,f2,f3,f4,f5,f6",
        "fields2": "f51,f52,f53,f54,f55,f56,f57,f58,f59,f60,f61",
        "klt": "101",
        "fqt": "0",
        "beg": start_yyyymmdd,
        "end": end_yyyymmdd,
        "lmt": "1000",
    })
    req = urllib.request.Request(
        f"{EM_KLINE_URL}?{params}",
        headers={
            "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/126.0 Safari/537.36",
            "Referer": "https://quote.eastmoney.com/",
        },
    )
    opener = _direct_opener()
    with opener.open(req, timeout=20) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    klines = ((data.get("data") or {}).get("klines")) or []
    rows = []
    for line in klines:
        p = line.split(",")
        rows.append({
            "date": p[0],
            "code": f"{exchange}.{code}",
            "open": _to_float(p[1]),
            "close": _to_float(p[2]),
            "high": _to_float(p[3]),
            "low": _to_float(p[4]),
            "volume": _to_float(p[5]),
            "amount": _to_float(p[6]),
            "pctChg": _to_float(p[8]),
            "turn": _to_float(p[10]) if len(p) > 10 and p[10] != "-" else None,
        })
    return pd.DataFrame(rows)


def fetch_tx_kline(code: str, exchange: str, start_iso: str, end_iso: str) -> pd.DataFrame:
    sym = f"{exchange}{code}"
    url = f"{TX_KLINE_URL}?param={sym},day,{start_iso},{end_iso},640,"
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/126.0 Safari/537.36"},
    )
    opener = _direct_opener()
    with opener.open(req, timeout=20) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    node = (data.get("data") or {}).get(sym) or {}
    raw_rows = node.get("day") or []
    rows = []
    prev_close = None
    for p in raw_rows:
        close = _to_float(p[2])
        vol_lots = _to_float(p[5])
        pct = ((close - prev_close) / prev_close * 100.0) if (close is not None and prev_close) else None
        # Tencent day bar p[5] is volume in lots (100 shares); approximate amount if missing
        amount = None
        if len(p) > 8 and isinstance(p[8], (int, float, str)):
            amount = _to_float(p[8])
        if amount is None and close is not None and vol_lots is not None:
            amount = vol_lots * 100.0 * close
        rows.append({
            "date": str(p[0])[:10],
            "code": f"{exchange}.{code}",
            "open": _to_float(p[1]),
            "close": close,
            "high": _to_float(p[3]),
            "low": _to_float(p[4]),
            "volume": vol_lots * 100.0 if vol_lots is not None else None,
            "amount": amount,
            "pctChg": pct,
            "turn": None,
        })
        prev_close = close
    return pd.DataFrame(rows)


def load_or_fetch_price(
    code: str,
    exchange: str,
    state_dir: Path,
    baostock_dir: Path | None,
    min_date: str,
    max_date: str,
    *,
    refresh_missing: bool = True,
) -> pd.DataFrame:
    sym = f"{exchange}.{code}"
    frames = []
    if baostock_dir and (baostock_dir / f"{sym}.parquet").is_file():
        df = pd.read_parquet(baostock_dir / f"{sym}.parquet")
        df["date"] = df["date"].astype(str).str[:10]
        frames.append(df[["date", "close", "pctChg", "amount", "volume"]].copy())

    extra_path = state_dir / "extra_prices" / f"{sym}.parquet"
    if extra_path.is_file():
        edf = pd.read_parquet(extra_path)
        edf["date"] = edf["date"].astype(str).str[:10]
        frames.append(edf[["date", "close", "pctChg", "amount", "volume"]].copy())

    combined = pd.concat(frames, ignore_index=True).drop_duplicates("date", keep="last").sort_values("date") if frames else pd.DataFrame(columns=["date", "close", "pctChg", "amount", "volume"])

    # Determine if we need to fetch recent free bars
    need_fetch = False
    if combined.empty:
        need_fetch = True
    else:
        latest = combined["date"].max()
        target_dt = dt.date.fromisoformat(max_date)
        latest_dt = dt.date.fromisoformat(latest)
        if (target_dt - latest_dt).days >= 3:
            need_fetch = True

    if need_fetch and refresh_missing:
        beg = (dt.date.fromisoformat(min_date) - dt.timedelta(days=30)).isoformat()
        end = dt.date.today().isoformat()
        fetched = pd.DataFrame()
        for fetcher in (
            lambda: fetch_tx_kline(code, exchange, beg, end),
            lambda: fetch_em_kline(code, exchange, beg.replace("-", ""), end.replace("-", "")),
        ):
            try:
                cand = fetcher()
                if not cand.empty:
                    fetched = cand
                    break
            except Exception as exc:
                print(f"[price] fallback fetch error for {sym}: {exc}", file=sys.stderr)
            time.sleep(0.3)
        if not fetched.empty:
            extra_path.parent.mkdir(parents=True, exist_ok=True)
            fetched_sub = fetched[["date", "close", "pctChg", "amount", "volume"]].copy()
            merged_extra = fetched_sub if combined.empty else pd.concat([combined, fetched_sub], ignore_index=True)
            merged_extra = merged_extra.drop_duplicates("date", keep="last").sort_values("date").reset_index(drop=True)
            merged_extra.to_parquet(extra_path, index=False)
            combined = merged_extra

    if not combined.empty:
        combined["close"] = pd.to_numeric(combined["close"], errors="coerce")
        combined["pctChg"] = pd.to_numeric(combined["pctChg"], errors="coerce")
        combined["amount"] = pd.to_numeric(combined["amount"], errors="coerce")
        combined["volume"] = pd.to_numeric(combined["volume"], errors="coerce")
    return combined


def spearman_corr(x: list[float], y: list[float]) -> float | None:
    if len(x) < 10:
        return None
    sx = pd.Series(x).rank()
    sy = pd.Series(y).rank()
    if sx.std() == 0 or sy.std() == 0:
        return None
    c = sx.corr(sy)
    return _round_or_none(float(c), 3) if pd.notna(c) else None


def build_core_index(price_map: dict[str, pd.DataFrame], all_dates: list[str]) -> pd.DataFrame:
    """Equal-weight daily index (base=100) across all monitored pig stocks."""
    if not price_map:
        return pd.DataFrame(columns=["date", "close", "pctChg", "amount"])
    frames = []
    for sym, df in price_map.items():
        if df.empty:
            continue
        sub = df[["date", "pctChg", "amount"]].copy()
        sub = sub[sub["date"].isin(all_dates)]
        sub["sym"] = sym
        frames.append(sub)
    if not frames:
        return pd.DataFrame(columns=["date", "close", "pctChg", "amount"])
    cat = pd.concat(frames, ignore_index=True)
    agg = cat.groupby("date", as_index=False).agg(
        pctChg=("pctChg", "mean"),
        amount=("amount", "sum"),
    ).sort_values("date").reset_index(drop=True)
    nav = 100.0
    closes = []
    for i, row in agg.iterrows():
        if i == 0 or pd.isna(row["pctChg"]):
            closes.append(nav)
        else:
            nav = nav * (1.0 + float(row["pctChg"]) / 100.0)
            closes.append(nav)
    agg["close"] = closes
    return agg[["date", "close", "pctChg", "amount"]]


def build_public_json(
    config: dict[str, Any],
    state_dir: Path,
    output_path: Path,
    baostock_dir: Path | None,
    *,
    skip_price_fetch: bool = False,
) -> dict[str, Any]:
    hist = load_history(state_dir)
    fstate = load_fetch_state(state_dir)
    hist_xhs = hist[hist["source"] == "xhs_pgy"].copy() if not hist.empty else pd.DataFrame()

    all_dates = sorted(hist_xhs["date"].dropna().unique().tolist()) if not hist_xhs.empty else []
    min_date = all_dates[0] if all_dates else (dt.date.today() - dt.timedelta(days=95)).isoformat()
    max_date = all_dates[-1] if all_dates else dt.date.today().isoformat()

    price_map: dict[str, pd.DataFrame] = {}
    for item in config["keywords"]:
        if item.get("code") and item.get("exchange"):
            sym = f"{item['exchange']}.{item['code']}"
            price_map[sym] = load_or_fetch_price(
                item["code"],
                item["exchange"],
                state_dir,
                baostock_dir,
                min_date,
                max_date,
                refresh_missing=not skip_price_fetch,
            )

    core_idx = build_core_index(price_map, all_dates)
    latest_price_date = core_idx["date"].max() if not core_idx.empty else None

    keyword_entries = []
    composite_series_map: dict[str, list[float]] = {}

    for item in config["keywords"]:
        kw = item["keyword"]
        st = fstate.get(f"xhs_pgy:{kw}") or {}
        sub = hist_xhs[hist_xhs["keyword"] == kw].sort_values("date").copy() if not hist_xhs.empty else pd.DataFrame()
        valid_sub = sub[sub["search_score"].notna() | sub["user_num"].notna()] if not sub.empty else pd.DataFrame()

        code = item.get("code")
        ex = item.get("exchange")
        sym = f"{ex}.{code}" if (code and ex) else None
        px_df = price_map.get(sym, pd.DataFrame()) if sym else core_idx
        price_label = f"{kw}收盘价(元)" if sym else "生猪核心池等权指数(起点=100)"

        if valid_sub.empty:
            keyword_entries.append({
                "keyword": kw,
                "slug": item["slug"],
                "tier": item["tier"],
                "category": item["category"],
                "code": code,
                "exchange": ex,
                "price_label": price_label,
                "schedule_mode": item["schedule_mode"],
                "note": item.get("note", ""),
                "status": st.get("status", "unsupported"),
                "days_count": 0,
                "latest_date": None,
                "search_score": None,
                "user_num": None,
                "note_num": None,
                "read_num": None,
                "engage_num": None,
                "ma7_score": None,
                "pct_1d": None,
                "pct_7d": None,
                "ratio_7d": None,
                "z_30d": None,
                "status_tag": "未收录",
                "latest_price_date": None,
                "close": None,
                "pct_chg": None,
                "ret_5d": None,
                "amount_yi": None,
                "divergence": None,
                "spark14": [],
                "peaks": [],
                "correlations": None,
                "series": None,
            })
            continue

        # Merge heat and price on full calendar dates of this keyword
        px_lookup = {}
        if not px_df.empty:
            for _, r in px_df.iterrows():
                px_lookup[str(r["date"])[:10]] = {
                    "close": _to_float(r.get("close")),
                    "pct_chg": _to_float(r.get("pctChg")),
                    "amount_yi": (_to_float(r.get("amount")) / 1e8) if _to_float(r.get("amount")) is not None else None,
                }

        sub = sub.reset_index(drop=True)
        sub["ma7"] = sub["search_score"].rolling(7, min_periods=3).mean()

        dates = sub["date"].tolist()
        scores = [_round_or_none(_to_float(v), 1) for v in sub["search_score"].tolist()]
        ma7s = [_round_or_none(_to_float(v), 1) for v in sub["ma7"].tolist()]
        users = [_round_or_none(_to_float(v), 0) for v in sub["user_num"].tolist()]
        notes = [_round_or_none(_to_float(v), 0) for v in sub["note_num"].tolist()]
        reads = [_round_or_none(_to_float(v), 0) for v in sub["read_num"].tolist()]
        engages = [_round_or_none(_to_float(v), 0) for v in sub["engage_num"].tolist()]

        closes, pct_chgs, amounts_yi, is_td = [], [], [], []
        for d in dates:
            p = px_lookup.get(d)
            if p and p["close"] is not None:
                closes.append(_round_or_none(p["close"], 2))
                pct_chgs.append(_round_or_none(p["pct_chg"], 2))
                amounts_yi.append(_round_or_none(p["amount_yi"], 3))
                is_td.append(1)
            else:
                closes.append(None)
                pct_chgs.append(None)
                amounts_yi.append(None)
                is_td.append(0)

        # Derived metrics from latest valid score
        s_valid = sub["search_score"].dropna()
        latest_score = float(s_valid.iloc[-1]) if len(s_valid) >= 1 else None
        prev1_score = float(s_valid.iloc[-2]) if len(s_valid) >= 2 else None
        prev7_mean = float(s_valid.iloc[-8:-1].mean()) if len(s_valid) >= 4 else None
        win30 = s_valid.iloc[-30:] if len(s_valid) >= 10 else s_valid
        mean30 = float(win30.mean()) if len(win30) else None
        std30 = float(win30.std(ddof=0)) if len(win30) else None

        pct_1d = ((latest_score - prev1_score) / prev1_score) if (latest_score is not None and prev1_score and prev1_score > 0) else None
        ratio_7d = (latest_score / prev7_mean) if (latest_score is not None and prev7_mean and prev7_mean > 0) else None
        pct_7d = (ratio_7d - 1.0) if ratio_7d is not None else None
        z_30d = ((latest_score - mean30) / std30) if (latest_score is not None and mean30 is not None and std30 and std30 > 0) else None

        if (ratio_7d is not None and ratio_7d >= 1.8) or (z_30d is not None and z_30d >= 2.0):
            status_tag = "飙升"
        elif (ratio_7d is not None and ratio_7d >= 1.3) or (z_30d is not None and z_30d >= 1.0):
            status_tag = "升温"
        elif (ratio_7d is not None and ratio_7d <= 0.65) or (z_30d is not None and z_30d <= -1.0):
            status_tag = "降温"
        else:
            status_tag = "平稳"

        # Latest trading day price & 5d return
        td_indices = [i for i, flag in enumerate(is_td) if flag == 1]
        latest_px_date = dates[td_indices[-1]] if td_indices else None
        latest_close = closes[td_indices[-1]] if td_indices else None
        latest_pct_chg = pct_chgs[td_indices[-1]] if td_indices else None
        latest_amount_yi = amounts_yi[td_indices[-1]] if td_indices else None
        ret_5d = None
        if len(td_indices) >= 6:
            c_now = closes[td_indices[-1]]
            c_prev5 = closes[td_indices[-6]]
            if c_now and c_prev5:
                ret_5d = (c_now - c_prev5) / c_prev5

        divergence = None
        if sym and z_30d is not None and ret_5d is not None:
            if z_30d >= 1.5 and ret_5d <= 0.0:
                divergence = "热度升温·股价滞涨"
            elif ret_5d >= 0.05 and z_30d <= 0.0:
                divergence = "股价强势·热度冷清"

        # Top 3 peak dates in recent 91 days (separated by >= 3 days to avoid adjacent duplicates)
        recent_idx = list(range(max(0, len(dates) - 91), len(dates)))
        ranked = sorted(
            [i for i in recent_idx if scores[i] is not None],
            key=lambda i: scores[i],
            reverse=True,
        )
        peaks = []
        for idx in ranked:
            d_obj = dt.date.fromisoformat(dates[idx])
            if any(abs((d_obj - dt.date.fromisoformat(pk["date"])).days) < 3 for pk in peaks):
                continue
            # find nearest trading day on or after peak date (or before)
            near_td = next((j for j in range(idx, min(len(dates), idx + 4)) if is_td[j]), None)
            if near_td is None:
                near_td = next((j for j in range(idx, max(-1, idx - 4), -1) if is_td[j]), None)
            peaks.append({
                "date": dates[idx],
                "search_score": scores[idx],
                "trading_date": dates[near_td] if near_td is not None else None,
                "close": closes[near_td] if near_td is not None else None,
                "pct_chg": pct_chgs[near_td] if near_td is not None else None,
            })
            if len(peaks) >= 3:
                break

        # Trading-day aligned correlations (roll non-trading-day heat into next trading day via mean)
        td_rows = []
        buf_scores = []
        for i in range(len(dates)):
            if scores[i] is not None:
                buf_scores.append(scores[i])
            if is_td[i] == 1:
                if buf_scores and closes[i] is not None:
                    td_rows.append({
                        "date": dates[i],
                        "heat": float(np.mean(buf_scores)),
                        "close": closes[i],
                        "pct_chg": pct_chgs[i],
                        "amount_yi": amounts_yi[i],
                    })
                buf_scores = []
        td_recent = td_rows[-60:]
        x_heat, y_amt = [], []
        x_hchg, y_ret_same = [], []
        x_hchg5, y_ret_5d = [], []
        for k in range(len(td_recent)):
            if td_recent[k]["amount_yi"] is not None:
                x_heat.append(td_recent[k]["heat"])
                y_amt.append(td_recent[k]["amount_yi"])
            if k >= 1 and td_recent[k - 1]["heat"] > 0 and td_recent[k]["pct_chg"] is not None:
                hchg = (td_recent[k]["heat"] - td_recent[k - 1]["heat"]) / td_recent[k - 1]["heat"]
                x_hchg.append(hchg)
                y_ret_same.append(td_recent[k]["pct_chg"])
                if k + 5 < len(td_recent) and td_recent[k]["close"] and td_recent[k + 5]["close"]:
                    x_hchg5.append(hchg)
                    y_ret_5d.append((td_recent[k + 5]["close"] - td_recent[k]["close"]) / td_recent[k]["close"])

        correlations = {
            "heat_vs_amount": spearman_corr(x_heat, y_amt),
            "heat_chg_vs_ret_same": spearman_corr(x_hchg, y_ret_same),
            "heat_chg_vs_ret_5d": spearman_corr(x_hchg5, y_ret_5d),
            "n_days": len(td_recent),
        }

        # Contribute to composite index (normalize each active keyword by its own median=100)
        med = float(s_valid.median()) if len(s_valid) and float(s_valid.median()) > 0 else None
        if med:
            for d, sc in zip(dates, scores):
                if sc is not None:
                    composite_series_map.setdefault(d, []).append(sc / med * 100.0)

        keyword_entries.append({
            "keyword": kw,
            "slug": item["slug"],
            "tier": item["tier"],
            "category": item["category"],
            "code": code,
            "exchange": ex,
            "price_label": price_label,
            "schedule_mode": item["schedule_mode"],
            "note": item.get("note", ""),
            "status": "ok",
            "days_count": len(dates),
            "latest_date": dates[-1],
            "search_score": _round_or_none(latest_score, 1),
            "user_num": users[-1],
            "note_num": notes[-1],
            "read_num": reads[-1],
            "engage_num": engages[-1],
            "ma7_score": ma7s[-1],
            "pct_1d": _round_or_none(pct_1d, 4),
            "pct_7d": _round_or_none(pct_7d, 4),
            "ratio_7d": _round_or_none(ratio_7d, 2),
            "z_30d": _round_or_none(z_30d, 2),
            "status_tag": status_tag,
            "latest_price_date": latest_px_date,
            "close": latest_close,
            "pct_chg": latest_pct_chg,
            "ret_5d": _round_or_none(ret_5d, 4),
            "amount_yi": latest_amount_yi,
            "divergence": divergence,
            "spark14": scores[-14:],
            "peaks": peaks,
            "correlations": correlations,
            "series": {
                "dates": dates,
                "search_score": scores,
                "ma7_score": ma7s,
                "user_num": users,
                "note_num": notes,
                "read_num": reads,
                "engage_num": engages,
                "close": closes,
                "pct_chg": pct_chgs,
                "amount_yi": amounts_yi,
                "is_trading_day": is_td,
            },
        })

    # Composite heat index across active keywords
    comp_dates = sorted(composite_series_map.keys())
    comp_vals = [round(float(np.mean(composite_series_map[d])), 1) for d in comp_dates]
    comp_latest = comp_vals[-1] if comp_vals else None
    comp_prev1 = comp_vals[-2] if len(comp_vals) >= 2 else None
    comp_prev7 = float(np.mean(comp_vals[-8:-1])) if len(comp_vals) >= 4 else None
    comp_pct_1d = ((comp_latest - comp_prev1) / comp_prev1) if (comp_latest and comp_prev1) else None
    comp_pct_7d = ((comp_latest - comp_prev7) / comp_prev7) if (comp_latest and comp_prev7) else None

    active_kws = [k for k in keyword_entries if k["status"] == "ok"]
    stock_kws = [k for k in active_kws if k["code"] and k["search_score"] is not None]
    hottest_stock = max(stock_kws, key=lambda k: k["search_score"]) if stock_kws else None
    movers = [k for k in active_kws if k["ratio_7d"] is not None]
    top_mover = max(movers, key=lambda k: k["ratio_7d"]) if movers else None
    div_kws = [k for k in active_kws if k["divergence"]]

    now = now_cst()
    payload = {
        "schema_version": 1,
        "meta": {
            "updated_at": now.isoformat(timespec="seconds"),
            "updated_display": now.strftime("%Y-%m-%d %H:%M CST"),
            "latest_heat_date": max_date if all_dates else None,
            "latest_price_date": latest_price_date,
            "active_keywords_count": len(active_kws),
            "unsupported_keywords_count": len(keyword_entries) - len(active_kws),
            "total_keywords_count": len(keyword_entries),
            "schedule_summary": config.get("schedule_summary", ""),
            "sources": config.get("sources", []),
        },
        "kpis": {
            "composite_index": {
                "value": comp_latest,
                "pct_1d": _round_or_none(comp_pct_1d, 4),
                "pct_7d": _round_or_none(comp_pct_7d, 4),
                "dates": comp_dates[-91:],
                "values": comp_vals[-91:],
            },
            "hottest_stock": {
                "keyword": hottest_stock["keyword"],
                "code": hottest_stock["code"],
                "search_score": hottest_stock["search_score"],
                "pct_1d": hottest_stock["pct_1d"],
            } if hottest_stock else None,
            "top_mover": {
                "keyword": top_mover["keyword"],
                "category": top_mover["category"],
                "ratio_7d": top_mover["ratio_7d"],
                "pct_7d": top_mover["pct_7d"],
                "search_score": top_mover["search_score"],
            } if top_mover else None,
            "divergence": {
                "count": len(div_kws),
                "items": [{"keyword": k["keyword"], "tag": k["divergence"]} for k in div_kws],
            },
        },
        "keywords": keyword_entries,
    }
    _atomic_write_json(output_path, payload, indent=None)
    return {
        "output": str(output_path),
        "bytes": output_path.stat().st_size,
        "active": len(active_kws),
        "unsupported": len(keyword_entries) - len(active_kws),
        "latest_heat_date": payload["meta"]["latest_heat_date"],
        "latest_price_date": latest_price_date,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Sync pig-stock social heat and build static JSON for AlphaNotes.")
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG)
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    parser.add_argument("--state-dir", type=Path, default=Path(os.environ.get("HEAT_STATE_DIR", str(DEFAULT_STATE_DIR))))
    parser.add_argument("--env-file", type=Path, default=None)
    parser.add_argument("--baostock-dir", type=Path, default=Path(os.environ["BAOSTOCK_DAILY_DIR"]) if os.environ.get("BAOSTOCK_DAILY_DIR") else None)
    parser.add_argument("--seed-sample", type=Path, default=None, help="Import existing TikHub probe JSON with zero cost")
    parser.add_argument("--probe-missing", action="store_true", help="Only fetch keywords not yet in fetch_state")
    parser.add_argument("--keywords", default=None, help="Comma-separated subset of keywords to fetch")
    parser.add_argument("--force", action="store_true", help="Force refresh due check (and unsupported if --keywords set)")
    parser.add_argument("--max-run-cost", type=float, default=None, help="Hard USD cap for this single run")
    parser.add_argument("--dry-run", action="store_true", help="Show due keywords and cost without calling TikHub")
    parser.add_argument("--rebuild-only", action="store_true", help="Rebuild JSON from local state without TikHub calls")
    parser.add_argument("--skip-price-fetch", action="store_true", help="Do not hit network for missing stock bars")
    args = parser.parse_args()

    config = json.loads(args.config.read_text(encoding="utf-8"))
    state_dir: Path = args.state_dir
    state_dir.mkdir(parents=True, exist_ok=True)
    summary: dict[str, Any] = {"at": now_cst().isoformat(timespec="seconds")}

    if args.seed_sample:
        summary["seed"] = seed_from_sample(args.seed_sample, state_dir, config)

    unit_cost = float(config.get("unit_cost_usd", 0.02))
    monthly_budget = float(config.get("monthly_budget_usd", 6.0))
    now = now_cst()
    today = now.date()
    month_prefix = today.strftime("%Y-%m")
    month_calls, month_spent = monthly_spent_usd(state_dir, month_prefix)
    summary["month_budget"] = {"month": month_prefix, "calls_before": month_calls, "spent_before_usd": month_spent, "cap_usd": monthly_budget}

    if not args.rebuild_only:
        fstate = load_fetch_state(state_dir)
        subset = {s.strip() for s in args.keywords.split(",") if s.strip()} if args.keywords else None
        due_list = []
        skipped = []
        for item in config["keywords"]:
            kw = item["keyword"]
            if subset and kw not in subset:
                continue
            due, reason = is_keyword_due(item, fstate.get(f"xhs_pgy:{kw}"), today, force=args.force, probe_missing=args.probe_missing)
            if due:
                due_list.append((item, reason))
            else:
                skipped.append({"keyword": kw, "reason": reason})

        summary["due"] = [{"keyword": it["keyword"], "reason": r} for it, r in due_list]
        summary["skipped"] = skipped
        summary["estimated_run_cost_usd"] = round(len(due_list) * unit_cost, 4)

        if args.dry_run:
            print(json.dumps(summary, ensure_ascii=False, indent=2))
            return 0

        if due_list:
            api_key = load_env_key(args.env_file)
            if not api_key:
                print("ERROR: TIKHUB_API_KEY not found in env or env file.", file=sys.stderr)
                return 2
            bal_before = check_tikhub_balance(api_key)
            summary["balance_before"] = bal_before

            hist = load_history(state_dir)
            new_rows: list[dict[str, Any]] = []
            fetched_results = []
            run_spent = 0.0

            for idx, (item, _reason) in enumerate(due_list):
                kw = item["keyword"]
                if month_spent + run_spent + unit_cost > monthly_budget + 1e-9:
                    fetched_results.append({"keyword": kw, "status": "budget_cap_hit"})
                    break
                if args.max_run_cost is not None and run_spent + unit_cost > args.max_run_cost + 1e-9:
                    fetched_results.append({"keyword": kw, "status": "run_cap_hit"})
                    break
                if idx > 0:
                    time.sleep(CALL_GAP_S)

                status_code, resp, secs = fetch_pgy_keyword(api_key, kw)
                fetched_at = now_cst().isoformat(timespec="seconds")
                billed = status_code == 200
                cost = unit_cost if billed else 0.0
                run_spent = round(run_spent + cost, 4)
                append_usage_log(state_dir, {
                    "at": fetched_at,
                    "source": "xhs_pgy",
                    "keyword": kw,
                    "http_status": status_code,
                    "billed": billed,
                    "cost_usd": cost,
                    "secs": secs,
                })

                if status_code in (401, 402):
                    fetched_results.append({"keyword": kw, "status": "auth_or_balance_error", "http_status": status_code})
                    break

                if status_code != 200:
                    prev = fstate.get(f"xhs_pgy:{kw}") or {}
                    fstate[f"xhs_pgy:{kw}"] = {
                        **prev,
                        "source": "xhs_pgy",
                        "keyword": kw,
                        "status": "error",
                        "last_fetched_at": fetched_at,
                        "last_http_status": status_code,
                        "consecutive_errors": int(prev.get("consecutive_errors", 0)) + 1,
                    }
                    fetched_results.append({"keyword": kw, "status": "http_error", "http_status": status_code, "secs": secs})
                    continue

                # Archive raw response locally (gitignored)
                raw_path = state_dir / "raw" / "xhs_pgy" / f"dt={today.isoformat()}" / f"{item['slug']}.json"
                _atomic_write_json(raw_path, {
                    "requested_at": fetched_at,
                    "keyword": kw,
                    "http_status": status_code,
                    "secs": secs,
                    "response": resp,
                }, indent=None)

                rows = parse_pgy_daily(resp, kw, fetched_at)
                valid = [r for r in rows if r["search_score"] is not None or r["user_num"] is not None]
                if not valid:
                    fstate[f"xhs_pgy:{kw}"] = {
                        "source": "xhs_pgy",
                        "keyword": kw,
                        "status": "unsupported",
                        "last_fetched_at": fetched_at,
                        "days_count": 0,
                        "consecutive_errors": 0,
                        "pgy_msg": (resp.get("data") or {}).get("msg") if isinstance(resp.get("data"), dict) else None,
                    }
                    fetched_results.append({"keyword": kw, "status": "unsupported", "days": 0, "secs": secs, "billed_usd": cost})
                else:
                    new_rows.extend(rows)
                    dates = sorted(r["date"] for r in rows)
                    med_score = float(pd.Series([r["search_score"] for r in valid if r["search_score"] is not None]).median()) if any(r["search_score"] is not None for r in valid) else None
                    fstate[f"xhs_pgy:{kw}"] = {
                        "source": "xhs_pgy",
                        "keyword": kw,
                        "status": "ok",
                        "last_fetched_at": fetched_at,
                        "first_date": dates[0],
                        "last_date": dates[-1],
                        "days_count": len(dates),
                        "consecutive_errors": 0,
                    }
                    fetched_results.append({
                        "keyword": kw,
                        "status": "ok",
                        "days": len(dates),
                        "range": f"{dates[0]}..{dates[-1]}",
                        "median_search_score": _round_or_none(med_score, 1),
                        "secs": secs,
                        "billed_usd": cost,
                    })

            if new_rows:
                new_df = pd.DataFrame(new_rows)
                hist = new_df if hist.empty else pd.concat([hist, new_df], ignore_index=True)
                save_history(state_dir, hist)
            save_fetch_state(state_dir, fstate)
            summary["fetched"] = fetched_results
            summary["run_spent_usd"] = run_spent
            summary["balance_after"] = check_tikhub_balance(api_key)

    summary["build"] = build_public_json(
        config,
        state_dir,
        args.output,
        args.baostock_dir,
        skip_price_fetch=args.skip_price_fetch,
    )
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
