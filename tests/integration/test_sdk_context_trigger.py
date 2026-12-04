"""The optional SDK supplement preserves native review-context authority."""

from __future__ import annotations

import builtins
import copy
import hashlib
import importlib
import json
import shutil
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from test_begin_close_commands import commit_all, create_repository, make_ready
from test_governance_paths import _auto_unit
from test_verify_command import _plan

from aiflow import cli, verification_service
from aiflow.errors import StorageError
from aiflow.review_service import build_review_context, validate_review_context
from aiflow.status_service import summarize_task
from aiflow.storage import atomic_write_json, atomic_write_yaml, read_task_json, resolve_task_path
from aiflow.task_service import load_task_record, transition_task_record
from tests._support import seed_tree_sha256
from tests.e2e.scenario_support import snap_tree

TID, DOC = "TASK-0001", "docs/contract.md"


def _build_ready_task(tmp_path: Path, mp: pytest.MonkeyPatch) -> Path:
    repo = create_repository(tmp_path / "repository")
    (repo / "docs").mkdir()
    (repo / DOC).write_text("# Contract\n\nOriginal.\n", encoding="utf-8")
    (repo / "docs/unchanged.md").write_text("# Unchanged\n", encoding="utf-8")
    (repo / ".gitignore").write_text("/build/\n/.ai/tasks/*/logs/\n", encoding="utf-8")
    commit_all(repo, "docs: baseline contract")
    mp.chdir(repo)
    assert cli.main(["start", "--objective", "Revise contract", "--allow", "docs/**"]) == 0
    t = load_task_record(repo, TID).task
    u = _auto_unit(TID)
    u["impact_scope"], u["impact"] = [DOC], {"level": "medium"}
    t["decision_units"] = [u]
    atomic_write_yaml(resolve_task_path(repo, TID, "task.yaml"), t)
    make_ready(repo, route="REVIEW", valid_approval=True)
    assert cli.main(["begin", TID, "--actor", "implementer"]) == 0
    (repo / DOC).write_text("# Contract\n\nRevised.\n", encoding="utf-8")
    commit_all(repo, "docs: implement change")
    mp.setattr(verification_service, "parse_verification_plan", _plan())
    assert cli.main(["verify", TID, "--actor", "verifier"]) == 0
    s = summarize_task(repo, TID)
    assert (s.current_state, s.classification, s.evidence) == (
        "WAITING_FOR_FINAL_REVIEW",
        "fresh",
        "passed",
    )
    return repo


@pytest.fixture(scope="module")
def ready_task_template(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Path]:
    with pytest.MonkeyPatch.context() as mp:
        repo = _build_ready_task(tmp_path_factory.mktemp("sdk-template"), mp)
    exp = seed_tree_sha256(repo)
    yield repo
    assert seed_tree_sha256(repo) == exp


@pytest.fixture
def ready_repo(
    ready_task_template: Path,
    tmp_path_factory: pytest.TempPathFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> Path:
    repo = tmp_path_factory.mktemp("sdk-case") / "repository"
    shutil.copytree(ready_task_template, repo, copy_function=shutil.copyfile)
    monkeypatch.chdir(repo)
    monkeypatch.setattr(verification_service, "parse_verification_plan", _plan())
    return repo


def native_bytes(repo: Path) -> dict[str, bytes | None]:
    return snap_tree(resolve_task_path(repo, TID))


def args_for(repo: Path, *, output: Path | None = None, stage: str = "implementation") -> list[str]:
    out = str(output or repo / "build/sdk-supplement")
    return [
        "review",
        "context",
        TID,
        "--stage",
        stage,
        "--sdk-review-enable-once",
        "--sdk-review-document",
        DOC,
        "--sdk-review-reference-document",
        DOC,
        "--sdk-review-question",
        "Check changed requirement.",
        "--sdk-review-output",
        out,
    ]


def fake_rt(
    mp: pytest.MonkeyPatch, *, status: str = "completed", outcome: str = "APPROVE"
) -> list[dict[str, Any]]:
    calls: list[dict[str, Any]] = []
    fnd = {
        "finding_id": "RF-001",
        "severity": "medium",
        "title": "C",
        "path": DOC,
        "line": 3,
        "evidence": "C.",
    }

    def run(req: dict[str, Any], _w: Path, _e: dict[str, str]) -> dict[str, Any]:
        calls.append(copy.deepcopy(req))
        fnds = [] if outcome == "APPROVE" else [fnd]
        rep = json.dumps({"outcome": outcome, "summary": "Scoped.", "findings": fnds})
        return {"status": status, "report": rep, "runtime_version": "0.163.0"}

    mp.setattr(importlib.import_module("aiflow.sdk_review"), "_run_sdk", run)
    return calls


def block_sdk(mp: pytest.MonkeyPatch) -> list[str]:
    hit: list[str] = []
    ri, rm = builtins.__import__, importlib.import_module

    def _fail(name: str) -> None:
        hit.append(name)
        raise AssertionError("SDK imported early")

    def gi(name: str, *a: Any, **kw: Any) -> Any:
        fl = kw.get("fromlist", a[2] if len(a) > 2 else ()) or ()
        if (
            name == "aiflow.sdk_review"
            or name.startswith("openai_codex")
            or (name == "aiflow" and "sdk_review" in fl)
        ):
            _fail(name)
        return ri(name, *a, **kw)

    def gm(name: str, pkg: str | None = None) -> Any:
        if name == "aiflow.sdk_review" or name.startswith("openai_codex"):
            _fail(name)
        return rm(name, pkg)

    mp.setattr(builtins, "__import__", gi)
    mp.setattr(importlib, "import_module", gm)
    return hit


def rehash(ctx: dict[str, Any]) -> dict[str, Any]:
    raw = json.dumps(
        {k: v for k, v in ctx.items() if k != "context_sha256"},
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    ctx["context_sha256"] = hashlib.sha256(raw.encode("utf-8")).hexdigest()
    validate_review_context(ctx)
    return ctx


def reject_early(
    repo: Path, argv: list[str], mp: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    bef, hit = native_bytes(repo), block_sdk(mp)
    capsys.readouterr()
    assert cli.main(argv) == 1
    cap = capsys.readouterr()
    assert cap.err and str(repo) not in cap.err
    assert hit == [] and native_bytes(repo) == bef and not (repo / "build").exists()


@pytest.mark.parametrize("outcome", ["APPROVE", "REQUEST_CHANGES"])
def test_supplement_dispatch_and_default_context_output(
    ready_repo: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    outcome: str,
) -> None:
    exp = dict(build_review_context(ready_repo, TID, "implementation"))
    bef, calls = native_bytes(ready_repo), fake_rt(monkeypatch, outcome=outcome)
    capsys.readouterr()
    assert cli.main(args_for(ready_repo)) == 0
    cap = capsys.readouterr()
    assert json.loads(cap.out) == exp and "completed" in cap.err and len(calls) == 1
    assert (
        calls[0]["candidate"] == exp["subject_commit"]
        and calls[0]["reference"] == exp["base_commit"]
    )
    rcpt = json.loads(
        (ready_repo / "build/sdk-supplement/receipt.json").read_text(encoding="utf-8")
    )
    assert rcpt["report"]["outcome"] == outcome
    exp_bind = {
        "node": "review_context_implementation",
        "task_id": TID,
        "context_sha256": exp["context_sha256"],
    }
    assert rcpt["trigger_binding"] == exp_bind and native_bytes(ready_repo) == bef


@pytest.mark.parametrize("to_file", [False, True])
def test_default_context_output_and_zero_runner_import(
    ready_repo: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    to_file: bool,
) -> None:
    exp, bef, hit = (
        dict(build_review_context(ready_repo, TID, "implementation")),
        native_bytes(ready_repo),
        block_sdk(monkeypatch),
    )
    dest = tmp_path / "native-context.json"
    argv = ["review", "context", TID, "--stage", "implementation"]
    if to_file:
        argv += ["--output", str(dest)]
    capsys.readouterr()
    assert cli.main(argv) == 0
    cap = capsys.readouterr()
    assert (
        cap.err == ""
        and hit == []
        and native_bytes(ready_repo) == bef
        and not (repo_b := ready_repo / "build").exists()
    )
    _ = repo_b
    if to_file:
        assert (
            cap.out.strip() == str(dest.resolve())
            and json.loads(dest.read_text(encoding="utf-8")) == exp
        )
    else:
        assert json.loads(cap.out) == exp


def test_early_rejections_before_runner_import(
    ready_repo: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    for flg, val in [
        ("--sdk-review-document", DOC),
        ("--sdk-review-output", "build/p"),
        ("--sdk-review-global-instructions-sha256", "0" * 64),
    ]:
        reject_early(
            ready_repo,
            ["review", "context", TID, "--stage", "implementation", flg, val],
            monkeypatch,
            capsys,
        )
        monkeypatch.undo()
    reject_early(ready_repo, args_for(ready_repo, stage="design"), monkeypatch, capsys)
    monkeypatch.undo()
    for flg in (
        "--sdk-review-document",
        "--sdk-review-reference-document",
        "--sdk-review-question",
        "--sdk-review-output",
    ):
        av = args_for(ready_repo)
        del av[av.index(flg) : av.index(flg) + 2]
        reject_early(ready_repo, av, monkeypatch, capsys)
        monkeypatch.undo()
    for doc in ("docs/unchanged.md", "../docs/contract.md"):
        av = args_for(ready_repo)
        av[av.index("--sdk-review-document") + 1] = doc
        reject_early(ready_repo, av, monkeypatch, capsys)
        monkeypatch.undo()


@pytest.mark.parametrize("cond", ["classification", "stale-evidence", "failed-evidence", "state"])
def test_unready_native_facts_reject_before_import(
    ready_repo: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], cond: str
) -> None:
    if cond == "classification":
        rec = read_task_json(ready_repo, TID, "classification.json")
        rec["policy_sha256"] = "0" * 64
        atomic_write_json(resolve_task_path(ready_repo, TID, "classification.json"), rec)
    elif cond == "state":
        transition_task_record(
            ready_repo,
            TID,
            target_state="VERIFYING",
            event_type="verification_restarted",
            actor="f",
            payload={},
            satisfied_preconditions={"reverification_requested"},
        )
    else:
        rec = read_task_json(ready_repo, TID, "evidence.json")
        k, v = (
            ("conclusion", "failed")
            if cond == "failed-evidence"
            else ("subject_commit", rec["base_commit"])
        )
        rec[k] = v
        atomic_write_json(resolve_task_path(ready_repo, TID, "evidence.json"), rec)
    reject_early(ready_repo, args_for(ready_repo), monkeypatch, capsys)


def test_wrong_binding_recompute_drift_and_governance_tail(
    ready_repo: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    orig = cli.build_review_context
    for bnd in ("task_id", "base_commit", "hash"):

        def wrong(*a: Any, b: str = bnd, **kw: Any) -> dict[str, Any]:
            ctx = copy.deepcopy(dict(orig(*a, **kw)))
            if b == "task_id":
                ctx["task_id"] = "TASK-9999"
            elif b == "base_commit":
                ctx["base_commit"] = ctx["subject_commit"]
            else:
                ctx["context_sha256"] = "0" * 64
                return ctx
            return rehash(ctx)

        monkeypatch.setattr(cli, "build_review_context", wrong)
        reject_early(ready_repo, args_for(ready_repo), monkeypatch, capsys)
        monkeypatch.undo()

    calls = 0

    def changing(*a: Any, **kw: Any) -> dict[str, Any]:
        nonlocal calls
        calls += 1
        ctx = copy.deepcopy(dict(orig(*a, **kw)))
        if calls >= 2:
            ctx["content"]["goal"] = "Changed"
            return rehash(ctx)
        return ctx

    monkeypatch.setattr(cli, "build_review_context", changing)
    reject_early(ready_repo, args_for(ready_repo), monkeypatch, capsys)
    monkeypatch.undo()
    monkeypatch.chdir(ready_repo)
    monkeypatch.setattr(verification_service, "parse_verification_plan", _plan())
    subj = load_task_record(ready_repo, TID).task["subject_commit"]
    resolve_task_path(ready_repo, TID, "tail.md").write_text("Tail.\n", encoding="utf-8")
    commit_all(ready_repo, "tail")
    bef, rcalls = native_bytes(ready_repo), fake_rt(monkeypatch)
    capsys.readouterr()
    assert cli.main(args_for(ready_repo)) == 0 and len(rcalls) == 1
    assert rcalls[0]["candidate"] == subj and native_bytes(ready_repo) == bef


@pytest.mark.parametrize("status", ["completed", "failed", "unknown"])
def test_supplement_result_retained_and_never_replays(
    ready_repo: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    status: str,
) -> None:
    exp = dict(build_review_context(ready_repo, TID, "implementation"))
    bef, calls = native_bytes(ready_repo), fake_rt(monkeypatch, status=status)
    capsys.readouterr()
    assert cli.main(args_for(ready_repo)) == (0 if status == "completed" else 1)
    cap = capsys.readouterr()
    assert json.loads(cap.out) == exp and status in cap.err
    rp = ready_repo / "build/sdk-supplement/receipt.json"
    ob = rp.read_bytes()
    assert cli.main(args_for(ready_repo)) == 1 and len(calls) == 1
    assert rp.read_bytes() == ob and native_bytes(ready_repo) == bef


def test_execution_exception_dispatch_recheck_and_output_failure(
    ready_repo: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    exp, bef = (
        dict(build_review_context(ready_repo, TID, "implementation")),
        native_bytes(ready_repo),
    )

    def _rt(*_a: Any, **_kw: Any) -> Any:
        raise RuntimeError("PRIVATE SDK")

    monkeypatch.setattr(importlib.import_module("aiflow.sdk_review"), "execute_review", _rt)
    capsys.readouterr()
    assert cli.main(args_for(ready_repo)) == 1
    cap = capsys.readouterr()
    assert json.loads(cap.out) == exp and cap.err and "PRIVATE" not in cap.err
    assert str(ready_repo) not in cap.err and native_bytes(ready_repo) == bef

    monkeypatch.undo()
    monkeypatch.chdir(ready_repo)
    monkeypatch.setattr(verification_service, "parse_verification_plan", _plan())
    calls, orig, cnt = fake_rt(monkeypatch), cli.build_review_context, 0

    def late(*a: Any, **kw: Any) -> dict[str, Any]:
        nonlocal cnt
        cnt += 1
        ctx = copy.deepcopy(dict(orig(*a, **kw)))
        if cnt >= 3:
            ctx["content"]["goal"] = "Changed late"
            return rehash(ctx)
        return ctx

    monkeypatch.setattr(cli, "build_review_context", late)
    capsys.readouterr()
    assert (
        cli.main(args_for(ready_repo)) == 1 and calls == [] and not (ready_repo / "build").exists()
    )

    monkeypatch.undo()
    monkeypatch.chdir(ready_repo)
    monkeypatch.setattr(verification_service, "parse_verification_plan", _plan())
    calls2 = fake_rt(monkeypatch)
    dest = tmp_path / "native-context.json"
    dest.write_bytes(b"Prev\n")

    def _st(*_a: Any, **_kw: Any) -> Any:
        raise StorageError("u", code="STORAGE_WRITE_FAILED")

    monkeypatch.setattr(cli, "atomic_write_json", _st)
    capsys.readouterr()
    assert cli.main(args_for(ready_repo) + ["--output", str(dest)]) == 1
    assert dest.read_bytes() == b"Prev\n" and calls2 == []
