#!/usr/bin/env python3
"""Cross-check config fundamentals against free public filings (EastMoney F10 datacenter).

Blocks publication when the configured BVPS or share count deviates from the filed value by
more than 2%, when the configured report period is older than the latest filed one, or when a
filed period cannot be fetched. BVPS follows the filing convention:
(parent equity - other equity instruments) / share capital.

Usage:
  python3 verify_fundamentals.py            # check config, exit 1 on any blocking mismatch
  python3 verify_fundamentals.py --propose  # print filed values for a config update
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import statistics
import sys
from pathlib import Path
from typing import Any, Callable

import requests

CONFIG = Path(__file__).resolve().parent.parent / "config" / "entities_v2.json"
EM_DC = "https://datacenter.eastmoney.com/securities/api/data/v1/get"
TOLERANCE = 0.02
COST_STALE_DAYS = 90
PERIOD_END = {"Q1": "03-31", "H1": "06-30", "Q3": "09-30", "FY": "12-31"}


def period_end(period: str) -> str:
    return f"{period[:4]}-{PERIOD_END[period[4:]]}"


def period_label(report_date: str) -> str:
    md = report_date[5:10]
    return report_date[:4] + {v: k for k, v in PERIOD_END.items()}[md]


def _secucode(ent: dict[str, Any]) -> str:
    code, ex = ent["entity_id"].split(".")
    return f"{code}.{ex}"


def em_get(sess: requests.Session, report: str, flt: str, *, source: str = "HSF10", columns: str = "ALL",
           sort: str = "REPORT_DATE", size: int = 4) -> list[dict[str, Any]]:
    r = sess.get(EM_DC, params=dict(reportName=report, columns=columns, filter=flt, sortColumns=sort,
                                    sortTypes="-1", pageSize=size, source=source, client="PC"), timeout=20)
    r.raise_for_status()
    return (r.json().get("result") or {}).get("data") or []


def filed_values(sess: requests.Session, ent: dict[str, Any], period: str | None = None) -> dict[str, Any]:
    """Latest (or requested) filed period. Values in 亿 / 元; debt ratio as a fraction."""
    sec = _secucode(ent)
    if ent["currency"] == "HKD":
        rows = em_get(sess, "RPT_HKF10_FN_MAININDICATOR", f'(SECUCODE="{sec}")', source="F10")
        if period:
            rows = [r for r in rows if r["REPORT_DATE"][:10] == period_end(period)]
        if not rows:
            raise ValueError(f"{sec}: no filed period")
        r = rows[0]
        return {
            "report_period": period_label(r["REPORT_DATE"][:10]),
            "report_date": r["REPORT_DATE"][:10],
            "bvps": float(r["BPS"]),
            "total_shares_yi": float(r["ISSUED_COMMON_SHARES"]) / 1e8,
            "parent_equity_yi": float(r["TOTAL_PARENT_EQUITY"]) / 1e8,
            "other_equity_tools_yi": 0.0,
            "debt_ratio": float(r["DEBT_ASSET_RATIO"]) / 100,
            "notice_date": None,
            "net_debt_yi": None,
        }
    main = em_get(sess, "RPT_F10_FINANCE_MAINFINADATA", f'(SECUCODE="{sec}")',
                  columns="REPORT_DATE,NOTICE_DATE,BPS,ZCFZL")
    if period:
        main = [r for r in main if r["REPORT_DATE"][:10] == period_end(period)]
    if not main:
        raise ValueError(f"{sec}: no filed period")
    m = main[0]
    day = m["REPORT_DATE"][:10]
    bs = em_get(sess, "RPT_F10_FINANCE_GBALANCE", f"(SECUCODE=\"{sec}\")(REPORT_DATE='{day}')", size=1)
    if not bs:
        raise ValueError(f"{sec}: no balance sheet for {day}")
    b = bs[0]

    def yi(key: str) -> float:
        return float(b.get(key) or 0.0) / 1e8

    debt = (yi("SHORT_LOAN") + yi("LONG_LOAN") + yi("BOND_PAYABLE") + yi("NONCURRENT_LIAB_1YEAR")
            + yi("SHORT_BOND_PAYABLE") + yi("LEASE_LIAB"))
    short_debt = yi("SHORT_LOAN") + yi("NONCURRENT_LIAB_1YEAR") + yi("SHORT_BOND_PAYABLE")
    cash = yi("MONETARYFUNDS")
    ocf_q = None
    if day.endswith("-09-30"):
        cfs = em_get(sess, "RPT_F10_FINANCE_GCASHFLOW", f'(SECUCODE="{sec}")', size=6)
        cf_map = {r["REPORT_DATE"][:10]: float(r["NETCASH_OPERATE"]) / 1e8 for r in cfs if r.get("NETCASH_OPERATE") is not None}
        prev_h1 = f"{day[:4]}-06-30"
        if day in cf_map and prev_h1 in cf_map:
            ocf_q = cf_map[day] - cf_map[prev_h1]
    return {
        "report_period": period_label(day),
        "report_date": day,
        "bvps": float(m["BPS"]),
        "total_shares_yi": yi("SHARE_CAPITAL"),
        "parent_equity_yi": yi("TOTAL_PARENT_EQUITY"),
        "other_equity_tools_yi": yi("OTHER_EQUITY_TOOL"),
        "debt_ratio": float(m["ZCFZL"]) / 100,
        "notice_date": m["NOTICE_DATE"][:10],
        "net_debt_yi": debt - cash,
        "cash_yi": cash,
        "short_debt_yi": short_debt,
        "ocf_q_yi": ocf_q,
    }


def pb_history(sess: requests.Session, ent: dict[str, Any]) -> dict[str, Any] | None:
    if ent["currency"] == "HKD":
        return None
    rows = em_get(sess, "RPT_VALUEANALYSIS_DET", f'(SECURITY_CODE="{ent["entity_id"][:6]}")', source="WEB",
                  columns="TRADE_DATE,PB_MRQ", sort="TRADE_DATE", size=1300)
    pbs = [float(r["PB_MRQ"]) for r in rows if r.get("PB_MRQ")]
    if len(pbs) < 500:
        return None
    return {"median": statistics.median(pbs), "low": min(pbs), "high": max(pbs),
            "from": rows[-1]["TRADE_DATE"][:10], "to": rows[0]["TRADE_DATE"][:10], "n": len(pbs)}


def config_bvps(f: dict[str, Any]) -> float:
    return f.get("bvps_cny") or f["bvps_local"]


def check_entity(ent: dict[str, Any], filed: dict[str, Any], latest: dict[str, Any], today: dt.date) -> tuple[list[str], list[str]]:
    errors, warnings = [], []
    f = ent["fundamentals"]
    name = ent["name"]
    if latest["report_period"] != f["report_period"]:
        errors.append(f"{name}: 底表报告期 {f['report_period']} 落后于已披露 {latest['report_period']}")
    bvps = config_bvps(f)
    if abs(bvps / filed["bvps"] - 1) > TOLERANCE:
        errors.append(f"{name}: BPS {bvps} 与公开财报 {filed['bvps']:.4f} 偏差 {abs(bvps / filed['bvps'] - 1):.2%} > 2%")
    if abs(f["total_shares_yi"] / filed["total_shares_yi"] - 1) > TOLERANCE:
        errors.append(f"{name}: 总股本 {f['total_shares_yi']} 亿与公开财报 {filed['total_shares_yi']:.4f} 亿偏差 > 2%")
    if abs(f["parent_equity_yi"] / filed["parent_equity_yi"] - 1) > TOLERANCE:
        errors.append(f"{name}: 归母净资产 {f['parent_equity_yi']} 亿与公开财报 {filed['parent_equity_yi']:.2f} 亿偏差 > 2%")
    if abs(f["debt_ratio"] - filed["debt_ratio"]) > 0.01:
        errors.append(f"{name}: 负债率 {f['debt_ratio']} 与公开财报 {filed['debt_ratio']:.4f} 不一致")
    if filed["notice_date"] and filed["notice_date"] not in (f.get("notice_date"), f.get("first_notice_date")):
        errors.append(f"{name}: 公告日 {f.get('notice_date')} 与公开财报 {filed['notice_date']} 不一致")
    for field, label in (("cash_yi", "货币资金"), ("short_debt_yi", "短期有息负债"), ("net_debt_yi", "净债务"), ("ocf_q_yi", "单季经营现金流")):
        cfg_val, filed_val = f.get(field), filed.get(field)
        if cfg_val is not None and filed_val is not None:
            tol = max(0.05, abs(filed_val) * TOLERANCE)
            if abs(cfg_val - filed_val) > tol:
                errors.append(f"{name}: {label} {cfg_val} 亿与公开财报 {filed_val:.2f} 亿偏差超限")
    month = f.get("cost_month")
    if f.get("cost_latest_kg") is not None:
        if not month:
            warnings.append(f"{name}: 成本未标注月份，页面标灰")
        else:
            end = dt.date.fromisoformat(month + "-01")
            if (today - end).days > COST_STALE_DAYS + 31:
                warnings.append(f"{name}: 成本口径 {month} 超过 90 天，页面标灰")
    return errors, warnings


def run_check(cfg: dict[str, Any], fetch: Callable[[dict[str, Any], str | None], dict[str, Any]],
              today: dt.date) -> tuple[list[str], list[str]]:
    errors, warnings = [], []
    for ent in cfg["entities"]:
        if ent["entity_type"] != "stock":
            continue
        try:
            latest = fetch(ent, None)
            filed = latest if latest["report_period"] == ent["fundamentals"]["report_period"] else fetch(
                ent, ent["fundamentals"]["report_period"])
        except (requests.RequestException, ValueError, KeyError, TypeError) as exc:
            errors.append(f"{ent['name']}: 公开财报无法核验（{exc}）")
            continue
        e, w = check_entity(ent, filed, latest, today)
        errors += e
        warnings += w
    return errors, warnings


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default=str(CONFIG))
    ap.add_argument("--propose", action="store_true")
    args = ap.parse_args()
    cfg = json.loads(Path(args.config).read_text(encoding="utf-8"))
    sess = requests.Session()
    sess.trust_env = False
    sess.headers["User-Agent"] = "Mozilla/5.0"
    if args.propose:
        for ent in cfg["entities"]:
            if ent["entity_type"] != "stock":
                continue
            v = filed_values(sess, ent)
            v["pb_hist"] = pb_history(sess, ent)
            print(ent["entity_id"], ent["name"], json.dumps(v, ensure_ascii=False))
        return 0
    today = dt.datetime.now(dt.timezone(dt.timedelta(hours=8))).date()
    errors, warnings = run_check(cfg, lambda ent, period: filed_values(sess, ent, period), today)
    for w in warnings:
        print("WARN", w)
    for e in errors:
        print("FAIL", e)
    print("fundamentals cross-check:", "FAILED" if errors else "OK")
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
