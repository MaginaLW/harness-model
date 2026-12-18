"""End-to-end Git boundary checks for provisional and final verification snapshots."""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from aiflow import review_service, scope, verifier_service
from aiflow.errors import ContractError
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


def test_provisional_scope_branch_base_and_symlink_rejections(tmp_path: Path) -> None:
    root, base = _repo(tmp_path)
    (root / "src/module.py").write_text("dirty\n", encoding="utf-8")
    assert _eval(root, base, mode="provisional").reason_codes == ("VERIFY_PROVISIONAL_NOT_GATE",)
    assert _eval(root, base).reason_codes == ("VERIFY_WORKTREE_DIRTY",)
    run_git(root, "checkout", "--", "src/module.py")

    run_git(root, "mv", "src/module.py", "docs/module.py")
    _commit(root, "rename outside scope")
    renamed = _eval(root, base)
    assert (
        not renamed.gate_eligible
        and "VERIFY_SCOPE_EXCEEDED" in renamed.reason_codes
        and renamed.committed_scope.out_of_scope == ("docs/module.py",)
    )

    (root / ".ai/tasks/TASK-0002").mkdir(parents=True)
    (root / ".ai/tasks/TASK-0002/events.jsonl").write_text("{}\n", encoding="utf-8")
    assert _eval(root, base).worktree_scope.out_of_scope == (".ai/tasks/TASK-0002/events.jsonl",)

    run_git(root, "switch", "-c", "other")
    assert "VERIFY_BRANCH_CHANGED" in _eval(root, base).reason_codes

    run_git(root, "checkout", "--orphan", "unrelated")
    run_git(root, "rm", "-rf", ".")
    (root / ".ai").mkdir(exist_ok=True)
    (root / ".ai/repository-id").write_text(f"{REPOSITORY_ID}\n", encoding="utf-8")
    (root / "src").mkdir(exist_ok=True)
    (root / "src/module.py").write_text("unrelated\n", encoding="utf-8")
    _commit(root, "unrelated")
    orphan = _eval(root, base)
    assert {"VERIFY_BASE_UNREACHABLE", "VERIFY_SUBJECT_UNREACHABLE"} <= set(orphan.reason_codes)

    sroot, sbase = _repo(tmp_path / "symlink")
    outside = tmp_path / "outside"
    outside.mkdir()
    try:
        (sroot / ".ai/tasks").mkdir()
        (sroot / f".ai/tasks/{TASK_ID}").symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("symlink creation unavailable")
    for mode in ("final", "provisional"):
        with pytest.raises(ContractError) as caught:
            _eval(sroot, sbase, mode=mode)
        assert caught.value.code == "SCOPE_PATH_ESCAPE"


def test_verification_git_hardening_objects_flags_submodules_replace_and_symlinks(
    tmp_path: Path,
) -> None:
    root, base = _repo(tmp_path / "hardening")
    (root / "src/module.py").write_text("value = 2\n", encoding="utf-8")
    head = _commit(root, "in-scope change")
    run_git(root, "-c", "user.name=T", "-c", "user.email=t@e.i", "tag", "-a", "v1", "-m", "t", head)
    tag_sha = run_git(root, "rev-parse", "v1")
    tree_sha = run_git(root, "rev-parse", f"{head}^{{tree}}")
    blob_sha = run_git(root, "rev-parse", f"{head}:src/module.py")
    missing_sha = "0" * 40

    # Missing & wrong-type objects produce explicit reason codes without SCOPE_GIT_UNAVAILABLE
    miss_base = _eval(root, missing_sha, subject=head)
    assert not miss_base.gate_eligible and "VERIFY_BASE_MISSING" in miss_base.reason_codes
    assert "VERIFY_SUBJECT_MISSING" not in miss_base.reason_codes

    miss_subj = _eval(root, base, subject=missing_sha)
    assert not miss_subj.gate_eligible and "VERIFY_SUBJECT_MISSING" in miss_subj.reason_codes

    for obj_sha in (tag_sha, tree_sha, blob_sha):
        bad_base = _eval(root, obj_sha, subject=head)
        assert not bad_base.gate_eligible and "VERIFY_BASE_NOT_COMMIT" in bad_base.reason_codes
        bad_subj = _eval(root, base, subject=obj_sha)
        assert not bad_subj.gate_eligible and "VERIFY_SUBJECT_NOT_COMMIT" in bad_subj.reason_codes

    # assume-unchanged and skip-worktree -> VERIFY_INDEX_UNVERIFIABLE in both final & provisional
    run_git(root, "update-index", "--assume-unchanged", "src/module.py")
    for mode in ("final", "provisional"):
        res = _eval(root, base, subject=head, mode=mode)
        assert not res.gate_eligible and "VERIFY_INDEX_UNVERIFIABLE" in res.reason_codes
    run_git(root, "update-index", "--no-assume-unchanged", "src/module.py")
    run_git(root, "update-index", "--skip-worktree", "docs/outside.md")
    for mode in ("final", "provisional"):
        res = _eval(root, base, subject=head, mode=mode)
        assert not res.gate_eligible and "VERIFY_INDEX_UNVERIFIABLE" in res.reason_codes
    run_git(root, "update-index", "--no-skip-worktree", "docs/outside.md")

    # git replace does not hide out-of-scope edits (GIT_NO_REPLACE_OBJECTS=1)
    rrep, rep_base = _repo(tmp_path / "replace_test")
    (rrep / "docs/outside.md").write_text("sneaky\n", encoding="utf-8")
    (rrep / "src/café.py").write_text("value = 3\n", encoding="utf-8")
    real_head = _commit(rrep, "outside and non-ascii edit")
    run_git(rrep, "replace", real_head, rep_base)
    rep_res = _eval(rrep, rep_base, subject=real_head)
    assert not rep_res.gate_eligible and "VERIFY_SCOPE_EXCEEDED" in rep_res.reason_codes
    assert rep_res.committed_scope.out_of_scope == ("docs/outside.md",)

    # RF-004: 3-way path agreement across scope, review_service, and verifier_service
    # for non-ASCII filenames and git replace refs
    expected_rep_paths = ("docs/outside.md", "src/café.py")
    scope_rep = scope.collect_verification_changed_paths(
        rrep, base_commit=rep_base, subject_commit=real_head, head_commit=real_head
    ).committed
    review_rep = tuple(
        review_service._committed_diff_summary(rrep, rep_base, real_head)["changed_paths"]
    )
    verifier_rep = tuple(verifier_service._diff_summary(rrep, rep_base, real_head)[0])
    assert scope_rep == expected_rep_paths
    assert review_rep == expected_rep_paths
    assert verifier_rep == expected_rep_paths

    # ignore=all submodule dirty is still detected, and committed gitlink changes agree 3-way
    rsub, _ = _repo(tmp_path / "sub_parent")
    rmod, _ = _repo(tmp_path / "sub_child")
    run_git(rsub, "-c", "protocol.file.allow=always", "submodule", "add", str(rmod), "module")
    sub_base = _commit(rsub, "add submodule")
    run_git(rsub, "config", "submodule.module.ignore", "all")
    (rsub / "module/src/module.py").write_text("dirty sub\n", encoding="utf-8")
    sub_res = _eval(rsub, sub_base, subject=sub_base)
    assert not sub_res.gate_eligible and "VERIFY_WORKTREE_DIRTY" in sub_res.reason_codes
    assert "module" in sub_res.worktree_scope.out_of_scope
    _commit(rsub / "module", "advance submodule")
    sub_after = _commit(rsub, "update gitlink under ignore=all")
    scope_sub = scope.collect_verification_changed_paths(
        rsub, base_commit=sub_base, subject_commit=sub_after, head_commit=sub_after
    ).committed
    review_sub = tuple(
        review_service._committed_diff_summary(rsub, sub_base, sub_after)["changed_paths"]
    )
    verifier_sub = tuple(verifier_service._diff_summary(rsub, sub_base, sub_after)[0])
    assert scope_sub == ("module",)
    assert review_sub == ("module",)
    assert verifier_sub == ("module",)

    # provisional mode business symlink -> VERIFY_UNSAFE_PATH
    rsym, sym_base = _repo(tmp_path / "biz_sym")
    try:
        (rsym / "src/link.py").symlink_to("module.py")
    except OSError:
        pass
    else:
        for mode in ("final", "provisional"):
            sym_res = _eval(rsym, sym_base, subject=sym_base, mode=mode)
            assert not sym_res.gate_eligible and "VERIFY_UNSAFE_PATH" in sym_res.reason_codes

    # symlinked .ai directory rejected with SCOPE_PATH_ESCAPE before reading .ai/repository-id
    rai, ai_base = _repo(tmp_path / "ai_sym")
    outside_ai = tmp_path / "outside_ai"
    outside_ai.mkdir()
    (outside_ai / "repository-id").write_text(f"{REPOSITORY_ID}\n", encoding="utf-8")
    shutil.rmtree(rai / ".ai")
    try:
        (rai / ".ai").symlink_to(outside_ai, target_is_directory=True)
    except OSError:
        pass
    else:
        for mode in ("final", "provisional"):
            with pytest.raises(ContractError) as caught:
                _eval(rai, ai_base, subject=ai_base, mode=mode)
            assert caught.value.code == "SCOPE_PATH_ESCAPE"
