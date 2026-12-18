"""Interactive administrator attestation. The installation token cannot merge."""

import argparse
import getpass
import os
import re
import sys

import requests

from github_refresh import API, REPO, App, issue_check, require_approved
from verify_refresh import FILES, check, git


def admin_login():
    # No actor from the PR, environment, git author or command line is trusted.
    # This separate metadata-only identity is never used to publish anything.
    with requests.Session() as session:
        session.trust_env = False
        token = getpass.getpass("GitHub user token (metadata read only, not stored): ")
        check(token, "authentication required")
        session.headers["Authorization"] = f"Bearer {token}"

        def read(path):
            response = session.get(API + path, allow_redirects=False, timeout=15)
            check(response.status_code == 200, "cannot verify GitHub administrator")
            return response.json()

        actor = read("/user")
        check(actor["type"] == "User", "human identity required")
        role = read(f"/repos/{REPO}/collaborators/{actor['login']}/permission")
        check(
            role["permission"] == "admin" and role["user"]["id"] == actor["id"],
            "repository administrator required",
        )
        return actor["login"]


def check_manual_target(api, number, base, head):
    pr = api("GET", f"/pulls/{number}")
    check(
        pr["state"] == "open"
        and not pr["draft"]
        and not pr["merged"]
        and pr["auto_merge"] is None
        and pr["base"]["ref"] == "main"
        and pr["base"]["repo"]["full_name"] == pr["head"]["repo"]["full_name"] == REPO
        and pr["base"]["sha"] == base
        and pr["head"]["sha"] == head
        and pr["user"]["login"] != api.bot
        and not pr["head"]["ref"].startswith("hog-heat/"),
        "not an eligible manual PR or SHA changed",
    )
    check(api("GET", "/git/ref/heads/main")["object"]["sha"] == base, "main moved")
    check(
        not any(r["type"] == "merge_queue" for r in api("GET", "/rules/branches/main")),
        "disable queued merging before manual confirmation",
    )
    diff = api("GET", f"/compare/{base}...{head}")
    check(diff["merge_base_commit"]["sha"] == base, "bring the PR up to date first")
    check(any(f["filename"] not in FILES for f in diff["files"]), "data-only PR must pass the data gate")


def confirm(number, head):
    check(
        os.getuid() == os.geteuid() == 0 and sys.stdin.isatty() and sys.stderr.isatty(),
        "interactive host administrator required",
    )
    check(number > 0 and re.fullmatch("[0-9a-f]{40}", head), "full reviewed SHA required")
    check(
        git("branch", "--show-current").strip() == b"main" and not git("status", "--porcelain"),
        "use a clean, reviewed main checkout",
    )
    base = git("rev-parse", "HEAD").decode().strip()
    require_approved(base)
    admin = admin_login()
    api = App(manual=True)
    check_manual_target(api, number, base, head)
    prompt = f"confirm {REPO} {number} {head}"
    check(input(f"Reviewed base {base}. Type '{prompt}' to attest only: ") == prompt, "cancelled")
    check_manual_target(api, number, base, head)
    check_id = issue_check(
        api,
        head,
        f"manual:{number}:{base}:{admin}",
        f"Manual confirmation by @{admin} for PR #{number}, base `{base}`, head `{head}`. "
        "Not a data refresh. Separate human merge required.",
    )
    print(f"Check {check_id} issued. Review and merge manually: https://github.com/{REPO}/pull/{number}")


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("number", type=int)
    p.add_argument("reviewed_sha")
    args = p.parse_args()
    confirm(args.number, args.reviewed_sha)
