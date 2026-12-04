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
from test_begin_close_commands import commit_all, create_repository, make_ready, run_git
from test_governance_paths import _auto_unit
from test_verify_command import _plan

from aiflow import cli, verification_service
from aiflow.errors import StorageError
from aiflow.review_service import build_review_context, validate_review_context
from aiflow.status_service import summarize_task
from aiflow.storage import atomic_write_json, atomic_write_yaml, read_task_json, resolve_task_path
from aiflow.task_service import load_task_record, transition_task_record
from tests._support import seed_tree_sha256

TASK_ID, DOCUMENT = "TASK-0001", "docs/contract.md"


def _build_ready_task(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    repo = create_repository(tmp_path / "repository")
    (repo / "docs").mkdir()
    (repo / DOCUMENT).write_text("# Contract\n\nOriginal requirement.\n", encoding="utf-8")
    (repo / "docs/unchanged.md").write_text("# Unchanged\n", encoding="utf-8")
    (repo / ".gitignore").write_text("/build/\n/.ai/tasks/*/logs/\n", encoding="utf-8")
    commit_all(repo, "docs: baseline contract")
    monkeypatch.chdir(repo)
    assert cli.main(["start", "--objective", "Revise one contract", "--allow", "docs/**"]) == 0
    task = load_task_record(repo, TASK_ID).task
    unit = _auto_unit(TASK_ID)
    unit["impact_scope"], unit["impact"] = [DOCUMENT], {"level": "medium"}
    task["decision_units"] = [unit]
    atomic_write_yaml(resolve_task_path(repo, TASK_ID, "task.yaml"), task)
    make_ready(repo, route="REVIEW", valid_approval=True)
    assert cli.main(["begin", TASK_ID, "--actor", "implementer"]) == 0
    (repo / DOCUMENT).write_text("# Contract\n\nRevised requirement.\n", encoding="utf-8")
    commit_all(repo, "docs: implement the bounded contract change")
    monkeypatch.setattr(verification_service, "parse_verification_plan", _plan())
    assert cli.main(["verify", TASK_ID, "--actor", "verifier"]) == 0
    status = summarize_task(repo, TASK_ID)
    assert (status.current_state, status.classification, status.evidence) == (
        "WAITING_FOR_FINAL_REVIEW",
        "fresh",
        "passed",
    )
    assert (
        DOCUMENT
        in build_review_context(repo, TASK_ID, "implementation")["content"]["diff_summary"][
            "changed_paths"
        ]
    )
    return repo


@pytest.fixture(scope="module")
def ready_task_template(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Path]:
    with pytest.MonkeyPatch.context() as mp:
        repo = _build_ready_task(tmp_path_factory.mktemp("sdk-template"), mp)
    expected = seed_tree_sha256(repo)
    yield repo
    assert seed_tree_sha256(repo) == expected


@pytest.fixture
def ready_task(
    ready_task_template: Path,
    tmp_path_factory: pytest.TempPathFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> Path:
    repo = tmp_path_factory.mktemp("sdk-case") / "repository"
    shutil.copytree(ready_task_template, repo, copy_function=shutil.copyfile)
    monkeypatch.chdir(repo)
    monkeypatch.setattr(verification_service, "parse_verification_plan", _plan())
    return repo


def native_bytes(repo: Path) -> dict[str, bytes]:
    root = resolve_task_path(repo, TASK_ID)
    return {p.relative_to(root).as_posix(): p.read_bytes() for p in root.rglob("*") if p.is_file()}


def arguments(
    repo: Path, *, output: Path | None = None, stage: str = "implementation"
) -> list[str]:
    return [
        "review",
        "context",
        TASK_ID,
        "--stage",
        stage,
        "--sdk-review-enable-once",
        "--sdk-review-document",
        DOCUMENT,
        "--sdk-review-reference-document",
        DOCUMENT,
        "--sdk-review-question",
        "Check the changed requirement against the fixed reference.",
        "--sdk-review-output",
        str(output or repo / "build/sdk-supplement"),
    ]


def install_fake_runtime(
    monkeypatch: pytest.MonkeyPatch, *, status: str = "completed", outcome: str = "APPROVE"
) -> list[dict[str, Any]]:
    calls: list[dict[str, Any]] = []

    def run(request: dict[str, Any], _workdir: Path, _expected: dict[str, str]) -> dict[str, Any]:
        calls.append(copy.deepcopy(request))
        findings = (
            []
            if outcome == "APPROVE"
            else [
                {
                    "finding_id": "RF-001",
                    "severity": "medium",
                    "title": "Conflict",
                    "path": DOCUMENT,
                    "line": 3,
                    "evidence": "Conflict.",
                }
            ]
        )
        return {
            "status": status,
            "report": json.dumps(
                {"outcome": outcome, "summary": "Scoped review.", "findings": findings}
            ),
            "runtime_version": "0.163.0",
        }

    monkeypatch.setattr(importlib.import_module("aiflow.sdk_review"), "_run_sdk", run)
    return calls


def block_sdk_imports(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    attempted: list[str] = []
    r_imp, r_mod = builtins.__import__, importlib.import_module

    def guarded(name: str, *args: Any, **kwargs: Any) -> Any:
        fromlist = kwargs.get("fromlist", args[2] if len(args) > 2 else ()) or ()
        if (
            name == "aiflow.sdk_review"
            or name.startswith("openai_codex")
            or (name == "aiflow" and "sdk_review" in fromlist)
        ):
            attempted.append(name)
            raise AssertionError("SDK runner imported before supplement eligibility")
        return r_imp(name, *args, **kwargs)

    def guarded_mod(name: str, pkg: str | None = None) -> Any:
        if name == "aiflow.sdk_review" or name.startswith("openai_codex"):
            attempted.append(name)
            raise AssertionError("SDK runner imported before supplement eligibility")
        return r_mod(name, pkg)

    monkeypatch.setattr(builtins, "__import__", guarded)
    monkeypatch.setattr(importlib, "import_module", guarded_mod)
    return attempted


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


def reject_before_runner_import(
    repo: Path, argv: list[str], mp: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    before, attempted = native_bytes(repo), block_sdk_imports(mp)
    capsys.readouterr()
    assert cli.main(argv) == 1
    cap = capsys.readouterr()
    assert cap.err and str(repo) not in cap.err and attempted == []
    assert native_bytes(repo) == before and not (repo / "build").exists()


@pytest.mark.parametrize("outcome", ["APPROVE", "REQUEST_CHANGES"])
def test_enabled_supplement_dispatches_once_without_native_state_effects(
    ready_task: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    outcome: str,
) -> None:
    expected = dict(build_review_context(ready_task, TASK_ID, "implementation"))
    before, calls = native_bytes(ready_task), install_fake_runtime(monkeypatch, outcome=outcome)
    capsys.readouterr()
    assert cli.main(arguments(ready_task)) == 0
    cap = capsys.readouterr()
    assert json.loads(cap.out) == expected and "completed" in cap.err and len(calls) == 1
    assert (
        calls[0]["candidate"] == expected["subject_commit"]
        and calls[0]["reference"] == expected["base_commit"]
    )
    receipt = json.loads(
        (ready_task / "build/sdk-supplement/receipt.json").read_text(encoding="utf-8")
    )
    assert receipt["report"]["outcome"] == outcome
    assert receipt["trigger_binding"] == {
        "node": "review_context_implementation",
        "task_id": TASK_ID,
        "context_sha256": expected["context_sha256"],
    }
    assert native_bytes(ready_task) == before


@pytest.mark.parametrize("file_output", [False, True])
def test_default_context_output_and_zero_runner_import_are_unchanged(
    ready_task: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    file_output: bool,
) -> None:
    expected, before, attempted = (
        dict(build_review_context(ready_task, TASK_ID, "implementation")),
        native_bytes(ready_task),
        block_sdk_imports(monkeypatch),
    )
    dest = tmp_path / "native-context.json"
    argv = ["review", "context", TASK_ID, "--stage", "implementation"] + (
        ["--output", str(dest)] if file_output else []
    )
    capsys.readouterr()
    assert cli.main(argv) == 0
    cap = capsys.readouterr()
    assert (
        cap.err == ""
        and attempted == []
        and native_bytes(ready_task) == before
        and not (ready_task / "build").exists()
    )
    if file_output:
        assert (
            cap.out.strip() == str(dest.resolve())
            and json.loads(dest.read_text(encoding="utf-8")) == expected
        )
    else:
        assert json.loads(cap.out) == expected


@pytest.mark.parametrize(
    ("flag", "value"),
    [
        ("--sdk-review-document", DOCUMENT),
        ("--sdk-review-reference-document", DOCUMENT),
        ("--sdk-review-question", "Check this contract."),
        ("--sdk-review-output", "build/partial"),
        ("--sdk-review-global-instructions-sha256", "0" * 64),
    ],
)
def test_partial_options_without_enable_reject_before_runner_import(
    ready_task: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    flag: str,
    value: str,
) -> None:
    reject_before_runner_import(
        ready_task,
        ["review", "context", TASK_ID, "--stage", "implementation", flag, value],
        monkeypatch,
        capsys,
    )


def test_design_stage_rejects_enabled_supplement_before_runner_import(
    ready_task: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    reject_before_runner_import(
        ready_task, arguments(ready_task, stage="design"), monkeypatch, capsys
    )


@pytest.mark.parametrize(
    "flag",
    [
        "--sdk-review-document",
        "--sdk-review-reference-document",
        "--sdk-review-question",
        "--sdk-review-output",
    ],
)
def test_enabled_supplement_requires_each_explicit_material_before_runner_import(
    ready_task: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], flag: str
) -> None:
    argv = arguments(ready_task)
    del argv[argv.index(flag) : argv.index(flag) + 2]
    reject_before_runner_import(ready_task, argv, monkeypatch, capsys)


@pytest.mark.parametrize(
    "condition", ["classification", "stale-evidence", "failed-evidence", "state"]
)
def test_unready_native_facts_reject_before_runner_import(
    ready_task: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    condition: str,
) -> None:
    if condition == "classification":
        rec = read_task_json(ready_task, TASK_ID, "classification.json")
        rec["policy_sha256"] = "0" * 64
        atomic_write_json(resolve_task_path(ready_task, TASK_ID, "classification.json"), rec)
    elif condition == "state":
        transition_task_record(
            ready_task,
            TASK_ID,
            target_state="VERIFYING",
            event_type="verification_restarted",
            actor="fixture",
            payload={},
            satisfied_preconditions={"reverification_requested"},
        )
    else:
        rec = read_task_json(ready_task, TASK_ID, "evidence.json")
        if condition == "failed-evidence":
            rec["conclusion"] = "failed"
        else:
            rec["subject_commit"] = rec["base_commit"]
        atomic_write_json(resolve_task_path(ready_task, TASK_ID, "evidence.json"), rec)
    reject_before_runner_import(ready_task, arguments(ready_task), monkeypatch, capsys)


@pytest.mark.parametrize(
    "binding", ["task_id", "repository_id", "base_commit", "subject_commit", "hash"]
)
def test_wrong_context_binding_or_hash_rejects_before_runner_import(
    ready_task: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    binding: str,
) -> None:
    orig = cli.build_review_context

    def wrong(*args: Any, **kwargs: Any) -> dict[str, Any]:
        ctx = copy.deepcopy(dict(orig(*args, **kwargs)))
        if binding == "task_id":
            ctx["task_id"] = "TASK-9999"
        elif binding == "repository_id":
            ctx["repository_id"] = "123e4567-e89b-42d3-a456-426614174001"
        elif binding in {"base_commit", "subject_commit"}:
            ctx[binding] = ctx["subject_commit" if binding == "base_commit" else "base_commit"]
        else:
            ctx["context_sha256"] = "0" * 64
            return ctx
        return rehash(ctx)

    monkeypatch.setattr(cli, "build_review_context", wrong)
    reject_before_runner_import(ready_task, arguments(ready_task), monkeypatch, capsys)


@pytest.mark.parametrize(
    "path", ["docs/unchanged.md", "docs/missing.md", "tracked.txt", "../docs/contract.md"]
)
def test_candidate_selection_must_be_explicit_changed_documentation(
    ready_task: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], path: str
) -> None:
    argv = arguments(ready_task)
    argv[argv.index("--sdk-review-document") + 1] = path
    reject_before_runner_import(ready_task, argv, monkeypatch, capsys)


def test_recomputed_context_change_and_governance_head_tail(
    ready_task: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    orig, calls = cli.build_review_context, 0

    def changing(*args: Any, **kwargs: Any) -> dict[str, Any]:
        nonlocal calls
        calls += 1
        ctx = copy.deepcopy(dict(orig(*args, **kwargs)))
        if calls >= 2:
            ctx["content"]["goal"] = "Changed"
            return rehash(ctx)
        return ctx

    monkeypatch.setattr(cli, "build_review_context", changing)
    reject_before_runner_import(ready_task, arguments(ready_task), monkeypatch, capsys)
    assert calls >= 2

    monkeypatch.undo()
    monkeypatch.chdir(ready_task)
    monkeypatch.setattr(verification_service, "parse_verification_plan", _plan())
    subj = load_task_record(ready_task, TASK_ID).task["subject_commit"]
    resolve_task_path(ready_task, TASK_ID, "tail.md").write_text("Tail.\n", encoding="utf-8")
    commit_all(ready_task, "tail")
    assert (
        run_git(ready_task, "rev-parse", "HEAD") != subj
        and summarize_task(ready_task, TASK_ID).evidence == "passed"
    )
    before, runtime_calls = native_bytes(ready_task), install_fake_runtime(monkeypatch)
    capsys.readouterr()
    assert cli.main(arguments(ready_task)) == 0
    cand = next(i for i in runtime_calls[0]["documents"] if i["role"] == "candidate")
    assert (
        len(runtime_calls) == 1
        and runtime_calls[0]["candidate"] == subj
        and cand["blob"] == run_git(ready_task, "rev-parse", f"{subj}:{DOCUMENT}")
    )
    assert native_bytes(ready_task) == before


@pytest.mark.parametrize("status", ["completed", "failed", "unknown"])
def test_supplement_result_is_retained_and_same_output_never_replays(
    ready_task: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    status: str,
) -> None:
    expected, before, calls = (
        dict(build_review_context(ready_task, TASK_ID, "implementation")),
        native_bytes(ready_task),
        install_fake_runtime(monkeypatch, status=status),
    )
    capsys.readouterr()
    assert cli.main(arguments(ready_task)) == (0 if status == "completed" else 1)
    first = capsys.readouterr()
    assert json.loads(first.out) == expected and status in first.err
    rp = ready_task / "build/sdk-supplement/receipt.json"
    assert json.loads(rp.read_text(encoding="utf-8"))["status"] == status
    orig_b = rp.read_bytes()
    assert cli.main(arguments(ready_task)) == 1
    assert len(calls) == 1 and rp.read_bytes() == orig_b and native_bytes(ready_task) == before


def test_execution_exception_dispatch_recheck_and_output_failure(
    ready_task: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    expected, before = (
        dict(build_review_context(ready_task, TASK_ID, "implementation")),
        native_bytes(ready_task),
    )
    monkeypatch.setattr(
        importlib.import_module("aiflow.sdk_review"),
        "execute_review",
        lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError("PRIVATE SDK")),
    )
    capsys.readouterr()
    assert cli.main(arguments(ready_task)) == 1
    cap = capsys.readouterr()
    assert (
        json.loads(cap.out) == expected
        and cap.err
        and "PRIVATE" not in cap.err
        and str(ready_task) not in cap.err
        and native_bytes(ready_task) == before
    )

    monkeypatch.undo()
    monkeypatch.chdir(ready_task)
    monkeypatch.setattr(verification_service, "parse_verification_plan", _plan())
    calls, orig, cnt = install_fake_runtime(monkeypatch), cli.build_review_context, 0

    def changing_late(*args: Any, **kwargs: Any) -> dict[str, Any]:
        nonlocal cnt
        cnt += 1
        ctx = copy.deepcopy(dict(orig(*args, **kwargs)))
        if cnt >= 3:
            ctx["content"]["goal"] = "Changed late"
            return rehash(ctx)
        return ctx

    monkeypatch.setattr(cli, "build_review_context", changing_late)
    capsys.readouterr()
    assert cli.main(arguments(ready_task)) == 1
    cap2 = capsys.readouterr()
    assert (
        json.loads(cap2.out) == expected
        and cap2.err
        and cnt >= 3
        and calls == []
        and not (ready_task / "build").exists()
        and native_bytes(ready_task) == before
    )

    monkeypatch.undo()
    monkeypatch.chdir(ready_task)
    monkeypatch.setattr(verification_service, "parse_verification_plan", _plan())
    calls2 = install_fake_runtime(monkeypatch)
    dest = tmp_path / "native-context.json"
    dest.write_bytes(b"Prev\n")
    monkeypatch.setattr(
        cli,
        "atomic_write_json",
        lambda *_a, **_kw: (_ for _ in ()).throw(
            StorageError("unavail", code="STORAGE_WRITE_FAILED")
        ),
    )
    capsys.readouterr()
    assert cli.main(arguments(ready_task) + ["--output", str(dest)]) == 1
    cap3 = capsys.readouterr()
    assert (
        cap3.out == ""
        and cap3.err
        and dest.read_bytes() == b"Prev\n"
        and calls2 == []
        and not (ready_task / "build").exists()
        and native_bytes(ready_task) == before
    )
