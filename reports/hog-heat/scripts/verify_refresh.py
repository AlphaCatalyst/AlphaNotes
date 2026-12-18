"""Read only JSON from the candidate. Run this code and config from the trusted base."""

import datetime as dt
import gzip
import hashlib
import json
import math
import re
import subprocess

from market_quality import BENCHMARKS, check, quote_time, validate_payload

CST = dt.timezone(dt.timedelta(hours=8))
ROOT = "reports/hog-heat"
DATA = f"{ROOT}/data/heat-v2.json"
MANIFEST = f"{ROOT}/data/manifest.json"
FILES = (DATA, MANIFEST)
LIMIT = 2_000_000
PRIVATE = re.compile(
    r"TIKHUB_API_KEY|Bearer\s+|gh[pousr]_|github_pat_|sk-[\w-]{20,}|PRIVATE KEY|"
    r"/(?:root|data|home|etc)/|\b(?:10|192\.168)\.\d+\.\d+\.\d+\b|<\s*[/!a-z]",
    re.I,
)


def strict_json(raw):
    def unique(pairs):
        value = dict(pairs)
        check(len(pairs) == len(value), "duplicate JSON key")
        return value

    check(len(raw) <= LIMIT, "oversize snapshot")
    value = json.loads(raw.decode("utf8"), object_pairs_hook=unique)
    # Also rejects overflow to infinity, NaN and escaped sensitive strings.
    text = json.dumps(value, ensure_ascii=False, allow_nan=False)
    check(not PRIVATE.search(text), "sensitive or unsafe content")
    return value


def fixed(old, new, mutable):
    check(old.keys() == new.keys(), "schema change requires human review")
    for k in old.keys() - set(mutable.split()):
        check(
            json.dumps(old[k], sort_keys=True) == json.dumps(new[k], sort_keys=True),
            f"static field changed: {k}",
        )


def check_entity(old, e, cfg, meta):
    fixed(old, e, "coverage coverage_badge latest series valuation peaks intraday_last")
    s, latest = e["series"], e["latest"]
    fixed(old["latest"], latest, " ".join(old["latest"].keys() - {"price_source"}))
    labels = {"heat_date", "price_date", "price_source", "rs_start", "rs_end", "xhs_mode", "divergence_tag"}
    check(
        all(v is None or type(v) in (int, float) for k, v in latest.items() if k not in labels),
        "non-numeric daily value",
    )
    heat_index = s["dates"].index(latest["heat_date"])
    for field, series in (
        ("xhs_raw_score", "xhs_search"),
        ("h_sigma", "h"),
        ("xhs_idx", "xhs_idx"),
        ("dy_z", "dy_z"),
        ("em_z", "em_z"),
        ("xhs_z", "xhs_z"),
        ("em_pct_rank", "em_pct"),
    ):
        check(latest[field] == s[series][heat_index], f"misaligned heat metric: {field}")
    check(s.keys() == old["series"].keys(), "series schema")
    for k, values in s.items():
        if k == "peak_note":
            check(all(v is None or (isinstance(v, str) and len(v) <= 2048) for v in values), "note")
        elif k != "dates":
            check(all(v is None or type(v) in (int, float) for v in values), f"numeric {k}")
    check(
        latest["xhs_mode"] in (None, "normal", "sparse")
        and latest["divergence_tag"] in (None, "无热有价", "有热无价"),
        "unexpected tag",
    )
    check(
        re.fullmatch(r"[0-3]/[23] (?:社媒)?源(?: · 缺[小红书抖音东财、]+)?", e["coverage_badge"]),
        "coverage badge",
    )
    for peak in e["peaks"]:
        i = s["dates"].index(peak["date"])
        check(
            set(peak) == {"date", "h_sigma", "score", "note", "rs_same_sector", "rs_post5d_sector"}
            and peak["note"] == s["peak_note"][i]
            and peak["score"] == s["score"][i]
            and peak["h_sigma"] == s["h"][i],
            "peak",
        )
    intra = e["intraday_last"]
    day = meta["market_date"]
    check(
        latest["price_date"] == day
        and intra["trade_date"] == day
        and intra["slots"][-1] == "15:10"
        and set(intra) == {"trade_date", "slots", "prices", "pct_chg"},
        "missing closing slot or misaligned date",
    )
    check(
        all(
            re.fullmatch(r"(?:09:[345]0|10:[0-5]0|11:[0-3]0|1[34]:[0-5]0|15:[01]0)", t)
            for t in intra["slots"]
        ),
        "intraday slot",
    )
    check(
        latest["heat_date"]
        and latest["heat_date"] >= old["latest"]["heat_date"]
        and (dt.date.fromisoformat(meta["updated_at"][:10]) - dt.date.fromisoformat(latest["heat_date"])).days
        <= 2,
        "stale or regressing heat",
    )
    if e["entity_type"] != "stock":
        return
    f, v = cfg["fundamentals"], e["valuation"]
    fixed(
        old["valuation"], v, "bvps_local pb_latest mcap_yi_cny ev_yi_cny mcap_per_head_yuan ev_per_head_yuan"
    )
    check(all(v[k] == value for k, value in f.items()), "fundamentals")
    bvps = f.get("bvps_local") or f["bvps_cny"] / meta["hkd_cny_rate"]
    check(
        abs(v["bvps_local"] - bvps) < 0.006
        and abs(v["mcap_per_head_yuan"] - v["mcap_yi_cny"] * 1e4 / f["run_rate_heads_wan"]) < 1,
        "valuation units",
    )
    previous = dict(zip(old["series"]["dates"], old["series"]["volume_shares"]))
    for i, date in enumerate(s["dates"]):
        vol = s["volume_shares"][i]
        if date in previous:
            check(vol == previous[date], f"historical volume changed: {date}")
        if s["adj_close"][i] is None:
            check(vol is None, "non-session volume")
        else:
            check(type(vol) is int and vol > 0, "missing share volume")


def verify(base, candidate, cfg, mode, now):
    old, old_m = (strict_json(base[k]) for k in FILES)
    data, m = (strict_json(candidate[k]) for k in FILES)
    digest = hashlib.sha256(candidate[DATA]).hexdigest()
    check(
        m["sha256"] == digest and m["short_hash"] == digest[:12] and m["bytes"] == len(candidate[DATA]),
        "digest/length",
    )
    fixed(old_m, m, "published_at published_display sha256 short_hash bytes watermarks")
    fixed(old, data, "meta benchmarks entities")
    meta, before = data["meta"], old["meta"]
    fixed(before, meta, "updated_at updated_display hkd_cny_rate hkd_cny_date market_date sources_status")
    stamp = dt.datetime.fromisoformat(meta["updated_at"])
    day = meta["market_date"]
    check(
        stamp.utcoffset() == dt.timedelta(hours=8)
        and stamp.date() == now.date()
        and dt.timedelta(0) <= now - stamp <= dt.timedelta(hours=3)
        and stamp > dt.datetime.fromisoformat(before["updated_at"])
        and m["published_at"] == meta["updated_at"]
        and m["published_display"] == meta["updated_display"] == stamp.strftime("%Y-%m-%d %H:%M CST"),
        "stale/future or inconsistent timestamp",
    )
    check(
        day >= before["market_date"]
        and day == meta["hkd_cny_date"]
        and (
            (mode == "heat" and stamp.time() < dt.time(12) and day < stamp.date().isoformat())
            or (mode == "eod" and stamp.time() >= dt.time(16, 30) and day == stamp.date().isoformat())
        ),
        "wrong market date/window",
    )
    watermarks = {"market_daily": day, "market_intraday": day + " 15:10 CST"}
    validate_payload(data, cfg, now)
    check(meta["sources_status"].keys() == before["sources_status"].keys(), "source set")
    for src, field in (("douyin_idx", "dy_idx"), ("xhs_pgy", "xhs_search"), ("em_rank", "em_rank")):
        info = meta["sources_status"][src]
        fixed(before["sources_status"][src], info, "latest_date status")
        latest = max(
            d
            for e in data["entities"]
            for d, v in zip(e["series"]["dates"], e["series"][field])
            if v is not None
        )
        check(
            info["latest_date"] == latest >= old_m["watermarks"][src]
            and info["status"] == "ok"
            and (stamp.date() - dt.date.fromisoformat(latest)).days <= 2,
            f"{src}: stale or inconsistent source",
        )
        watermarks[src] = latest
    check(m["watermarks"] == watermarks, "watermarks")
    b, previous = data["benchmarks"], old["benchmarks"]
    check(
        b.keys() == previous.keys()
        and b["dates"]
        == [
            (dt.date.fromisoformat(b["dates"][-1]) - dt.timedelta(days=i)).isoformat()
            for i in reversed(range(366))
        ],
        "calendar gaps",
    )
    for key in BENCHMARKS:
        fixed(previous[key], b[key], "latest_date latest_close pct_1d pct_5d pct_20d close adj_close")
    configs = {e["entity_id"]: e for e in cfg["entities"]}
    for prev, e in zip(old["entities"], data["entities"], strict=True):
        check_entity(prev, e, configs[e["entity_id"]], meta)
    return data


def verify_archive(data, directory, run_id):
    """Reconstruct every published bar independently from the private raw archive."""

    def read(key):
        return json.loads(gzip.decompress((directory / f"{key}__{run_id}.json.gz").read_bytes()))

    quotes = read("quotes")
    b = data["benchmarks"]
    targets = [(b[k]["tx_code"], b[k]) for k in BENCHMARKS]
    targets.extend((e["tx_quote_code"], e["series"]) for e in data["entities"])
    for code, s in targets:
        hk = code.startswith("hk")
        raw = read(code)
        bars = {r["day"]: r for r in raw}
        check(len(bars) == len(raw), f"{code}: duplicate bar")
        factors = (
            [("", 1.0)]
            if code.startswith("sh000")
            else sorted((r["d"], float(r["f"])) for r in read(code + "_factors")["data"])
        )
        last = data["meta"]["market_date"]
        q = quotes[code]
        stamp = quote_time(q["time_str"])
        # During the opening auction only the previous close is comparable.
        auction = stamp.date().isoformat() > last and stamp.time() < dt.time(12)
        check(
            (auction and stamp.date() == dt.datetime.fromisoformat(data["meta"]["updated_at"]).date())
            or (stamp.date().isoformat() == last and stamp.time() >= (dt.time(16, 8) if hk else dt.time(15))),
            f"{code}: quote time",
        )
        check(
            abs(float(bars[last]["close"]) - q["prev_close" if auction else "price"]) <= 0.006,
            f"{code}: closing quote",
        )
        if "volume_shares" in s and not auction:
            check(
                q["volume_shares"]
                and math.isclose(float(bars[last]["volume"]), q["volume_shares"], rel_tol=0.03, abs_tol=100),
                f"{code}: quote volume unit",
            )
        for i, day in enumerate(b["dates"]):
            bar = bars.get(day)
            if bar is None:
                check(s["close"][i] is None and s["adj_close"][i] is None, f"{code}: no bar {day}")
                continue
            factor = next(f for d, f in reversed(factors) if d <= day)

            def adj(field):
                price = float(bar[field])
                return price * factor if hk else price / factor

            check(
                s["close"][i] == round(float(bar["close"]), 3)
                and s["adj_close"][i] == round(adj("close"), 4 if "open" in s else 3),
                f"{code}: price/factor mismatch {day}",
            )
            if "open" in s:
                check(
                    all(abs(s[k][i] - adj(k)) <= 0.000051 for k in ("open", "low", "high")),
                    f"{code}: adjusted OHLC {day}",
                )
            if "volume_shares" in s:
                check(s["volume_shares"][i] == float(bar["volume"]), f"{code}: shares mismatch {day}")


def git(*args):
    return subprocess.check_output(["git", *args])


def blobs(rev):
    files = {}
    for path in FILES:
        check(git("ls-tree", rev, "--", path).startswith(b"100644 blob "), "not regular data")
        check(int(git("cat-file", "-s", f"{rev}:{path}")) <= LIMIT, "oversize blob")
        files[path] = git("cat-file", "blob", f"{rev}:{path}")
    return files


def verify_pr(base, head, mode, expected):
    check(git("show", "-s", "--format=%P", head).decode().strip() == base, "expected one direct child")
    changes = git("diff", "--no-renames", "--name-status", "-z", base, head).split(b"\0")
    check(changes == [b"M", DATA.encode(), b"M", MANIFEST.encode(), b""], "not exactly two data edits")
    cfg = json.loads(git("show", f"{base}:{ROOT}/config/entities_v2.json"))
    candidate = blobs(head)
    check(candidate == expected, "remote PR bytes differ from verified outbox")
    verify(blobs(base), candidate, cfg, mode, dt.datetime.now(CST))
