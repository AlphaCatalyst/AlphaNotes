#!/usr/bin/env python3
"""A-share (SSE/SZSE/BSE) and HKEX trading calendar with HK half-day support.

Data lives in ``config/trading_calendar.json``. Only weekday closures are listed;
weekends are always closed (including mainland make-up working weekends).
Dates outside the configured coverage emit a ``CalendarCoverageWarning`` and fall
back to plain Monday-Friday logic (HK: full day), so an expired calendar degrades
loudly instead of silently mis-gating.

CLI (used by ``publish_pig_heat_v2.sh``)::

    trading_calendar.py gate [--date YYYY-MM-DD]   # exit 0 open, 20 A-share closed
    trading_calendar.py show [--date YYYY-MM-DD]
"""

from __future__ import annotations

import argparse
import dataclasses
import datetime as dt
import functools
import json
import sys
import warnings
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
DEFAULT_CALENDAR_PATH = SCRIPT_DIR.parent / "config" / "trading_calendar.json"
CN_CLOSED_EXIT = 20
DEFAULT_FULL_DAY_QUOTE_MIN = dt.time(16, 8)
DEFAULT_HALF_DAY_QUOTE_MIN = dt.time(11, 58)


class CalendarCoverageWarning(UserWarning):
    """The requested date is outside the configured calendar coverage."""


@dataclasses.dataclass(frozen=True)
class HkSession:
    kind: str  # "full" | "half" | "closed"
    name: str = ""
    close_quote_min: dt.time | None = None

    @property
    def is_open(self) -> bool:
        return self.kind != "closed"


def _d(value: str) -> dt.date:
    return dt.date.fromisoformat(value)


def _t(value: str) -> dt.time:
    return dt.time.fromisoformat(value)


def _as_date(value: dt.date | dt.datetime | str) -> dt.date:
    if isinstance(value, dt.datetime):
        return value.date()
    if isinstance(value, dt.date):
        return value
    return _d(value)


class TradingCalendar:
    def __init__(self, doc: dict, source: str = "<memory>") -> None:
        self.source = source
        self.doc = doc
        try:
            self.coverage = (_d(doc["coverage"]["start"]), _d(doc["coverage"]["end"]))
            cn, hk = doc["cn"], doc["hk"]
            self.cn_closures = {_d(c["date"]): c.get("name", "") for c in cn["closures"]}
            self.hk_closures = {_d(c["date"]): c.get("name", "") for c in hk["closures"]}
            self.hk_half_days = {_d(c["date"]): c.get("name", "") for c in hk["half_days"]}
            quote_min = hk.get("close_quote_min", {})
            self.hk_full_quote_min = _t(quote_min["full_day"]) if "full_day" in quote_min else DEFAULT_FULL_DAY_QUOTE_MIN
            self.hk_half_quote_min = _t(quote_min["half_day"]) if "half_day" in quote_min else DEFAULT_HALF_DAY_QUOTE_MIN
        except (KeyError, TypeError, ValueError) as exc:
            raise ValueError(f"invalid trading calendar {source}: {exc!r}") from exc
        if self.coverage[0] > self.coverage[1]:
            raise ValueError(f"invalid trading calendar {source}: empty coverage")
        for label, days in (("cn closure", self.cn_closures), ("hk closure", self.hk_closures),
                            ("hk half day", self.hk_half_days)):
            for day in days:
                if not self.coverage[0] <= day <= self.coverage[1] or day.weekday() >= 5:
                    raise ValueError(f"invalid trading calendar {source}: {label} {day} outside coverage or weekend")
        overlap = set(self.hk_closures) & set(self.hk_half_days)
        if overlap:
            raise ValueError(f"invalid trading calendar {source}: hk half day is also closed: {sorted(overlap)}")

    def covers(self, day: dt.date | dt.datetime | str) -> bool:
        return self.coverage[0] <= _as_date(day) <= self.coverage[1]

    def _check_coverage(self, day: dt.date, market: str) -> bool:
        if self.covers(day):
            return True
        warnings.warn(
            f"{market} trading calendar {self.source} covers {self.coverage[0]}..{self.coverage[1]} only; "
            f"{day} is outside it, falling back to Mon-Fri defaults (holidays/half-days unknown). "
            "Extend config/trading_calendar.json.",
            CalendarCoverageWarning,
            stacklevel=3,
        )
        return False

    def cn_closure_reason(self, day: dt.date | dt.datetime | str) -> str | None:
        """Why the A-share market is closed on ``day`` (None when it is open)."""
        day = _as_date(day)
        if day.weekday() >= 5:
            return "周末"
        if self._check_coverage(day, "A-share") and day in self.cn_closures:
            return self.cn_closures[day] or "法定节假日"
        return None

    def cn_is_open(self, day: dt.date | dt.datetime | str) -> bool:
        return self.cn_closure_reason(day) is None

    def hk_session(self, day: dt.date | dt.datetime | str) -> HkSession:
        day = _as_date(day)
        if day.weekday() >= 5:
            return HkSession("closed", "周末")
        if not self._check_coverage(day, "HKEX"):
            return HkSession("full", close_quote_min=self.hk_full_quote_min)
        if day in self.hk_closures:
            return HkSession("closed", self.hk_closures[day] or "港股公众假期")
        if day in self.hk_half_days:
            return HkSession("half", self.hk_half_days[day], self.hk_half_quote_min)
        return HkSession("full", close_quote_min=self.hk_full_quote_min)

    def hk_previous_trading_day(self, day: dt.date | dt.datetime | str) -> dt.date:
        day = _as_date(day) - dt.timedelta(days=1)
        for _ in range(30):
            if self.hk_session(day).is_open:
                return day
            day -= dt.timedelta(days=1)
        raise ValueError(f"no HKEX trading day found within 30 days before {day}")


@functools.lru_cache(maxsize=4)
def _load(path: str) -> TradingCalendar:
    try:
        doc = json.loads(Path(path).read_text(encoding="utf-8"))
    except FileNotFoundError:
        warnings.warn(
            f"trading calendar {path} is missing; falling back to Mon-Fri defaults for every date",
            CalendarCoverageWarning,
            stacklevel=3,
        )
        return TradingCalendar(
            {"coverage": {"start": "9999-01-01", "end": "9999-01-01"},
             "cn": {"closures": []}, "hk": {"closures": [], "half_days": []}},
            source=f"{path} (missing)",
        )
    return TradingCalendar(doc, source=str(path))


def load_calendar(path: str | Path | None = None) -> TradingCalendar:
    return _load(str(path or DEFAULT_CALENDAR_PATH))


def describe(day: dt.date, cal: TradingCalendar | None = None) -> dict:
    cal = cal or load_calendar()
    hk = cal.hk_session(day)
    return {
        "date": day.isoformat(),
        "cn_open": cal.cn_is_open(day),
        "cn_closure": cal.cn_closure_reason(day),
        "hk_session": hk.kind,
        "hk_name": hk.name,
        "hk_close_quote_min": hk.close_quote_min.isoformat() if hk.close_quote_min else None,
        "calendar": cal.source,
        "covered": cal.covers(day),
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("cmd", choices=["gate", "show"])
    ap.add_argument("--date", default=None, help="YYYY-MM-DD in Asia/Shanghai (default: today)")
    ap.add_argument("--calendar", default=None)
    args = ap.parse_args(argv)
    day = _d(args.date) if args.date else dt.datetime.now(dt.timezone(dt.timedelta(hours=8))).date()
    cal = load_calendar(args.calendar)
    info = describe(day, cal)
    print(json.dumps(info, ensure_ascii=False))
    if args.cmd == "gate" and not info["cn_open"]:
        print(f"[calendar] A股休市（{day}：{info['cn_closure']}），跳过付费采集", file=sys.stderr)
        return CN_CLOSED_EXIT
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
