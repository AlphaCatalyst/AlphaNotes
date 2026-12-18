"""Single-repository, data-only publisher. Never push or update a main ref."""

import base64
import json
import os
import subprocess
import tempfile
import time
from pathlib import Path

import requests

from verify_refresh import FILES, ROOT, check, git, verify_pr

REPO = "AlphaCatalyst/AlphaNotes"
API = "https://api.github.com"
CHECK = "hog-heat-integrity"
TRUSTED = [
    f"{ROOT}/scripts",
    f"{ROOT}/config",
    ".github",
    ".gitattributes",
    "reports/.gitattributes",
    f"{ROOT}/.gitattributes",
]


def require_approved(base):
    approved = os.environ["PIG_APPROVED_COMMIT"]
    check(
        len(approved) == 40
        and all(c in "0123456789abcdef" for c in approved)
        and not git("diff", "--name-only", approved, base, "--", *TRUSTED),
        "unapproved publisher, rules or config",
    )


def jwt(app_id, key):
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import padding

    def encode(data):
        return base64.urlsafe_b64encode(data).rstrip(b"=")

    now = int(time.time())
    claims = {"iat": now - 60, "exp": now + 480, "iss": app_id}
    payload = encode(b'{"alg":"RS256","typ":"JWT"}') + b"." + encode(json.dumps(claims).encode())
    signer = serialization.load_pem_private_key(key, password=None)
    signature = signer.sign(payload, padding.PKCS1v15(), hashes.SHA256())
    return (payload + b"." + encode(signature)).decode("ascii")


class App:
    """Installation tokens only: not GITHUB_TOKEN, a PAT, or a git credential."""

    def __init__(self, *, manual=False):
        self.manual = manual
        self.session = requests.Session()
        self.session.trust_env = False
        key = Path(os.environ["PIG_APP_KEY"])
        check(
            key.is_absolute()
            and key.is_file()
            and not key.is_symlink()
            and key.stat().st_uid == 0
            and not key.stat().st_mode & 0o077
            and not key.resolve().is_relative_to(Path.cwd()),
            "private key must be root-owned, owner-only and outside checkout",
        )
        self.app_id = int(os.environ["PIG_APP_ID"])
        installation = int(os.environ["PIG_INSTALLATION_ID"])
        self.token = jwt(self.app_id, key.read_bytes())
        self.bot = self.request("GET", "/app")["slug"] + "[bot]"
        access = "read" if manual else "write"
        token = self.request(
            "POST",
            f"/app/installations/{installation}/access_tokens",
            repositories=["AlphaNotes"],
            permissions={"contents": access, "pull_requests": access, "checks": "write"},
        )
        self.token = token["token"]

    def request(self, method, path, **params):
        r = self.session.request(
            method,
            API + path,
            json=params or None,
            headers={
                "Authorization": f"Bearer {self.token}",
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
            },
            timeout=20,
            allow_redirects=False,
        )
        if not 200 <= r.status_code < 300:
            raise RuntimeError(f"GitHub {method} {path}: HTTP {r.status_code}")
        return r.json()

    def __call__(self, method, path, **params):
        if self.manual:
            check(
                method == "GET" or (method, path) == ("POST", "/check-runs"),
                "manual credentials can only attest checks",
            )
        return self.request(method, f"/repos/{REPO}{path}", **params)


def expected_tree(base, files):
    """Compute the exact allowed tree using a private index, never the user's index."""
    check(set(files) == set(FILES), "not the two data files")
    with tempfile.TemporaryDirectory() as tmp:
        env = dict(os.environ, GIT_INDEX_FILE=str(Path(tmp) / "index"))
        subprocess.run(["git", "read-tree", base], env=env, check=True)
        for path in FILES:
            blob = (
                subprocess.check_output(["git", "hash-object", "-w", "--stdin"], input=files[path])
                .decode()
                .strip()
            )
            subprocess.run(
                ["git", "update-index", "--cacheinfo", f"100644,{blob},{path}"], env=env, check=True
            )
        return subprocess.check_output(["git", "write-tree"], env=env).decode().strip()


def check_commit(api, sha, base, tree):
    commit = api("GET", f"/git/commits/{sha}")
    check(
        commit["sha"] == sha
        and commit["tree"]["sha"] == tree
        and [p["sha"] for p in commit["parents"]] == [base],
        "unexpected commit tree or parent",
    )


def check_rules(api):
    # PUT /merge accepts an expected head, but not an expected base. The
    # server must reject an outdated PR even if main moves AFTER the last GET.
    rules = api("GET", "/rules/branches/main")
    check(any(r["type"] == "pull_request" for r in rules), "main must require a PR")
    check(
        any(
            r["type"] == "required_status_checks"
            and r["parameters"].get("strict_required_status_checks_policy") is True
            and any(
                c["context"] == CHECK and c.get("integration_id") == api.app_id
                for c in r["parameters"]["required_status_checks"]
            )
            for r in rules
        ),
        "strict up-to-date main rule bound to the dedicated App required",
    )


def check_pr(pr, branch, bot, base, head):
    check(
        pr["state"] == "open"
        and not pr["draft"]
        and not pr["merged"]
        and not pr.get("auto_merge")
        and pr["user"]["login"] == bot
        and pr["user"]["type"] == "Bot"
        and pr["head"]["repo"]["full_name"] == pr["base"]["repo"]["full_name"] == REPO
        and pr["head"]["ref"] == branch
        and pr["head"]["sha"] == head
        and pr["base"]["ref"] == "main"
        and pr["base"]["sha"] == base
        and pr["commits"] == 1
        and pr["changed_files"] == 2
        and not pr["requested_reviewers"]
        and not pr["requested_teams"]
        and not pr["review_comments"]
        and not pr["comments"]
        and not pr["labels"],
        "PR changed or marked for human review",
    )


def issue_check(api, head, external_id, summary):
    result = api(
        "POST",
        "/check-runs",
        name=CHECK,
        head_sha=head,
        external_id=external_id,
        status="completed",
        conclusion="success",
        output={"title": CHECK, "summary": summary},
    )
    check(
        result["app"]["id"] == api.app_id
        and result["head_sha"] == head
        and result["external_id"] == external_id,
        "check receipt mismatch",
    )
    return result["id"]


def checks_passed(api, head, check_id):
    response = api("GET", f"/commits/{head}/check-runs?per_page=100")
    runs = response["check_runs"]
    check(len(runs) == response["total_count"], "incomplete check list")
    gate = [c for c in runs if c["name"] == CHECK]
    if not gate:
        return False
    check(
        len(gate) == 1
        and gate[0]["app"]["id"] == api.app_id
        and gate[0]["head_sha"] == head
        and gate[0]["id"] == check_id,
        "unexpected check identity",
    )
    for run in runs:
        if run["status"] != "completed":
            return False
        check(run["conclusion"] == "success", "failed, skipped or cancelled PR check")
    return True


def merge_checked(api, number, branch, base, head, tree, title, revalidate, check_id):
    path = f"/pulls/{number}"
    check_rules(api)
    for attempt in range(31):
        if attempt:
            time.sleep(10)
        pr = api("GET", path)
        check_pr(pr, branch, api.bot, base, head)
        if checks_passed(api, head, check_id) and pr["mergeable"] and pr["mergeable_state"] == "clean":
            break
    else:
        raise RuntimeError("checks or mergeability pending; leaving PR open")

    # Revalidate the same immutable input, then fail closed on any drift.
    revalidate()
    check_rules(api)
    check_commit(api, head, base, tree)
    check(not api("GET", path + "/reviews"), "review present; manual merge only")
    check(api("GET", "/git/ref/heads/main")["object"]["sha"] == base, "base changed")
    pr = api("GET", path)
    check_pr(pr, branch, api.bot, base, head)
    check(
        pr["mergeable"] and pr["mergeable_state"] == "clean" and checks_passed(api, head, check_id),
        "merge no longer clean",
    )
    result = api(
        "PUT",
        path + "/merge",
        sha=head,
        merge_method="squash",
        commit_title=title,
        commit_message=f"Verified data only: {head}",
    )
    check(result["merged"] is True, "merge not confirmed")
    check_commit(api, result["sha"], base, tree)
    print(f"Verified squash: {result['sha']}, tree: {tree}", flush=True)


def publish(api, base, files, date, mode, state, save, revalidate, auto):
    check(mode in ("heat", "eod"), "not a scheduled mode")
    tree = expected_tree(base, files)
    branch = f"hog-heat/{mode}-{date:%Y%m%d}-{tree[:12]}"
    title = f"chore(hog-heat): {date} {mode} snapshot"
    check(api("GET", "/git/ref/heads/main")["object"]["sha"] == base, "main moved")
    if "head" not in state:
        changes = [
            {"path": k, "mode": "100644", "type": "blob", "content": files[k].decode("utf8")} for k in FILES
        ]
        remote = api(
            "POST", "/git/trees", base_tree=git("rev-parse", base + "^{tree}").decode().strip(), tree=changes
        )
        check(remote["sha"] == tree, "unexpected server tree")
        state["head"] = api("POST", "/git/commits", message=title, tree=tree, parents=[base])["sha"]
        save(state)
    head = state["head"]
    check_commit(api, head, base, tree)
    if not state.get("created_ref"):
        # Never update, force-push, or take ownership of an existing branch.
        api("POST", "/git/refs", ref=f"refs/heads/{branch}", sha=head)
        state["created_ref"] = True
        save(state)
    check(api("GET", "/git/ref/heads/" + branch)["object"]["sha"] == head, "branch changed")
    if "number" not in state:
        pr = api(
            "POST",
            "/pulls",
            head=branch,
            base="main",
            title=title,
            body=f"Daily data only. Verified base `{base}`, head `{head}`, tree `{tree}`.",
        )
        state["number"] = int(pr["number"])
        save(state)
    print(f"https://github.com/{REPO}/pull/{state['number']}", flush=True)
    # Inspect the actual remote commit with the installed verifier, not any
    # file or action supplied by that commit. Never check out the candidate.
    git("fetch", "--no-tags", "--no-write-fetch-head", "origin", head)
    verify_pr(base, head, mode, files)
    revalidate()
    check_pr(api("GET", f"/pulls/{state['number']}"), branch, api.bot, base, head)
    if "check_id" not in state:
        state["check_id"] = issue_check(
            api,
            head,
            f"daily:{base}:{tree}",
            f"Validated archived {mode} data for {date}. Base `{base}`, tree `{tree}`.",
        )
        save(state)
    if auto:
        merge_checked(api, state["number"], branch, base, head, tree, title, revalidate, state["check_id"])
