"""Segment-aware scope, change collection, and AUTO preflight tests."""

from __future__ import annotations

import os
import stat
import subprocess
from pathlib import Path
from typing import Any

import pytest

from aiflow import scope
from aiflow.errors import ContractError, StorageError
from aiflow.scope import (
    AutoPreflightFacts,
    ScopeAssessment,
    assess_auto_scope,
    assess_scope,
    collect_changed_paths,
    collect_verification_changed_paths,
    evaluate_auto_preflight,
    forbidden_action_present,
    matches_scope,
    normalize_repository_path,
    resolve_repository_path,
    validate_no_symlink_components,
    validate_task_governance_directory,
    validate_task_governance_path,
)
from tests._support import run_git
from tests.e2e.scenario_support import commit_git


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
    base = commit_git(repo, "base")
    run_git(repo, "mv", "src/old.py", "src/new.py")
    run_git(repo, "rm", "docs/deleted.md")
    subj = commit_git(repo, "rename")
    (repo / "src/tracked.py").write_text("after\n", encoding="utf-8")
    (repo / "src/untracked.py").write_text("new\n", encoding="utf-8")
    monkeypatch.setenv("GIT_OPTIONAL_LOCKS", "1")
    tr = repo / "src/new.py"
    st = tr.stat()
    os.utime(tr, ns=(st.st_atime_ns, st.st_mtime_ns + 2_000_000_000))
    idx = repo / ".git/index"
    ib, env_b = (idx.stat().st_ino, idx.stat().st_mtime_ns, idx.read_bytes()), dict(os.environ)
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


def test_git_env_sha_validation_submodules_and_strict_nul_frames(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[tuple[list[str], dict[str, Any]]] = []

    def fake_run(cmd: list[str], **kw: Any) -> subprocess.CompletedProcess[bytes]:
        calls.append((cmd, kw))
        return subprocess.CompletedProcess(cmd, 0, b"", b"")

    monkeypatch.setattr(scope.subprocess, "run", fake_run)
    collect_verification_changed_paths(
        tmp_path, base_commit="a" * 40, subject_commit="b" * 40, head_commit="c" * 40
    )
    assert len(calls) == 3
    for cmd, kw in calls:
        assert "--ignore-submodules=none" in cmd
        assert kw["env"]["GIT_OPTIONAL_LOCKS"] == "0"
        assert kw["env"]["GIT_NO_REPLACE_OBJECTS"] == "1"
        assert kw["env"]["GIT_NO_LAZY_FETCH"] == "1"
    assert calls[0][0][-1] == "--" and calls[1][0][-1] == "--"

    for bad_args in (
        {"base_commit": "bad", "subject_commit": "b" * 40},
        {"base_commit": "a" * 40, "subject_commit": "B" * 40},
        {"base_commit": "a" * 40, "subject_commit": "b" * 40, "head_commit": "c" * 39},
    ):
        with pytest.raises(StorageError) as err:
            collect_verification_changed_paths(tmp_path, **bad_args)  # type: ignore[arg-type]
        assert err.value.code == "SCOPE_GIT_INVALID_COMMIT"

    assert scope._parse_nul_entries(b"", is_status=False) == set()
    for raw, is_st in (
        (b"M\0src/a.py", False),
        (b"M\0\0", False),
        (b"M\0src\\a.py\0", False),
        (b"R100\0src\\old.py\0src/new.py\0", False),
        (b"R100\0src/old.py\0src\\new.py\0", False),
        (b"M\0../esc.py\0", False),
        (b" M src\\a.py\0", True),
        (b" M src/a.py", True),
        (b"\0 M src/a.py\0", True),
    ):
        with pytest.raises(StorageError) as perr:
            scope._parse_nul_entries(raw, is_status=is_st)
        assert perr.value.code == "SCOPE_GIT_OUTPUT_INVALID"


def test_resolve_repository_path_missing_suffix_unsafe_and_auto_cache_patterns(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "repo"
    (root / "src").mkdir(parents=True)
    assert resolve_repository_path(root, "src/deleted.py") == (root / "src/deleted.py").resolve()
    assert (
        resolve_repository_path(root, "removed_dir/old.py")
        == (root / "removed_dir/old.py").resolve()
    )

    auto_strict = assess_auto_scope(
        [".pytest_cache/v/x", "src/a.py"],
        ["src/**"],
        [["src/**"]],
        task_id="TASK-0001",
        cache_patterns=(),
    )
    assert auto_strict.ignored == () and auto_strict.out_of_scope == (".pytest_cache/v/x",)

    real_lstat = scope.os.lstat
    monkeypatch.setattr(
        scope.os,
        "lstat",
        lambda p: (
            (_ for _ in ()).throw(PermissionError("denied"))
            if Path(p).name == "denied.py"
            else real_lstat(p)
        ),
    )
    with pytest.raises(ContractError) as err:
        resolve_repository_path(root, "src/denied.py")
    assert err.value.code == "SCOPE_PATH_ESCAPE"
    assessed = assess_scope(
        ["src/denied.py", "src/ok.py"], ["src/**"], task_id="TASK-0001", repository_root=root
    )
    assert assessed.unsafe_paths == ("src/denied.py",) and assessed.out_of_scope == (
        "src/denied.py",
    )
    auto_unsafe = assess_auto_scope(
        ["src/denied.py"],
        ["src/**"],
        [["src/**"]],
        task_id="TASK-0001",
        repository_root=root,
    )
    assert auto_unsafe.unsafe_paths == ("src/denied.py",)
    monkeypatch.undo()

    monkeypatch.setattr(
        scope.os,
        "lstat",
        lambda p: (
            (_ for _ in ()).throw(RuntimeError("symlink loop"))
            if Path(p).name == "loop.py"
            else real_lstat(p)
        ),
    )
    with pytest.raises(ContractError) as rerr:
        resolve_repository_path(root, "src/loop.py")
    assert rerr.value.code == "SCOPE_PATH_ESCAPE"
    monkeypatch.undo()

    # RF-010: Windows junction (FILE_ATTRIBUTE_REPARSE_POINT with S_IFDIR, no symlink bit)
    # plus missing child must be rejected with SCOPE_PATH_ESCAPE.
    junction_dir = root / "junction_dir"
    junction_dir.mkdir()

    class _FakeJunctionStat:
        st_mode = stat.S_IFDIR | 0o755
        st_nlink = 1
        st_file_attributes = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)

    monkeypatch.setattr(
        scope.os,
        "lstat",
        lambda p: _FakeJunctionStat() if Path(p) == junction_dir else real_lstat(p),
    )
    with pytest.raises(ContractError) as jerr:
        resolve_repository_path(root, "junction_dir/missing_child.txt")
    assert jerr.value.code == "SCOPE_PATH_ESCAPE"
    res_junc = assess_scope(
        ["junction_dir/missing_child.txt"], ["**"], task_id="TASK-0001", repository_root=root
    )
    assert res_junc.unsafe_paths == ("junction_dir/missing_child.txt",)
    monkeypatch.undo()

    outside = tmp_path / "outside"
    outside.mkdir()
    try:
        (root / "dangling").symlink_to(outside / "missing.txt")
        (root / "dirlink").symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("symlink creation unavailable")
    for p in ("dangling", "dirlink/missing_child.txt"):
        with pytest.raises(ContractError) as serr:
            resolve_repository_path(root, p)
        assert serr.value.code == "SCOPE_PATH_ESCAPE"
    res_sym = assess_scope(
        ["dirlink/missing_child.txt"], ["**"], task_id="TASK-0001", repository_root=root
    )
    assert res_sym.unsafe_paths == ("dirlink/missing_child.txt",)


def test_governance_path_validation_segments_links_and_directories(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    validate_task_governance_directory(root, "TASK-0001")
    missing_path = validate_task_governance_path(
        root, "TASK-0001", "reviews", "REV-0001-r0001.json"
    )
    assert missing_path == (root / ".ai/tasks/TASK-0001/reviews/REV-0001-r0001.json").resolve()

    with pytest.raises(ContractError) as merr:
        validate_task_governance_path(root, "TASK-0001", "spec.md", allow_missing=False)
    assert merr.value.code == "SCOPE_PATH_ESCAPE"

    tdir = root / ".ai/tasks/TASK-0001"
    (tdir / "reviews").mkdir(parents=True)
    spec_file = tdir / "spec.md"
    spec_file.write_text("# spec\n", encoding="utf-8")
    assert (
        validate_task_governance_path(
            root, "TASK-0001", "spec.md", allow_missing=False, require_single_link=True
        )
        == spec_file.resolve()
    )

    # Directory with st_nlink >= 2 (e.g. subdirectories) must NOT be rejected.
    (tdir / "reviews/sub").mkdir()
    real_lstat = scope.os.lstat
    dir_stat = real_lstat(tdir / "reviews")

    class _FakeDirStat:
        st_mode = stat.S_IFDIR | 0o755
        st_nlink = 4
        st_file_attributes = getattr(dir_stat, "st_file_attributes", 0)

    monkeypatch.setattr(
        scope.os,
        "lstat",
        lambda p: _FakeDirStat() if Path(p) == (tdir / "reviews") else real_lstat(p),
    )
    assert (
        validate_task_governance_path(
            root,
            "TASK-0001",
            "reviews",
            allow_missing=False,
            expect_dir=True,
            require_single_link=True,
        )
        == (tdir / "reviews").resolve()
    )
    validate_no_symlink_components(
        tdir / "reviews", stop_at=root.resolve(), require_single_link=True
    )
    monkeypatch.undo()

    # Hard-linked regular file must be rejected when require_single_link=True.
    alias = tmp_path / "hardlink-spec.md"
    os.link(spec_file, alias)
    with pytest.raises(ContractError) as herr:
        validate_task_governance_path(
            root, "TASK-0001", "spec.md", allow_missing=False, require_single_link=True
        )
    assert herr.value.code == "SCOPE_PATH_ESCAPE"
    with pytest.raises(ContractError) as herr2:
        validate_no_symlink_components(spec_file, stop_at=root.resolve(), require_single_link=True)
    assert herr2.value.code == "SCOPE_PATH_ESCAPE"
    alias.unlink()

    # Segment rejections: empty, dot, parent, slashes, NUL, control chars, drive-relative, ADS.
    for bad_seg in ("", ".", "..", "a/b", "a\\b", "a\0b", "a\nb", "C:evil"):
        with pytest.raises(ContractError) as serr:
            validate_task_governance_path(root, "TASK-0001", bad_seg, code="CUSTOM_CODE")
        assert serr.value.code == "CUSTOM_CODE"

    with pytest.raises(ContractError) as empty_err:
        validate_task_governance_path(root, "TASK-0001")
    assert empty_err.value.code == "SCOPE_PATH_ESCAPE"

    monkeypatch.setattr(scope.os, "name", "nt")
    with pytest.raises(ContractError) as ads_err:
        validate_task_governance_path(root, "TASK-0001", "name:stream.txt")
    assert ads_err.value.code == "SCOPE_PATH_ESCAPE"
    monkeypatch.setattr(scope.os, "name", "posix")
    assert (
        validate_task_governance_path(root, "TASK-0001", "name:part.txt")
        == (tdir / "name:part.txt").resolve()
    )
    monkeypatch.undo()

    # Non-directory governance file or wrong leaf type rejected.
    with pytest.raises(ContractError) as derr:
        validate_task_governance_path(root, "TASK-0001", "spec.md", expect_dir=True)
    assert derr.value.code == "SCOPE_PATH_ESCAPE"
    with pytest.raises(ContractError) as ferr:
        validate_task_governance_path(root, "TASK-0001", "reviews", expect_dir=False)
    assert ferr.value.code == "SCOPE_PATH_ESCAPE"
    with pytest.raises(ContractError) as miss_leaf:
        validate_no_symlink_components(
            tdir / "missing.json", stop_at=root.resolve(), allow_missing_leaf=False
        )
    assert miss_leaf.value.code == "SCOPE_PATH_ESCAPE"
    validate_no_symlink_components(
        tdir / "missing_dir" / "missing.json", stop_at=root.resolve(), allow_missing_leaf=True
    )

    # RF-009: 5,000-digit TASK- ID triggers int-str limit ValueError -> SCOPE_PATH_ESCAPE
    with pytest.raises(ContractError) as big_err:
        validate_task_governance_directory(root, "TASK-" + "9" * 5000)
    assert big_err.value.code == "SCOPE_PATH_ESCAPE"
