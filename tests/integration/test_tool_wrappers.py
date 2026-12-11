from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from aiflow.cli import main as cli_main
from aiflow.decision_units import classification_input_digest, parse_decision_units
from aiflow.errors import ContractError
from aiflow.observation import serialize_observation
from aiflow.policy import evaluate_action_permission, load_policy_bundle
from aiflow.storage import atomic_write_json, atomic_write_yaml, read_task_json
from aiflow.task_service import load_task_record
from tests._support import run_git
from tests.e2e.scenario_support import commit_git, create_test_repo, make_ready_task, start_task_cli
from tools.hooks import pre_command, pre_commit

ROOT = Path(__file__).resolve().parents[2]


def _task(scope: list[str] | None = None) -> dict[str, object]:
    d: dict[str, object] = {
        "current_state": "IMPLEMENTING",
        "base_commit": "a" * 40,
        "subject_commit": "b" * 40,
    }
    if scope is not None:
        d["allowed_scope"] = scope
    return d


def _block(mp: pytest.MonkeyPatch, mod: object, *attrs: str) -> None:
    for a in attrs:
        mp.setattr(mod, a, lambda *_a, _a_name=a, **_k: pytest.fail(f"unexpected call: {_a_name}"))


@pytest.mark.parametrize(
    ("action", "allowed"),
    [
        ("push", False),
        ("merge", False),
        ("deploy", False),
        ("delete", False),
        ("secret_export", False),
        ("paid_external_call", False),
        ("read", True),
        ("notify", False),
    ],
)
def test_pre_command_uses_core_permission_policy(
    action: str, allowed: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    dec = evaluate_action_permission(load_policy_bundle(ROOT), action)
    monkeypatch.setattr(
        pre_command, "read_task_record_strict", lambda *_a: SimpleNamespace(task=_task())
    )
    monkeypatch.setattr(pre_command, "apply_observation", lambda *_a, **_k: None)
    passed, reasons = pre_command.check_pre_command(ROOT, action, "example", "TASK-0001")
    assert (
        dec.allowed_automatically is allowed
        and passed is allowed
        and ("ACTION_PERMISSION_DENIED" in reasons) is (not allowed)
    )


def test_pre_command_fast_rejections_and_observation_contracts(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _block(monkeypatch, pre_command, "read_task_record_strict", "apply_observation")
    assert pre_command.check_pre_command(ROOT, "read", "opaque target", "") == (True, ())
    _block(monkeypatch, pre_command, "resolve_hook_task_id")
    assert pre_command.check_pre_command(ROOT, " Notify ", "opaque target", "TASK-0001") == (
        False,
        ("ACTION_PERMISSION_DENIED",),
    )
    monkeypatch.chdir(ROOT)
    assert pre_command.main(["--action", "notify", "--target", "opaque target"]) == 2
    assert pre_command.main(["--action", "   ", "--target", "opaque target"]) == 1

    monkeypatch.undo()
    _block(monkeypatch, pre_command, "load_policy_bundle", "read_task_record_strict")
    with pytest.raises(ContractError, match="Action target is required") as err:
        pre_command.check_pre_command(ROOT, "push", "   ")
    assert err.value.code == "HOOK_TARGET_INVALID"

    monkeypatch.undo()
    monkeypatch.setattr(
        pre_command, "read_task_record_strict", lambda *_a: SimpleNamespace(task=_task())
    )
    obs: dict[str, object] = {}
    monkeypatch.setattr(
        pre_command,
        "apply_observation",
        lambda root, tid, o, *, actor: obs.update(
            calls=int(obs.get("calls", 0)) + 1,
            root=root,
            task_id=tid,
            observation=serialize_observation(o),
            actor=actor,
        ),
    )
    assert pre_command.check_pre_command(ROOT, "push", "origin/main", "TASK-0001") == (
        False,
        ("ACTION_PERMISSION_DENIED",),
    )
    assert obs["actor"] == "hook_pre_command" and obs["observation"]["kind"] == "high_risk_command"  # type: ignore[index]

    monkeypatch.setattr(
        pre_command, "apply_observation", lambda *_a, **_k: pytest.fail("invalid target")
    )
    assert (
        pre_command.main(["--action", "push", "--target", "bad target", "--task", "TASK-0001"]) == 1
    )
    monkeypatch.setattr(
        pre_command,
        "apply_observation",
        lambda *_a, **_k: (_ for _ in ()).throw(
            ContractError("observation persistence failed", code="OBSERVATION_AUDIT_FAILED")
        ),
    )
    capsys.readouterr()
    monkeypatch.chdir(ROOT)
    assert (
        pre_command.main(["--action", "push", "--target", "origin/main", "--task", "TASK-0001"])
        == 1
    )
    assert capsys.readouterr().err == "observation persistence failed\n"


def test_pre_command_denies_arbitrary_unknown_action(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _block(
        monkeypatch,
        pre_command,
        "resolve_hook_task_id",
        "read_task_record_strict",
        "apply_observation",
    )
    assert pre_command.check_pre_command(ROOT, "unknown_op", "opaque target") == (
        False,
        ("ACTION_PERMISSION_DENIED",),
    )
    monkeypatch.chdir(ROOT)
    assert pre_command.main(["--action", "unknown_op", "--target", "opaque target"]) == 2
    cap = capsys.readouterr()
    assert cap.out == "" and "ACTION_PERMISSION_DENIED" in cap.err


def test_pre_command_default_deny_skips_task_resolution_and_ledger_writes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    no_tasks_repo = create_test_repo(tmp_path / "no_tasks")
    assert not (no_tasks_repo / ".ai/tasks").exists()
    monkeypatch.chdir(no_tasks_repo)
    assert pre_command.main(["--action", "unknown_op", "--target", "opaque target"]) == 2
    cap = capsys.readouterr()
    assert cap.out == "" and "ACTION_PERMISSION_DENIED" in cap.err
    assert not (no_tasks_repo / ".ai/tasks").exists()

    ambig_repo = create_test_repo(tmp_path / "ambig_tasks")
    start_task_cli(ambig_repo, monkeypatch)
    start_task_cli(ambig_repo, monkeypatch)
    commit_git(ambig_repo, "start two")
    run_git(ambig_repo, "switch", "-c", "feature")
    with pytest.raises(ContractError, match="Exactly one active task"):
        pre_command.resolve_hook_task_id(ambig_repo, None)
    ev1 = ambig_repo / ".ai/tasks/TASK-0001/events.jsonl"
    ev2 = ambig_repo / ".ai/tasks/TASK-0002/events.jsonl"
    before = (ev1.read_bytes(), ev2.read_bytes())
    monkeypatch.chdir(ambig_repo)
    capsys.readouterr()
    assert pre_command.main(["--action", "unknown_op", "--target", "opaque target"]) == 2
    cap2 = capsys.readouterr()
    assert cap2.out == "" and "ACTION_PERMISSION_DENIED" in cap2.err
    assert (ev1.read_bytes(), ev2.read_bytes()) == before


def test_hook_resolver_uses_branch_and_worktree_tasks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = create_test_repo(tmp_path / "repository")
    start_task_cli(repo, monkeypatch)
    start_task_cli(repo, monkeypatch)
    commit_git(repo, "start two")
    run_git(repo, "switch", "-c", "feature")
    with pytest.raises(ContractError, match="Exactly one active task"):
        pre_command.resolve_hook_task_id(repo, None)
    with pytest.raises(ContractError, match="Exactly one active task"):
        pre_commit.resolve_hook_task_id(create_test_repo(tmp_path / "empty_repo"), None)
    tasks = repo / ".ai/tasks"
    (tasks / "TASK-0002/spec.md").write_text("branch cand", encoding="utf-8")
    commit_git(repo, "update 2")
    assert pre_commit.resolve_hook_task_id(repo, None) == "TASK-0002"
    (tasks / "TASK-0001/spec.md").write_text("another cand", encoding="utf-8")
    with pytest.raises(ContractError, match="Exactly one active task"):
        pre_command.resolve_hook_task_id(repo, None)
    (tasks / "TASK-0001/task.yaml").write_text("{}", encoding="utf-8")
    with pytest.raises(ContractError, match="Invalid task contract"):
        pre_commit.resolve_hook_task_id(repo, None)
    assert pre_command.main(["--action", "push", "--target", "origin/main", "--task", ""]) == 1


@pytest.mark.parametrize("hook", ["pre_commit", "pre_command"])
def test_nested_hook_with_legacy_subject_records_base_binding(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, hook: str
) -> None:
    repo = create_test_repo(tmp_path / "repository")
    start_task_cli(repo, monkeypatch)
    make_ready_task(repo, route="AUTO")
    assert cli_main(["begin", "TASK-0001", "--actor", "implementer"]) == 0
    d = repo / ".ai/tasks/TASK-0001"
    task = load_task_record(repo, "TASK-0001").task
    task["subject_commit"] = None
    atomic_write_yaml(d / "task.yaml", task)
    cls = read_task_json(repo, "TASK-0001", "classification.json")
    cls["classification_input_sha256"] = classification_input_digest(
        task, parse_decision_units(task)
    )
    atomic_write_json(d / "classification.json", cls)
    nested = repo / "outside"
    nested.mkdir()
    (nested / "change.txt").write_text("out", encoding="utf-8")
    with monkeypatch.context() as loc:
        loc.chdir(nested)
        assert (
            pre_commit.main([])
            if hook == "pre_commit"
            else pre_command.main(["--action", "push", "--target", "origin/main"])
        ) == 2
    obs = [
        e["payload"]["observation"]
        for e in load_task_record(repo, "TASK-0001").events
        if "observation" in e["payload"]
    ][-1]
    assert obs["source"] == "hook_" + hook and obs["subject_commit"] == task["base_commit"]


def test_pre_commit_checks_and_failure_propagation(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def install(passed: bool, out_of_scope: tuple[str, ...]) -> None:
        monkeypatch.setattr(pre_commit, "resolve_hook_task_id", lambda *_a: "TASK-0001")
        monkeypatch.setattr(
            pre_commit,
            "read_task_record_strict",
            lambda *_a: SimpleNamespace(task=_task(["src/**"])),
        )
        monkeypatch.setattr(
            pre_commit,
            "summarize_task",
            lambda *_a: SimpleNamespace(current_state="IMPLEMENTING", observed_head="c" * 40),
        )
        monkeypatch.setattr(
            pre_commit, "collect_changed_paths", lambda *_a, **_k: SimpleNamespace(paths=("x",))
        )
        monkeypatch.setattr(
            pre_commit,
            "assess_scope",
            lambda *_a, **_k: SimpleNamespace(passed=passed, out_of_scope=out_of_scope),
        )

    install(True, ())
    _block(monkeypatch, pre_commit, "load_policy_bundle", "apply_observation")
    assert pre_commit.check_pre_commit(ROOT, "TASK-0001") == (True, ())

    install(False, ("docs/out.md", "src/out.py"))
    monkeypatch.setattr(
        pre_commit, "load_policy_bundle", lambda *_a: SimpleNamespace(sha256="d" * 64)
    )
    obs: dict[str, object] = {}
    monkeypatch.setattr(
        pre_commit,
        "apply_observation",
        lambda r, tid, o, *, actor: obs.update(
            calls=int(obs.get("calls", 0)) + 1, observation=serialize_observation(o), actor=actor
        ),
    )
    passed, reasons = pre_commit.check_pre_commit(ROOT, "TASK-0001")
    assert not passed and "SCOPE_EXPANDED" in reasons and obs["actor"] == "hook_pre_commit"
    assert obs["observation"]["summary"] == {"paths": ["docs/out.md", "src/out.py"]}  # type: ignore[index]

    monkeypatch.setattr(
        pre_commit,
        "apply_observation",
        lambda *_a, **_k: (_ for _ in ()).throw(
            ContractError("observation persistence failed", code="OBSERVATION_AUDIT_FAILED")
        ),
    )
    capsys.readouterr()
    monkeypatch.chdir(ROOT)
    assert (
        pre_commit.main(["--task", "TASK-0001"]) == 1
        and capsys.readouterr().err == "observation persistence failed\n"
    )


@pytest.mark.parametrize("script", ("tools/hooks/pre_commit.py", "tools/hooks/pre_command.py"))
def test_wrapper_help_is_executable(script: str) -> None:
    res = subprocess.run(
        [sys.executable, script, "--help"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
        timeout=10,
    )
    assert res.returncode == 0 and "usage:" in res.stdout, res.stderr
