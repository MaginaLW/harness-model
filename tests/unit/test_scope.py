"""Segment-aware scope, change collection, and AUTO preflight tests."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from aiflow import scope
from aiflow.errors import ContractError
from aiflow.scope import (
    AutoPreflightFacts,
    ScopeAssessment,
    assess_auto_scope,
    assess_scope,
    collect_changed_paths,
    evaluate_auto_preflight,
    forbidden_action_present,
    matches_scope,
    normalize_repository_path,
    resolve_repository_path,
)
from tests._support import run_git


@pytest.mark.parametrize("path", ["/absolute/file", "C:\\absolute\\file", "src/../secret.py"])
def test_normalization_rejects_absolute_and_parent_paths(path: str) -> None:
    with pytest.raises(ContractError):
        normalize_repository_path(path)


def test_matching_forbidden_and_scope_assessments(tmp_path: Path) -> None:
    assert matches_scope("src/module.py", "src/*") and not matches_scope(
        "src/nested/module.py", "src/*"
    )
    assert matches_scope("src/nested/module.py", "src/**") and not matches_scope(
        "srcevil/module.py", "src/**"
    )
    assert forbidden_action_present(["Deploy"], [" deploy "]) and not forbidden_action_present(
        ["Deploy"], ["notify"]
    )

    res = assess_scope(
        ["src/module.py", ".ai/tasks/TASK-0001/events.jsonl", ".ai/tasks/TASK-0002/task.yaml"],
        ["src/**"],
        task_id="TASK-0001",
    )
    assert (res.allowed, res.out_of_scope) == (
        (".ai/tasks/TASK-0001/events.jsonl", "src/module.py"),
        (".ai/tasks/TASK-0002/task.yaml",),
    )

    exc = assess_scope(
        [".pytest_cache/v/cache/nodeids", "src/module.py", "tmp/cache.txt"],
        ["src/**"],
        task_id="TASK-0001",
    )
    assert (exc.ignored, exc.out_of_scope) == (
        (".pytest_cache/v/cache/nodeids",),
        ("tmp/cache.txt",),
    )

    auto = assess_auto_scope(
        ["src/a.py", "docs/a.md", "SRC/wrong.py", "tests/outside.py"],
        ["src/**", "docs/**", "tests/**"],
        [["src/**"], ["docs/**"]],
        task_id="TASK-0001",
    )
    assert (auto.allowed, auto.out_of_scope) == (
        ("docs/a.md", "src/a.py"),
        ("SRC/wrong.py", "tests/outside.py"),
    )

    root, out = tmp_path / "repository", tmp_path / "outside"
    root.mkdir()
    out.mkdir()
    try:
        (root / "link").symlink_to(out, target_is_directory=True)
    except OSError:
        pytest.skip("symlink creation unavailable")
    with pytest.raises(ContractError) as err:
        resolve_repository_path(root, "link/secret.txt")
    assert err.value.code == "SCOPE_PATH_ESCAPE"


def test_change_collection_and_rename_preservation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    resps = [
        b"M\0src/committed.py\0R100\0src/renamed-old.py\0src/renamed-new.py\0",
        b"M\0.ai/tasks/TASK-0001/approvals.json\0",
        b" M src/tracked.py\0?? src/untracked.py\0R  src/new.py\0src/old.py\0",
    ]
    with monkeypatch.context() as mp:
        mp.setattr(scope, "_run_git", lambda _r, _a: resps.pop(0))
        ch = collect_changed_paths(
            tmp_path, base_commit="a" * 40, subject_commit="b" * 40, head_commit="c" * 40
        )
        assert ch.paths == (
            ".ai/tasks/TASK-0001/approvals.json",
            "src/committed.py",
            "src/new.py",
            "src/old.py",
            "src/renamed-new.py",
            "src/renamed-old.py",
            "src/tracked.py",
            "src/untracked.py",
        )

    repo = tmp_path / "repo"
    repo.mkdir()
    run_git(repo, "init", "-b", "main")
    (repo / "src").mkdir()
    (repo / "docs").mkdir()
    (repo / "src/old.py").write_text("content\n", encoding="utf-8")
    (repo / "docs/deleted.md").write_text("delete\n", encoding="utf-8")
    (repo / "src/tracked.py").write_text("before\n", encoding="utf-8")
    run_git(repo, "add", ".")
    run_git(
        repo,
        "-c",
        "user.name=AI Flow Tests",
        "-c",
        "user.email=aiflow@example.invalid",
        "commit",
        "-m",
        "base",
    )
    base = run_git(repo, "rev-parse", "HEAD")
    run_git(repo, "mv", "src/old.py", "src/new.py")
    run_git(repo, "rm", "docs/deleted.md")
    run_git(
        repo,
        "-c",
        "user.name=AI Flow Tests",
        "-c",
        "user.email=aiflow@example.invalid",
        "commit",
        "-am",
        "rename",
    )
    subj = run_git(repo, "rev-parse", "HEAD")
    (repo / "src/tracked.py").write_text("after\n", encoding="utf-8")
    (repo / "src/untracked.py").write_text("new\n", encoding="utf-8")
    monkeypatch.setenv("GIT_OPTIONAL_LOCKS", "1")
    tr = repo / "src/new.py"
    st = tr.stat()
    os.utime(tr, ns=(st.st_atime_ns, st.st_mtime_ns + 2_000_000_000))
    idx = repo / ".git/index"
    ib = (idx.stat().st_ino, idx.stat().st_mtime_ns, idx.read_bytes())
    env_b = dict(os.environ)

    ch2 = collect_changed_paths(repo, base_commit=base, subject_commit=subj, head_commit=subj)
    assert ch2.paths == (
        "docs/deleted.md",
        "src/new.py",
        "src/old.py",
        "src/tracked.py",
        "src/untracked.py",
    )
    assert (idx.stat().st_ino, idx.stat().st_mtime_ns, idx.read_bytes()) == ib and dict(
        os.environ
    ) == env_b


def test_auto_preflight_requires_all_guardrails_in_safety_order() -> None:
    res = evaluate_auto_preflight(
        AutoPreflightFacts(
            ("AUTO", "REVIEW"), False, True, True, ScopeAssessment((), ("outside.txt",), ()), False
        )
    )
    assert res.failure_codes == (
        "AUTO_FORBIDDEN_ACTION",
        "AUTO_SCOPE_EXCEEDED",
        "AUTO_ROUTE_REQUIRED",
        "AUTO_SPEC_NOT_FROZEN",
        "AUTO_APPROVAL_REQUIRED",
        "AUTO_VERIFICATION_INCOMPLETE",
    )
