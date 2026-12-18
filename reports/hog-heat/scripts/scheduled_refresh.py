"""Collect once, retain a private outbox, then open a tightly scoped data PR."""

import argparse
import datetime as dt
import hashlib
import json
import os
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

from github_refresh import App, TRUSTED, publish, require_approved
from pig_heat_v2 import DEFAULT_CONFIG_PATH, atomic_write_bytes, now_cst
from verify_refresh import CST, FILES, blobs, check, git, verify, verify_archive

PIPELINE = Path(__file__).with_name("pig_heat_v2.py")


def collect(mode, date, folder):
    def run(command, *args):
        subprocess.run(
            [sys.executable, "-B", str(PIPELINE), command, "--export-dir", str(folder), *args], check=True
        )

    if mode == "heat":
        check(dt.time(9, 15) <= now_cst().time() < dt.time(9, 30), "outside morning window")
        try:
            run("sync-heat")
        finally:
            run("backup")
        return

    check(mode == "eod" and now_cst().time() >= dt.time(15, 10), "outside closing window")
    if now_cst().time() < dt.time(15, 20):
        run("sync-intraday", "--force")

    # Never retry the paid collector or retimestamp 15:10 ticks at 16:30.
    # Sleep outside the SQLite lock. A late invocation skips elapsed retries.
    for target in (dt.time(16, 30), dt.time(16, 50), dt.time(17, 30)):
        remaining = (dt.datetime.combine(date, target, CST) - now_cst()).total_seconds()
        if remaining < 0 and target != dt.time(17, 30):
            continue
        if remaining > 0:
            print(f"Waiting for settled quotes: {date} {target} Asia/Shanghai", flush=True)
            time.sleep(remaining)
        check(now_cst().date() == date, "crossed publication date")
        try:
            run("rebuild-market", "--require-close")
            return
        except subprocess.CalledProcessError:
            if target == dt.time(17, 30):
                raise
            print("Free close check failed, retaining previous publication", file=sys.stderr)


def align_main(installed):
    check(
        git("branch", "--show-current").strip() == b"main"
        and git("rev-parse", "HEAD").decode().strip() == installed
        and not git("status", "--porcelain"),
        "checkout changed",
    )
    git("fetch", "--no-tags", "origin", "main")
    base = git("rev-parse", "origin/main").decode().strip()
    check(
        not git("diff", "--name-only", installed, base, "--", *TRUSTED),
        "new publisher, config or workflow must be reviewed and installed manually",
    )
    git("merge", "--ff-only", base)
    check(git("rev-parse", "HEAD").decode().strip() == base, "local main ahead of origin")
    return base


def evidence(root, date):
    conn = sqlite3.connect((root / "db/pig_heat.sqlite3").as_uri() + "?mode=ro", uri=True)
    try:

        def latest(job):
            row = conn.execute(
                "SELECT run_id, status FROM meta_sync_log WHERE job_type=? AND started_at LIKE ? "
                "ORDER BY rowid DESC LIMIT 1",
                (job, f"{date}%"),
            ).fetchone()
            check(row and row[1] in ("success", "quarantined"), f"missing/failed {job}")
            return row[0]

        latest("heat_daily")
        latest("backup")
        return latest("market_daily")
    finally:
        conn.close()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("installed")
    parser.add_argument("mode", choices=["heat", "eod"])
    parser.add_argument("--resume", action="store_true", help="outbox only; never run the collectors")
    args = parser.parse_args()
    date = now_cst().date()
    check(date.weekday() < 5, "weekend")
    root = Path(os.environ["PIG_HEAT_DATA_DIR"]).resolve()
    check(not root.is_relative_to(Path.cwd()), "private data must be outside git")
    folder = root / "outbox" / str(date) / args.mode
    ticket = folder / "ready.json"

    def save(obj):
        atomic_write_bytes(ticket, json.dumps(obj).encode())

    def contents():
        return {k: (folder / Path(k).name).read_bytes() for k in FILES}

    def digests():
        return {k: hashlib.sha256(v).hexdigest() for k, v in files.items()}

    if not args.resume:
        # An existing (even unfinished) attempt requires inspection, not a
        # second paid request. API/CI retries use --resume exclusively.
        folder.mkdir(mode=0o700, parents=True, exist_ok=False)
        collect(args.mode, date, folder)
        files = contents()
        save({"installed": args.installed, "run": evidence(root, date), "digests": digests()})
    state = json.loads(ticket.read_bytes())
    files = contents()
    check(state["digests"] == digests(), "outbox was modified")
    check(
        not git("diff", "--name-only", state["installed"], args.installed, "--", *TRUSTED),
        "outbox produced with different code",
    )
    base = align_main(args.installed)
    check(state.setdefault("base", base) == base, "outbox base changed; manual review")
    save(state)
    previous = blobs(base)
    cfg = json.loads(DEFAULT_CONFIG_PATH.read_bytes())

    def revalidate():
        check(evidence(root, date) == state["run"], "market run changed")
        data = verify(previous, files, cfg, args.mode, now_cst())
        verify_archive(data, root / "raw/market_daily" / f"dt={date}", state["run"])

    revalidate()
    print(f"Verified private outbox: {date}/{args.mode}, base {base}", flush=True)
    policy = os.environ.get("PIG_PR_MODE", "local")
    check(policy in ("pr", "auto"), "publication disabled; verified local data retained")
    require_approved(base)
    publish(App(), base, files, date, args.mode, state, save, revalidate, auto=policy == "auto")


if __name__ == "__main__":
    main()
