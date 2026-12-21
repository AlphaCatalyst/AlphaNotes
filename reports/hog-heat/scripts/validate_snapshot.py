#!/usr/bin/env python3
"""Independent invariant check of a built ``macro`` JSON. Writes a pass/fail report.

    python3 validate_snapshot.py macro-snapshot-20261221.json validation-20261221.json
"""

from __future__ import annotations

import datetime as dt
import json
import sys
from pathlib import Path


def run(macro: dict) -> dict:
    checks = []

    def chk(name: str, ok: bool, detail: str = "") -> None:
        checks.append({"name": name, "ok": bool(ok), "detail": detail})

    asof = dt.date.fromisoformat(macro["as_of"])
    sow, spot, fut = macro["sow"], macro["spot"], macro["futures"]

    chk("sow: 每点含 schema 字段", all({"month", "value_wan", "kind", "source", "published_at", "anchor_month"} <= set(p) for p in sow))
    chk("sow: 月份严格递增", [p["month"] for p in sow] == sorted({p["month"] for p in sow}))
    chk("sow: 绝对头数在 3000-4500 万头（不是样本头数）", all(3000 <= p["value_wan"] <= 4500 for p in sow))
    off = {p["month"]: p for p in sow if p["kind"] == "official"}
    chk("sow: 官方点=季末月且与基准表一致", all(m[5:7] in ("03", "06", "09", "12") for m in off) and off.get("2026-09", {}).get("value_wan") == 3602,
        f"official months={sorted(off)}")
    chk("sow: 估算点 anchor_month 为其之前最近的官方月", all(
        p["anchor_month"] == max(m for m in off if m < p["month"]) for p in sow if p["kind"] == "estimate"))
    chk("sow: 无任何估算点早于其数据公开日(published_at<=as_of)", all(p["published_at"] is None or dt.date.fromisoformat(p["published_at"]) <= asof for p in sow))
    dts = [v["as_of"] for v in macro["sow_vintages"]]
    chk("sow_vintages: 时间升序且不晚于 as_of", dts == sorted(dts) and all(d <= macro["as_of"] for d in dts), f"{len(dts)} vintages")

    chk("spot: 每点含 date/price/source/fetched_at", all(set(p) == {"date", "price", "source", "fetched_at"} for p in spot))
    chk("spot: 日期严格递增且不晚于 as_of", all(a["date"] < b["date"] for a, b in zip(spot, spot[1:])) and spot[-1]["date"] <= macro["as_of"])
    chk("spot: 价格 4-40 元/公斤", all(4 <= p["price"] <= 40 for p in spot))
    wk = [p for p in spot if dt.date.fromisoformat(p["date"]).weekday() >= 5]
    chk("spot: 含周末点（不丢周末现货）", len(wk) > 50, f"{len(wk)} weekend points")
    sm = macro["meta"]["spot"]
    chk("spot: 口径字段齐全（全国/外三元/元/公斤）", sm["region"] == "全国" and "外三元" in sm["breed"] and sm["unit"] == "元/公斤")
    chk("spot: 与第二来源交叉校验通过", sm["crosscheck"].get("ok") is True, json.dumps(sm["crosscheck"], ensure_ascii=False))

    chk("futures: curve 含 contract/close/date，close 为元/吨量级", all(
        {"contract", "close", "date"} <= set(c) and 4000 <= c["close"] <= 40000 for c in fut["curve"]))
    chk("futures: close_kg = close/1000", all(abs(c["close_kg"] - c["close"] / 1000) < 1e-9 for c in fut["curve"]))
    chk("futures: 合约代码 LHYYMM 且按交割月升序", [c["contract"] for c in fut["curve"]] == sorted(c["contract"] for c in fut["curve"]))
    chk("futures: main 为 {date,close}，日期升序", all(set(m) == {"date", "close"} for m in fut["main"]) and all(a["date"] < b["date"] for a, b in zip(fut["main"], fut["main"][1:])))
    chk("futures: LH0 末日收盘等于最大持仓合约收盘", macro["meta"]["futures"]["lh0_matches_max_oi_contract"] is True)
    a = fut["anchor_2027"]
    chk("futures: anchor_2027 元/吨与元/公斤换算一致", a is not None and abs(a["price_ton"] / 1000 - a["price_kg"]) < 0.001, json.dumps(a, ensure_ascii=False))
    chk("futures: anchor_2027 只含 LH27xx", a is not None and all(c.startswith("LH27") for c in a["contracts"]))
    return {
        "as_of": macro["as_of"], "generated_at": macro["generated_at"],
        "all_passed": all(c["ok"] for c in checks), "n_checks": len(checks), "checks": checks,
        "headline": {
            "sow_latest_official": {k: macro["meta"]["sow"][k] for k in ("latest_official_month", "latest_official_published_at")},
            "sow_latest_point": sow[-1],
            "spot_latest": spot[-1],
            "futures_main_latest": fut["main"][-1],
            "anchor_2027": a,
            "spot_futures_basis": macro["meta"]["spot_futures_basis"],
            "warnings": macro["meta"]["warnings"],
        },
    }


if __name__ == "__main__":
    src = Path(sys.argv[1])
    rep = run(json.loads(src.read_text(encoding="utf-8")))
    text = json.dumps(rep, ensure_ascii=False, indent=1)
    if len(sys.argv) > 2:
        Path(sys.argv[2]).write_text(text + "\n", encoding="utf-8")
    print(text)
    sys.exit(0 if rep["all_passed"] else 1)
