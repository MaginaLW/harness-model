"""Verifier-context service regression tests."""

from __future__ import annotations

import json
import os
import stat
import subprocess
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace

import pytest

from aiflow import scope as scope_mod
from aiflow.errors import ContractError, StateTransitionError, StorageError
from aiflow.verifier_service import (
    _acceptance_conditions,
    _diff_summary,
    build_verifier_context,
    canonical_json,
    context_sha256,
    current_implementer_actor,
    load_verifier_context,
    read_spec_digest,
    save_verifier_context,
    validate_verifier_actor,
    validate_verifier_context,
    validate_verifier_context_current,
)

FIXTURE = Path(__file__).resolve().parents[1] / "fixtures/contracts/valid/verifier-context.json"
TASK_FIXTURE = Path(__file__).resolve().parents[1] / "fixtures/contracts/valid/task.json"


def _context() -> dict[str, object]:
    value = json.loads(FIXTURE.read_text(encoding="utf-8"))
    assert isinstance(value, dict)
    value["context_sha256"] = context_sha256(value)
    return value


def test_canonical_json_hash_immutability_and_staleness(tmp_path: Path) -> None:
    context = _context()
    assert canonical_json(context) == canonical_json({k: context[k] for k in reversed(context)})
    validate_verifier_context(context)

    tampered = deepcopy(context)
    tampered["content"]["goal"] = "tampered"  # type: ignore[index]
    with pytest.raises(ContractError) as caught:
        validate_verifier_context(tampered)
    assert caught.value.code == "VERIFIER_CONTEXT_HASH_INVALID"

    (tmp_path / ".ai/tasks/TASK-0001").mkdir(parents=True)
    path = save_verifier_context(tmp_path, "TASK-0001", context)
    assert (
        path.name == f"{context['context_sha256']}.json"
        and load_verifier_context(tmp_path, "TASK-0001", str(context["context_sha256"])) == context
    )
    path.write_text(json.dumps(tampered), encoding="utf-8")
    with pytest.raises(ContractError) as caught:
        save_verifier_context(tmp_path, "TASK-0001", context)
    assert caught.value.code == "VERIFIER_CONTEXT_IMMUTABLE"

    current = deepcopy(context)
    validate_verifier_context_current(context, current)
    current["subject_commit"] = "3" * 40
    current["context_sha256"] = context_sha256(current)
    with pytest.raises(ContractError) as caught:
        validate_verifier_context_current(context, current)
    assert caught.value.code == "VERIFIER_CONTEXT_STALE"


def test_actor_validation_and_acceptance_conditions() -> None:
    events = (
        {"event_type": "implementation_started", "actor": " first "},
        {"event_type": "implementation_retried", "actor": " second "},
    )
    assert current_implementer_actor(events) == "second"
    for empty in ((), ({"event_type": "implementation_started", "actor": "  "},)):
        with pytest.raises(ContractError) as caught:
            current_implementer_actor(empty)
        assert caught.value.code == "VERIFIER_IMPLEMENTER_MISSING"

    for imp, ver, code in (
        (" ", "verifier", "VERIFIER_IMPLEMENTER_MISSING"),
        ("implementer", " ", "VERIFIER_ACTOR_REQUIRED"),
        ("same", " same ", "VERIFIER_ACTOR_NOT_INDEPENDENT"),
    ):
        with pytest.raises(ContractError) as caught:
            validate_verifier_actor(imp, ver)
        assert caught.value.code == code

    spec = (
        "# Task\n\n## 验收条件\n\n- first condition\n- second condition\n\n## 禁止动作\n\n- none\n"
    )
    assert _acceptance_conditions(spec, {}) == ["first condition", "second condition"]
    task = {
        "decision_units": [
            {"verification_methods": [" first method ", "", 3]},
            {"verification_methods": ["second method", "first method"]},
            "invalid-unit",
        ]
    }
    assert _acceptance_conditions("# no heading\n", task) == ["first method", "second method"]
    assert _acceptance_conditions("# no heading\n", {}) == [
        "Meet the frozen task specification acceptance conditions"
    ]


def test_diff_summary_success_and_failures(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    seen: dict[str, object] = {}

    def _fake_run(cmd: list[str], **kwargs: object) -> SimpleNamespace:
        seen["cmd"] = cmd
        seen["env"] = kwargs.get("env")
        return SimpleNamespace(
            returncode=0,
            stdout="2\t1\tsrc/text.py\x00-\t-\tassets/blob.bin\x001\t0\tdocs/中文.md\x00".encode(
                "utf-8"
            ),
        )

    monkeypatch.setattr("aiflow.verifier_service.subprocess.run", _fake_run)
    paths, summary = _diff_summary(tmp_path, "1" * 40, "2" * 40)
    assert paths == ["assets/blob.bin", "docs/中文.md", "src/text.py"] and summary == {
        "files": 3,
        "additions": 3,
        "deletions": 1,
        "binary_files": 1,
    }
    cmd = seen["cmd"]
    env = seen["env"]
    assert isinstance(cmd, list) and "-z" in cmd and "--ignore-submodules=none" in cmd
    assert cmd[-1] == "--"
    assert isinstance(env, dict)
    assert env["GIT_OPTIONAL_LOCKS"] == "0"
    assert env["GIT_NO_REPLACE_OBJECTS"] == "1"
    assert env["GIT_NO_LAZY_FETCH"] == "1"

    monkeypatch.setattr(
        "aiflow.verifier_service.subprocess.run",
        lambda *_a, **_k: SimpleNamespace(returncode=0, stdout=b""),
    )
    assert _diff_summary(tmp_path, "1" * 40, "2" * 40) == (
        [],
        {"files": 0, "additions": 0, "deletions": 0, "binary_files": 0},
    )

    for bad_base, bad_subj in (("bad", "2" * 40), ("1" * 40, "2" * 40 + "\n")):
        with pytest.raises(ContractError) as caught:
            _diff_summary(tmp_path, bad_base, bad_subj)
        assert caught.value.code == "VERIFIER_CONTEXT_DIFF_INVALID"

    for outcome, code in [
        (subprocess.TimeoutExpired(["git"], 1), "VERIFIER_CONTEXT_DIFF_TIMEOUT"),
        (OSError("git unavailable"), "VERIFIER_CONTEXT_DIFF_FAILED"),
        (SimpleNamespace(returncode=1, stdout=b""), "VERIFIER_CONTEXT_DIFF_FAILED"),
        (SimpleNamespace(returncode=0, stdout=b"\xff\x00"), "VERIFIER_CONTEXT_DIFF_INVALID"),
        (SimpleNamespace(returncode=0, stdout=b"1\t0\ta.py"), "VERIFIER_CONTEXT_DIFF_INVALID"),
        (
            SimpleNamespace(returncode=0, stdout=b"1\t0\ta.py\x00\x00"),
            "VERIFIER_CONTEXT_DIFF_INVALID",
        ),
        (
            SimpleNamespace(returncode=0, stdout=b"1\t0\tdir\\a.py\x00"),
            "VERIFIER_CONTEXT_DIFF_INVALID",
        ),
        (
            SimpleNamespace(returncode=0, stdout=b"1\t0\t../a.py\x00"),
            "VERIFIER_CONTEXT_DIFF_INVALID",
        ),
        (
            SimpleNamespace(returncode=0, stdout=b"not-a-number\t2\tfile.py\x00"),
            "VERIFIER_CONTEXT_DIFF_INVALID",
        ),
    ]:
        monkeypatch.setattr(
            "aiflow.verifier_service.subprocess.run",
            lambda *_a, o=outcome, **_k: (
                (_ for _ in ()).throw(o) if isinstance(o, BaseException) else o
            ),
        )
        with pytest.raises(ContractError) as caught:
            _diff_summary(tmp_path, "1" * 40, "2" * 40)
        assert caught.value.code == code


def test_verifier_governance_paths_hardlinks_symlinks_and_task_next(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    task_dir = tmp_path / ".ai/tasks/TASK-0001"
    task_dir.mkdir(parents=True)
    ctx = _context()
    digest = str(ctx["context_sha256"])

    # Multi-link directory (st_nlink >= 2) must be allowed for verifier-contexts
    real_lstat = os.lstat

    def _dir_multi_nlink(p: os.PathLike[str] | str) -> object:
        st = real_lstat(p)
        if Path(p).name == "verifier-contexts" and stat.S_ISDIR(st.st_mode):
            return SimpleNamespace(
                st_mode=st.st_mode,
                st_nlink=3,
                st_file_attributes=getattr(st, "st_file_attributes", 0),
                st_reparse_tag=getattr(st, "st_reparse_tag", 0),
            )
        return st

    (task_dir / "verifier-contexts").mkdir()
    monkeypatch.setattr(scope_mod.os, "lstat", _dir_multi_nlink)
    saved = save_verifier_context(tmp_path, "TASK-0001", ctx)
    assert saved.is_file()
    monkeypatch.setattr(scope_mod.os, "lstat", real_lstat)

    # Hardlinked verifier context file rejected on both load and save
    alias = tmp_path / "hardlink-ctx.json"
    os.link(saved, alias)
    for fn in (
        lambda: load_verifier_context(tmp_path, "TASK-0001", digest),
        lambda: save_verifier_context(tmp_path, "TASK-0001", ctx),
    ):
        with pytest.raises(ContractError) as caught:
            fn()
        assert caught.value.code == "VERIFIER_CONTEXT_INVALID"
    alias.unlink()

    # Invalid digest (trailing newline / traversal) rejected
    for bad_digest in (f"{digest}\n", "../escape"):
        with pytest.raises(ContractError) as caught:
            load_verifier_context(tmp_path, "TASK-0001", bad_digest)
        assert caught.value.code == "VERIFIER_CONTEXT_INVALID"

    # Hardlinked spec.md rejected by read_spec_digest with requested exc_cls & code
    spec_path = task_dir / "spec.md"
    spec_path.write_text("# Spec\n", encoding="utf-8")
    spec_alias = tmp_path / "hardlink-spec.md"
    os.link(spec_path, spec_alias)
    with pytest.raises(StorageError) as serr:
        read_spec_digest(
            tmp_path, "TASK-0001", code="VERIFIER_CONTEXT_SPEC_READ_FAILED", exc_cls=StorageError
        )
    assert serr.value.code == "VERIFIER_CONTEXT_SPEC_READ_FAILED"
    spec_alias.unlink()

    # Pending regular task.yaml.next triggers STATE_MATERIALIZATION_MISMATCH
    from aiflow.storage import atomic_write_yaml

    task_doc = json.loads(TASK_FIXTURE.read_text(encoding="utf-8"))
    atomic_write_yaml(task_dir / "task.yaml", task_doc)
    init_ev = {
        "schema_version": "1.0",
        "task_id": "TASK-0001",
        "sequence": 1,
        "from_state": "NEW",
        "to_state": "NEW",
        "event_type": "task_created",
        "actor": "tester",
        "occurred_at": task_doc["created_at"],
        "payload": {},
    }
    (task_dir / "events.jsonl").write_text(
        json.dumps(init_ev, sort_keys=True) + "\n", encoding="utf-8"
    )
    next_file = task_dir / "task.yaml.next"
    atomic_write_yaml(next_file, task_doc)
    with pytest.raises(StateTransitionError) as serr2:
        build_verifier_context(tmp_path, "TASK-0001")
    assert serr2.value.code == "STATE_MATERIALIZATION_MISMATCH"

    # Hardlinked task.yaml.next triggers SCOPE_PATH_ESCAPE before read_task_record_strict
    next_alias = tmp_path / "hardlink-next.yaml"
    os.link(next_file, next_alias)
    with pytest.raises(ContractError) as caught:
        build_verifier_context(tmp_path, "TASK-0001")
    assert caught.value.code == "SCOPE_PATH_ESCAPE"
    next_alias.unlink()
    next_file.unlink()

    # Symlink / dangling symlink on task.yaml.next, governance dir, verifier context, and spec.md
    def _fake_reparse(target_name: str):
        def _lstat(p: os.PathLike[str] | str) -> object:
            if Path(p).name == target_name:
                return SimpleNamespace(
                    st_mode=stat.S_IFLNK | 0o777,
                    st_nlink=1,
                    st_file_attributes=0,
                    st_reparse_tag=0,
                )
            return real_lstat(p)

        return _lstat

    monkeypatch.setattr(scope_mod.os, "lstat", _fake_reparse("task.yaml.next"))
    with pytest.raises(ContractError) as caught:
        build_verifier_context(tmp_path, "TASK-0001")
    assert caught.value.code == "SCOPE_PATH_ESCAPE"

    monkeypatch.setattr(scope_mod.os, "lstat", _fake_reparse("TASK-0001"))
    for fn in (
        lambda: build_verifier_context(tmp_path, "TASK-0001"),
        lambda: save_verifier_context(tmp_path, "TASK-0001", ctx),
        lambda: load_verifier_context(tmp_path, "TASK-0001", digest),
    ):
        with pytest.raises(ContractError) as caught:
            fn()
        assert caught.value.code == "SCOPE_PATH_ESCAPE"

    monkeypatch.setattr(scope_mod.os, "lstat", _fake_reparse(f"{digest}.json"))
    for fn in (
        lambda: save_verifier_context(tmp_path, "TASK-0001", ctx),
        lambda: load_verifier_context(tmp_path, "TASK-0001", digest),
    ):
        with pytest.raises(ContractError) as caught:
            fn()
        assert caught.value.code == "VERIFIER_CONTEXT_INVALID"

    monkeypatch.setattr(scope_mod.os, "lstat", _fake_reparse("spec.md"))
    with pytest.raises(ContractError) as caught:
        read_spec_digest(tmp_path, "TASK-0001", code="CUSTOM_SPEC_CODE")
    assert caught.value.code == "CUSTOM_SPEC_CODE"
