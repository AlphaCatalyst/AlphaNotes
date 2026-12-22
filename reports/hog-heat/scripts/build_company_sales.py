"""Company monthly hog sales -> config/company_sales_monthly.json (free sources only).

Seeds from the verified hog-cycle table (every row keeps its cninfo announcement URL),
then appends newer months parsed from cninfo monthly announcements. The parser must
reproduce the latest seeded month from that month's own announcement before any new
month of the same company is accepted; otherwise the company stops at the seed.
"""

from __future__ import annotations

import csv
import json
import re
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
CYCLE = REPO / "reports" / "hog-cycle-asf-2027"
SEED = CYCLE / "data" / "processed" / "monthly_sales.csv"
OUT = Path(__file__).resolve().parents[1] / "config" / "company_sales_monthly.json"
START = "2025-01"

HEADS = re.compile(r"(?:(?:销售|出栏)(?:商品)?(?:生猪|肉猪|商品猪)|(?:生猪|肉猪|商品猪)销售数量)\s*([\d,]+(?:\.\d+)?)\s*(万头|头)")
REVENUE = re.compile(r"收入\s*(?:为)?\s*([\d,]+(?:\.\d+)?)\s*(亿元|万元)")
PRICE = re.compile(r"均价\s*(?:为)?\s*([\d,]+(?:\.\d+)?)\s*元/(?:公斤|千克)")
MONTH = re.compile(r"(20\d{2})年(?:1[-—－至])?(\d{1,2})月(?:份)?")
# Companies that only print a rolling monthly table: heads, cumulative, x, cumulative, price (2 decimals each).
TABLE = {"603477": {"heads_wan": 0, "revenue_yi": 2, "price_kg": 4},
         "600975": {"heads_wan": 0, "revenue_yi": None, "price_kg": 4}}


def _num(x: str) -> float:
    return float(x.replace(",", ""))


def parse(text: str, code: str, month: str) -> dict[str, float | None]:
    s = re.sub(r"\s+", "", text).replace("（", "(").replace("）", ")").replace("，", ",").replace("：", ":")
    if code in TABLE:
        m = int(month[5:])
        # Rows are glued together ("...10.359月49.71..."); scan left to right so each row
        # consumes exactly five 2-decimal values before the next month label starts.
        rows = [x.group(2) for x in re.finditer(r"(\d{1,2})月((?:\d+\.\d{2}){5})", s) if int(x.group(1)) == m]
        if not rows:
            return {"heads_wan": None, "revenue_yi": None, "price_kg": None}
        vals = [float(x) for x in re.findall(r"\d+\.\d{2}", rows[-1])]
        return {k: (vals[i] if i is not None else None) for k, i in TABLE[code].items()}
    h = HEADS.search(s)
    if not h:
        return {"heads_wan": None, "revenue_yi": None, "price_kg": None}
    tail = s[h.end():h.end() + 400]
    r, p = REVENUE.search(tail), PRICE.search(tail)
    return {
        "heads_wan": _num(h.group(1)) / (1e4 if h.group(2) == "头" else 1),
        "revenue_yi": (_num(r.group(1)) / (1e4 if r.group(2) == "万元" else 1)) if r else None,
        "price_kg": _num(p.group(1)) if p else None,
    }


def load_seed(codes: dict[str, str]) -> dict[str, list[dict]]:
    out: dict[str, list[dict]] = {}
    with SEED.open(encoding="utf-8") as fh:
        for row in csv.DictReader(fh):
            ent = codes.get(row["code"])
            if not ent or row["month_key"] < START or row["months_covered"] != "1":
                continue
            heads = row["commodity_heads"] if ent == "002714.SZ" and row["commodity_heads"] else row["total_heads"]
            out.setdefault(ent, []).append({
                "month": row["month_key"],
                "heads_wan": round(float(heads), 4) if heads else None,
                "revenue_yi": round(float(row["revenue_yi"]), 4) if row["revenue_yi"] else None,
                "price_kg": float(row["price"]) if row["price"] else None,
                "scope": "商品猪" if ent == "002714.SZ" and row["commodity_heads"] else "生猪合计",
                "notice_date": row["ann_date"],
                "source": row["url"],
            })
    return out


def extend(series: dict[str, list[dict]], codes: dict[str, str]) -> dict[str, str]:
    sys.path.insert(0, str(CYCLE / "scripts"))
    from common import cninfo_query, fetch_pdf_text  # free cninfo full-text search

    status = {}
    for code, ent in codes.items():
        rows = series.get(ent, [])
        if not rows:
            continue
        anns = [a for a in cninfo_query(code, se_date=f"{rows[-1]['notice_date']}~2026-12-31", max_pages=3)
                if re.search(r"(销售|经营)(情况|数据|简报)|经营数据", a["title"]) and "月" in a["title"]
                and not re.search(r"更正|英文|摘要|年度报告", a["title"])]
        by_month = {}
        for a in anns:
            m = MONTH.search(a["title"])
            if m:
                by_month.setdefault(f"{m.group(1)}-{int(m.group(2)):02d}", a)
        last = rows[-1]
        probe = by_month.get(last["month"])
        if probe is None:
            status[ent] = f"seed only: {last['month']} announcement not found for parser check"
            continue
        got = parse(fetch_pdf_text(probe["url"], max_pages=3), code, last["month"])
        if got["heads_wan"] is None or abs(got["heads_wan"] - last["heads_wan"]) > 0.02 * last["heads_wan"]:
            status[ent] = f"seed only: parser gave {got['heads_wan']} for {last['month']} vs {last['heads_wan']}"
            continue
        added = []
        for month in sorted(k for k in by_month if k > last["month"]):
            a = by_month[month]
            got = parse(fetch_pdf_text(a["url"], max_pages=3), code, month)
            implied = (got["revenue_yi"] * 1e8 / got["price_kg"] / (got["heads_wan"] * 1e4)
                       if got["heads_wan"] and got["revenue_yi"] and got["price_kg"] else None)
            if got["heads_wan"] is None or (implied is not None and not 80 <= implied <= 180):
                break  # never skip a month: later months would silently misalign
            rows.append({"month": month, **{k: (round(v, 4) if v is not None else None) for k, v in got.items()},
                         "scope": last["scope"], "notice_date": a["date"], "source": a["url"]})
            added.append(month)
        status[ent] = f"parser check {last['month']} ok; added {added or 'none'}"
    return status


def main() -> int:
    cfg = json.loads((OUT.parent / "entities_v2.json").read_bytes())
    codes = {e["entity_id"][:6]: e["entity_id"] for e in cfg["entities"]
             if e.get("pool", "core") == "core" and e["entity_type"] == "stock" and e["currency"] == "CNY"}
    series = load_seed(codes)
    status = extend(series, codes) if "--offline" not in sys.argv else {}
    payload = {
        "description": "上市公司月度生猪销售简报（巨潮资讯公告原文）。头数万头，收入亿元，均价元/公斤；牧原为商品猪口径。",
        "companies": series,
        "status": status,
        "missing": {e["entity_id"]: "港股无逐月销售公告，按缺失处理" for e in cfg["entities"]
                    if e.get("pool", "core") == "core" and e["currency"] == "HKD"},
    }
    OUT.write_text(json.dumps(payload, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    print(json.dumps(status, ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
