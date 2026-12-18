"""Offline release and failure replay. No GitHub, live DB, systemd or vendor calls."""

import copy
import datetime as dt
import hashlib
import json
import subprocess
from unittest.mock import Mock

import pandas as pd
import pytest

import confirm_code_pr as manual
import github_refresh as gh
import market_quality as quality
import pig_heat_v2 as pipeline
import scheduled_refresh as job
import verify_refresh as gate

DATE = dt.date(2026, 12, 18)
BASE = "a" * 40
HEAD = "b" * 40
TREE = "c" * 40
BRANCH = "hog-heat/heat-20261218-" + TREE[:12]


def at(h, m):
    return dt.datetime.combine(DATE, dt.time(h, m), gate.CST)


def pack(data, manifest):
    raw = json.dumps(data, ensure_ascii=False).encode()
    digest = hashlib.sha256(raw).hexdigest()
    m = dict(manifest, sha256=digest, short_hash=digest[:12], bytes=len(raw))
    return {gate.DATA: raw, gate.MANIFEST: json.dumps(m, ensure_ascii=False).encode()}


@pytest.fixture
def snapshot():
    d, m = (json.loads((pipeline.REPORT_DIR.parents[1] / k).read_bytes()) for k in gate.FILES)
    now = dt.datetime.fromisoformat(d["meta"]["updated_at"])
    mode = "eod" if now.time() >= dt.time(16, 30) else "heat"
    prev = copy.deepcopy(d)
    prev["meta"]["updated_at"] = (now - dt.timedelta(hours=1)).isoformat()
    cfg = json.loads(pipeline.DEFAULT_CONFIG_PATH.read_bytes())
    old = pack(prev, m)
    gate.verify(old, pack(d, m), cfg, mode, now)
    return d, m, old, cfg, mode, now


@pytest.mark.parametrize(
    "fault",
    [
        "weights",
        "endpoint",
        "html",
        "units",
        "shares",
        "factor",
        "excess",
        "event",
        "peaks",
        "late",
        "source",
        "hidden",
        "issuer",
        "fx_date",
        "period",
        "slot",
        "all_zero",
    ],
)
def test_even_rehashed_bad_data_is_refused(snapshot, fault):
    d, m, old, cfg, mode, now = snapshot
    e = d["entities"][0]
    i = e["series"]["dates"].index(e["latest"]["price_date"])
    if fault == "weights":
        d["meta"]["weights"]["douyin"] = 0.5
    elif fault == "endpoint":
        m["realtime_config"]["endpoint"] = "https://example.com/"
    elif fault == "html":
        e["series"]["peak_note"][0] = "<script>"
    elif fault == "units":
        d["meta"]["volume_unit"] = "lots"
    elif fault == "shares":
        e["series"]["volume_shares"][i] *= 100
    elif fault == "factor":
        e["series"]["adj_close"][i] = 834.751
    elif fault == "excess":
        e["latest"]["rs_20d_sector"] = 17.4889
    elif fault == "event":
        d["events"].append({})
    elif fault == "peaks":
        e["peaks"].append({"date": e["latest"]["price_date"]})
    elif fault == "late":
        now += dt.timedelta(hours=4)
    elif fault == "source":
        m["watermarks"]["xhs_pgy"] = "2000-01-01"
    elif fault == "hidden":
        e["series"]["formula"] = [0] * 366
    elif fault == "issuer":
        e["valuation"]["parent_share"] = 0.11
    elif fault == "fx_date":
        d["meta"]["hkd_cny_date"] = "2026-01-01"
    elif fault == "period":
        mode = "heat" if mode == "eod" else "eod"
    elif fault == "slot":
        e["intraday_last"]["slots"][-1] = "16:50"
    elif fault == "all_zero":
        for entity in d["entities"]:
            entity["series"]["dy_idx"][i] = 0
    with pytest.raises(ValueError):
        gate.verify(old, pack(d, m), cfg, mode, now)


def test_duplicate_keys_and_escaped_secrets():
    for raw in (b'{"a":1,"a":2}', b'{"note":"\\u002froot/private"}', b'{"a":1e500}'):
        with pytest.raises(ValueError):
            gate.strict_json(raw)


def test_exact_git_tree_and_one_parent(tmp_path, monkeypatch, snapshot):
    data, manifest, old, cfg, mode, now = snapshot
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("GIT_AUTHOR_NAME", "test")
    monkeypatch.setenv("GIT_AUTHOR_EMAIL", "test@example.org")
    monkeypatch.setenv("GIT_COMMITTER_NAME", "test")
    monkeypatch.setenv("GIT_COMMITTER_EMAIL", "test@example.org")
    gate.git("init", "-q")
    for name, raw in {**old, gate.ROOT + "/config/entities_v2.json": json.dumps(cfg).encode()}.items():
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(raw)
    gate.git("add", ".")
    tree = gate.git("write-tree").strip().decode()
    base = gate.git("commit-tree", tree, "-m", "base").strip().decode()
    files = pack(data, manifest)
    updated = gh.expected_tree(base, files)
    check_head = gate.git("commit-tree", updated, "-p", base, "-m", "data").strip().decode()
    assert gate.git("write-tree").strip().decode() == tree
    assert gate.blobs(check_head) == files
    real_verify = gate.verify
    monkeypatch.setattr(gate, "verify", lambda a, b, c, mode, _: real_verify(a, b, c, mode, now))
    gate.verify_pr(base, check_head, mode, files)
    with pytest.raises(ValueError, match="remote PR bytes differ"):
        gate.verify_pr(base, check_head, mode, old)
    with pytest.raises(ValueError, match="two data"):
        gh.expected_tree(base, dict(files, code=b"manual"))
    gate.git("read-tree", updated)
    (tmp_path / "formula.py").write_text("untrusted")
    gate.git("add", "formula.py")
    contaminated = gate.git("write-tree").strip().decode()
    extra = gate.git("commit-tree", contaminated, "-p", base, "-m", "code").strip().decode()
    with pytest.raises(ValueError, match="two data edits"):
        gate.verify_pr(base, extra, mode, files)
    multi = gate.git("commit-tree", updated, "-p", check_head, "-m", "second").strip().decode()
    with pytest.raises(ValueError, match="one direct child"):
        gate.verify_pr(base, multi, mode, files)


def test_auction_equal_price_is_not_a_close():
    days = pd.bdate_range(end=DATE, periods=250).strftime("%Y-%m-%d")
    bars = [
        dict(
            trade_date=d,
            open=52.95,
            close=52.95,
            low=52.95,
            high=52.95,
            adj_close=52.95,
            volume_shares=1000860,
            pct_chg=0,
        )
        for d in days
    ]
    snapshot = {k: bars for k in ("sh000300", "hk02419")}
    quotes = {
        k: dict(price=52.95, prev_close=52.95, pct_chg=0, volume_shares=1000860, time_str="20261218160910")
        for k in snapshot
    }
    quality.verify_batch(snapshot, quotes, at(16, 30), require_close=True)
    quotes["hk02419"]["time_str"] = "20261218160756"
    with pytest.raises(ValueError, match="not settled"):
        quality.verify_batch(snapshot, quotes, at(16, 30), require_close=True)
    quotes["hk02419"]["time_str"] = "20261218150014"
    quotes["sh000300"]["time_str"] = "20261218151500"
    with pytest.raises(ValueError, match="not settled"):
        quality.verify_batch(snapshot, quotes, at(15, 15), require_close=True)


def test_eod_finite_free_attempts(tmp_path, monkeypatch):
    clock = [at(15, 15)]
    monkeypatch.setattr(job, "now_cst", lambda: clock[0])
    monkeypatch.setattr(
        job.time, "sleep", lambda seconds: clock.__setitem__(0, clock[0] + dt.timedelta(seconds=seconds))
    )
    calls = []

    def run(argv, **kwargs):
        calls.append((argv[3], clock[0]))
        if argv[3] != "sync-intraday":
            assert argv[-1] == "--require-close"
            raise subprocess.CalledProcessError(1, argv)

    monkeypatch.setattr(job.subprocess, "run", run)
    with pytest.raises(subprocess.CalledProcessError):
        job.collect("eod", DATE, tmp_path)
    assert calls == [
        ("sync-intraday", at(15, 15)),
        ("rebuild-market", at(16, 30)),
        ("rebuild-market", at(16, 50)),
        ("rebuild-market", at(17, 30)),
    ]


def test_heat_failure_still_backs_up(tmp_path, monkeypatch):
    monkeypatch.setattr(job, "now_cst", lambda: at(9, 15))
    run = Mock(side_effect=[subprocess.CalledProcessError(1, "heat"), None])
    monkeypatch.setattr(job.subprocess, "run", run)
    with pytest.raises(subprocess.CalledProcessError):
        job.collect("heat", DATE, tmp_path)
    assert [call.args[0][3] for call in run.call_args_list] == ["sync-heat", "backup"]


def test_interrupted_paid_run_never_retried(tmp_path, monkeypatch):
    db = pipeline.open_db(tmp_path / "db" / "pig_heat.sqlite3")
    cfg = json.loads(pipeline.DEFAULT_CONFIG_PATH.read_bytes())
    pipeline.start_sync_log(db, "crashed", "heat_daily", "all", estimated_cost=0.186)
    monkeypatch.setattr(pipeline, "direct_session", Mock(side_effect=AssertionError("network")))
    with pytest.raises(ValueError, match="already attempted"):
        pipeline.sync_heat_all(db, tmp_path, cfg, "unused", None)
    db.close()


class FakeGitHub:
    bot = "daily[bot]"
    app_id = 11111

    def __init__(self):
        self.rules = [
            {"type": "pull_request"},
            {
                "type": "required_status_checks",
                "parameters": {
                    "strict_required_status_checks_policy": True,
                    "required_status_checks": [{"context": gh.CHECK, "integration_id": self.app_id}],
                },
            },
        ]
        self.check = {
            "name": gh.CHECK,
            "id": 75,
            "app": {"id": self.app_id},
            "head_sha": HEAD,
            "status": "completed",
            "conclusion": "success",
        }
        self.pr = dict(
            user=dict(login=self.bot, type="Bot"),
            state="open",
            draft=False,
            auto_merge=None,
            merged=False,
            base=dict(ref="main", sha=BASE, repo=dict(full_name=gh.REPO)),
            head=dict(ref=BRANCH, sha=HEAD, repo=dict(full_name=gh.REPO)),
            commits=1,
            changed_files=2,
            requested_reviewers=[],
            requested_teams=[],
            labels=[],
            comments=0,
            review_comments=0,
            mergeable=True,
            mergeable_state="clean",
        )
        self.base, self.tree, self.reviews = BASE, TREE, []
        self.writes = []

    def __call__(self, method, path, **payload):
        if method != "GET":
            self.writes.append((method, path, payload))
            return {
                "/git/trees": dict(sha=TREE),
                "/git/commits": dict(sha=HEAD),
                "/git/refs": {},
                "/pulls": dict(number=9),
                "/pulls/9/merge": dict(merged=True, sha="d" * 40),
                "/check-runs": dict(self.check, external_id=payload.get("external_id")),
            }[path]
        if path.startswith("/git/commits/"):
            return dict(sha=path.split("/")[-1], parents=[dict(sha=BASE)], tree=dict(sha=self.tree))
        return {
            "/rules/branches/main": self.rules,
            "/pulls/9": self.pr,
            "/pulls/9/reviews": self.reviews,
            "/git/ref/heads/main": dict(object=dict(sha=self.base)),
            "/git/ref/heads/" + BRANCH: dict(object=dict(sha=HEAD)),
            f"/compare/{BASE}...{HEAD}": dict(
                merge_base_commit=dict(sha=BASE), files=[{"filename": "formula.py"}]
            ),
            f"/commits/{HEAD}/check-runs?per_page=100": dict(total_count=1, check_runs=[self.check]),
        }[path]


@pytest.mark.parametrize(
    "fault",
    [
        "head",
        "base",
        "unprotected",
        "non_strict",
        "different_app",
        "different_sha",
        "different_id",
        "spoofed_workflow",
        "tree",
        "author",
        "draft",
        "fork",
        "review",
        "failed",
        "changed_files",
        "labels",
        "auto_merge",
    ],
)
def test_race_between_passing_check_and_merge(fault):
    api = FakeGitHub()

    def drift():
        if fault == "head":
            api.pr["head"]["sha"] = "e" * 40
        elif fault == "base":
            api.base = "e" * 40
        elif fault == "unprotected":
            api.rules.clear()
        elif fault == "non_strict":
            api.rules[1]["parameters"]["strict_required_status_checks_policy"] = False
        elif fault == "different_app":
            api.check["app"]["id"] += 1
        elif fault == "different_sha":
            api.check["head_sha"] = BASE
        elif fault == "different_id":
            api.check["id"] += 1
        elif fault == "spoofed_workflow":
            api.rules[1]["parameters"]["required_status_checks"][0]["integration_id"] = 15368
        elif fault == "tree":
            api.tree = BASE
        elif fault == "author":
            api.pr["user"]["login"] = "other"
        elif fault == "fork":
            api.pr["head"]["repo"]["full_name"] = "other/AlphaNotes"
        elif fault == "review":
            api.reviews.append({"state": "CHANGES_REQUESTED"})
        elif fault == "failed":
            api.check["conclusion"] = "failure"
        elif fault == "changed_files":
            api.pr["changed_files"] = 3
        else:
            api.pr[fault] = True

    with pytest.raises(ValueError):
        gh.merge_checked(api, 9, BRANCH, BASE, HEAD, TREE, "test", drift, 75)
    assert not api.writes


def test_pr_first_then_resume_without_duplicate(monkeypatch):
    api, state, revalidate = FakeGitHub(), {}, Mock()
    monkeypatch.setattr(gh, "expected_tree", lambda *_: TREE)
    monkeypatch.setattr(gh, "git", lambda *_: b"e" * 40)
    monkeypatch.setattr(gh, "verify_pr", Mock())
    args = (api, BASE, dict.fromkeys(gate.FILES, b"{}"), DATE, "heat", state, lambda _: None, revalidate)
    gh.publish(*args, auto=False)
    assert [w[1] for w in api.writes] == ["/git/trees", "/git/commits", "/git/refs", "/pulls", "/check-runs"]
    assert api.writes[2][2]["ref"] == "refs/heads/" + BRANCH
    gh.publish(*args, auto=True)
    assert revalidate.call_count == 3
    assert len(api.writes) == 6
    method, path, payload = api.writes[-1]
    assert (method, path, payload["sha"], payload["merge_method"]) == (
        "PUT",
        "/pulls/9/merge",
        HEAD,
        "squash",
    )


def test_rejected_remote_tree_never_gets_check(monkeypatch):
    api = FakeGitHub()
    monkeypatch.setattr(gh, "expected_tree", lambda *_: TREE)
    monkeypatch.setattr(gh, "git", lambda *_: b"e" * 40)
    monkeypatch.setattr(gh, "verify_pr", Mock(side_effect=ValueError("untrusted workflow")))
    with pytest.raises(ValueError, match="untrusted"):
        gh.publish(
            api, BASE, dict.fromkeys(gate.FILES, b"{}"), DATE, "heat", {}, lambda _: None, Mock(), True
        )
    assert not any(path == "/check-runs" or path.endswith("merge") for _, path, _ in api.writes)


def test_manual_app_cannot_write_pr_or_merge(monkeypatch):
    key = Mock()
    key.is_symlink.return_value = False
    key.stat.return_value = Mock(st_uid=0, st_mode=0o600)
    key.resolve.return_value.is_relative_to.return_value = False
    monkeypatch.setattr(gh, "Path", Mock(return_value=key))
    monkeypatch.setattr(gh, "jwt", Mock(return_value="mock-jwt"))
    for name in ["PIG_APP_ID", "PIG_INSTALLATION_ID", "PIG_APP_KEY"]:
        monkeypatch.setenv(name, "11111")
    request = Mock(side_effect=[{"slug": "daily"}, {"token": "mock-installation"}])
    monkeypatch.setattr(gh.App, "request", request)
    app = gh.App(manual=True)
    assert request.call_args.kwargs["permissions"] == dict(
        contents="read", pull_requests="read", checks="write"
    )
    for verb, path in [("PUT", "/pulls/9/merge"), ("POST", "/pulls"), ("PATCH", "/git/refs/heads/main")]:
        with pytest.raises(ValueError, match="only attest"):
            app(verb, path)
    assert request.call_count == 2


@pytest.mark.parametrize("case", ["admin", "not_root", "not_admin", "sha", "auto", "bot", "cancel"])
def test_code_pr_is_only_attested_by_interactive_admin(monkeypatch, case):
    api = FakeGitHub()
    if case != "bot":
        api.pr["user"]["login"] = "user"
        api.pr["head"]["ref"] = "code-change"
    if case == "auto":
        api.pr["auto_merge"] = {"merge_method": "squash"}
    monkeypatch.setattr(manual.os, "getuid", lambda: 1 if case == "not_root" else 0)
    monkeypatch.setattr(manual.os, "geteuid", lambda: 0)
    monkeypatch.setattr(manual.sys, "stdin", Mock(isatty=lambda: True))
    monkeypatch.setattr(manual.sys, "stderr", Mock(isatty=lambda: True))
    monkeypatch.setattr(
        manual, "git", lambda cmd, *_: {"branch": b"main", "status": b"", "rev-parse": BASE.encode()}[cmd]
    )
    monkeypatch.setattr(manual, "require_approved", Mock())
    monkeypatch.setattr(manual.getpass, "getpass", lambda *_: "dummy")
    replies = [
        {"type": "User", "id": 9, "login": "admin"},
        {"permission": "write" if case == "not_admin" else "admin", "user": {"id": 9}},
    ]
    monkeypatch.setattr(
        manual.requests.Session, "get", lambda *_a, **_k: Mock(status_code=200, json=lambda: replies.pop(0))
    )
    client = Mock(return_value=api)
    monkeypatch.setattr(manual, "App", client)

    def respond(prompt):
        if case == "sha":
            api.pr["head"]["sha"] = BASE
        return "" if case == "cancel" else f"confirm {gh.REPO} 9 {HEAD}"

    monkeypatch.setattr("builtins.input", respond)
    if case == "admin":
        manual.confirm(9, HEAD)
        client.assert_called_once_with(manual=True)
        assert len(api.writes) == 1
        method, path, body = api.writes[0]
        assert (method, path, body["head_sha"]) == ("POST", "/check-runs", HEAD)
        assert body["external_id"] == f"manual:9:{BASE}:admin"
    else:
        with pytest.raises(ValueError):
            manual.confirm(9, HEAD)
        assert not api.writes
