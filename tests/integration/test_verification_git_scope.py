"""End-to-end Git boundary checks for provisional and final verification snapshots."""

from __future__ import annotations

from pathlib import Path

import pytest

from aiflow.git_context import VerificationGitBinding, evaluate_verification_git_context
from tests._support import run_git

REPOSITORY_ID = "123e4567-e89b-42d3-a456-426614174000"
TASK_ID = "TASK-0001"


def _commit(repo: Path, message: str) -> str:
    run_git(repo, "add", ".")
    run_git(
        repo,
        "-c",
        "user.name=AI Flow Tests",
        "-c",
        "user.email=aiflow@example.invalid",
        "commit",
        "-m",
        message,
    )
    return run_git(repo, "rev-parse", "HEAD")


def _repo(tmp_path: Path) -> tuple[Path, str]:
    root = tmp_path / "repository"
    (root / ".ai").mkdir(parents=True)
    run_git(root, "init", "-b", "main")
    (root / ".ai/repository-id").write_text(f"{REPOSITORY_ID}\n", encoding="utf-8")
    (root / "src").mkdir()
    (root / "src/module.py").write_text("value = 1\n", encoding="utf-8")
    (root / "docs").mkdir()
    (root / "docs/outside.md").write_text("outside\n", encoding="utf-8")
    return root, _commit(root, "base")


def _eval(root: Path, base: str, *, subject: str | None = None, mode: str = "final"):
    return evaluate_verification_git_context(
        root,
        task_id=TASK_ID,
        allowed_scope=("src/**",),
        binding=VerificationGitBinding(REPOSITORY_ID, "main", base, subject or base),
        mode=mode,  # type: ignore[arg-type]
    )


def test_clean_final_syncs_head_and_governance_attestation_keeps_subject(tmp_path: Path) -> None:
    root, base = _repo(tmp_path)
    (root / "src/module.py").write_text("value = 2\n", encoding="utf-8")
    subject = _commit(root, "scoped change")

    res = _eval(root, base)
    assert (
        res.gate_eligible is True
        and res.subject_commit == subject
        and res.attestation_head == subject
    )
    assert res.subject_sync_event == {
        "event_type": "subject_commit_synchronized",
        "old_subject_commit": base,
        "new_subject_commit": subject,
        "base_commit": base,
        "repository_id": REPOSITORY_ID,
        "branch": "main",
        "observed_head": subject,
        "mode": "final",
    }

    (root / f".ai/tasks/{TASK_ID}").mkdir(parents=True)
    (root / f".ai/tasks/{TASK_ID}/evidence.json").write_text("{}\n", encoding="utf-8")
    att_head = _commit(root, "task evidence")
    att = _eval(root, base, subject=subject)
    assert (
        att.gate_eligible is True
        and att.subject_commit == subject
        and att.attestation_head == att_head
        and att.attestation_scope.passed is True
        and att.subject_sync_event is None
    )


def test_provisional_never_gates_while_final_rejects_business_worktree(tmp_path: Path) -> None:
    root, base = _repo(tmp_path)
    (root / "src/module.py").write_text("dirty\n", encoding="utf-8")
    prov, final = _eval(root, base, mode="provisional"), _eval(root, base)
    assert prov.gate_eligible is False and prov.reason_codes == ("VERIFY_PROVISIONAL_NOT_GATE",)
    assert final.gate_eligible is False and final.reason_codes == ("VERIFY_WORKTREE_DIRTY",)


def test_final_rejects_rename_delete_and_other_task_governance(tmp_path: Path) -> None:
    root, base = _repo(tmp_path)
    run_git(root, "mv", "src/module.py", "docs/module.py")
    _commit(root, "rename outside scope")
    renamed = _eval(root, base)
    assert not renamed.gate_eligible and "VERIFY_SCOPE_EXCEEDED" in renamed.reason_codes
    assert renamed.committed_scope.out_of_scope == ("docs/module.py",)
    assert renamed.committed_scope.allowed == ("src/module.py",)

    run_git(root, "rm", "docs/outside.md")
    _commit(root, "delete outside scope")
    deleted = _eval(root, base)
    assert "VERIFY_SCOPE_EXCEEDED" in deleted.reason_codes
    assert deleted.committed_scope.out_of_scope == ("docs/module.py", "docs/outside.md")

    (root / ".ai/tasks/TASK-0002").mkdir(parents=True)
    (root / ".ai/tasks/TASK-0002/events.jsonl").write_text("{}\n", encoding="utf-8")
    gov = _eval(root, base)
    assert not gov.gate_eligible
    assert gov.worktree_scope.out_of_scope == (".ai/tasks/TASK-0002/events.jsonl",)


def test_final_rejects_branch_base_and_symlink_escape(tmp_path: Path) -> None:
    root, base = _repo(tmp_path)
    run_git(root, "switch", "-c", "other")
    assert "VERIFY_BRANCH_CHANGED" in _eval(root, base).reason_codes

    run_git(root, "checkout", "--orphan", "unrelated")
    run_git(root, "rm", "-rf", ".")
    (root / ".ai").mkdir(exist_ok=True)
    (root / ".ai/repository-id").write_text(f"{REPOSITORY_ID}\n", encoding="utf-8")
    (root / "src").mkdir()
    (root / "src/module.py").write_text("unrelated\n", encoding="utf-8")
    _commit(root, "unrelated")
    assert "VERIFY_BASE_UNREACHABLE" in _eval(root, base).reason_codes

    sroot, sbase = _repo(tmp_path / "symlink")
    outside = tmp_path / "outside"
    outside.mkdir()
    try:
        (sroot / ".ai/tasks").mkdir()
        (sroot / f".ai/tasks/{TASK_ID}").symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("symlink creation unavailable")
    esc = _eval(sroot, sbase)
    assert not esc.gate_eligible and esc.worktree_scope.out_of_scope == (f".ai/tasks/{TASK_ID}",)
