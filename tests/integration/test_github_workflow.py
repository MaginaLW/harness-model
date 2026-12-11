from __future__ import annotations

import shutil
import subprocess
from collections.abc import Iterator
from pathlib import Path

import pytest
import yaml

from aiflow.gate import GateFacts, evaluate_gate_facts
from tests._support import run_git, seed_tree_sha256
from tools.ci.resolve_task import (
    _bootstrap_active,
    _git_path_statuses,
    classify_pr,
    main,
    resolve_task_id,
)

ROOT = Path(__file__).resolve().parents[2]
WORKFLOW = ROOT / ".github/workflows/ai-quality-gate.yml"
_SEED_BASE: Path | None = None
_REPO_SEED: tuple[Path, str, str] | None = None
_ACTIVE = "mode: bootstrap_auto\nstatus: active\n"


def _attach(root: Path, src: str, head: str) -> None:
    if not src:
        raise ValueError("PR source branch must be nonempty")
    run_git(root, "check-ref-format", "--branch", src)
    if run_git(root, "rev-parse", "HEAD") != head:
        raise ValueError("checkout HEAD does not match event head")
    run_git(root, "switch", "--force-create", src, head)
    if run_git(root, "symbolic-ref", "--quiet", "--short", "HEAD") != src:
        raise ValueError("attached branch does not match PR source branch")
    if run_git(root, "rev-parse", "HEAD") != head:
        raise ValueError("attached branch changed event head")


@pytest.fixture(scope="module", autouse=True)
def _seed_guard(tmp_path_factory: pytest.TempPathFactory) -> Iterator[None]:
    global _SEED_BASE, _REPO_SEED
    _SEED_BASE, _REPO_SEED = tmp_path_factory.mktemp("github-workflow-seeds"), None
    try:
        yield
        if _REPO_SEED is not None:
            assert seed_tree_sha256(_REPO_SEED[0]) == _REPO_SEED[2]
    finally:
        _REPO_SEED = _SEED_BASE = None


def _commit(root: Path, msg: str, *, empty: bool = False) -> str:
    run_git(root, "add", "-A")
    run_git(root, "commit", *(["--allow-empty"] if empty else []), "-m", msg)
    return run_git(root, "rev-parse", "HEAD")


def _repo(tmp_path: Path) -> tuple[Path, str]:
    global _REPO_SEED
    if _REPO_SEED is None:
        assert _SEED_BASE is not None
        sr = _SEED_BASE / "checkout"
        sr.mkdir(parents=True)
        run_git(sr, "init")
        run_git(sr, "config", "user.email", "ci@example.invalid")
        run_git(sr, "config", "user.name", "CI")
        (sr / ".ai").mkdir()
        (sr / ".ai/repository-id").write_text("repo-stable\n", encoding="utf-8")
        _REPO_SEED = (sr, _commit(sr, "base"), seed_tree_sha256(sr))
    root = tmp_path / "checkout"
    shutil.copytree(_REPO_SEED[0], root, copy_function=shutil.copyfile)
    return root, _REPO_SEED[1]


def test_workflow_contract_steps_and_outputs() -> None:
    text = WORKFLOW.read_text(encoding="utf-8")
    wf = yaml.load(text, Loader=yaml.BaseLoader)
    assert wf["permissions"] == {"contents": "read"} and "pull_request_target" not in text
    assert wf["on"]["pull_request"]["types"] == [
        "opened",
        "synchronize",
        "reopened",
        "ready_for_review",
    ]
    for tok in (
        "cancel-in-progress: true",
        "timeout-minutes: 90",
        "fetch-depth: 0",
        "uv lock --check",
        "retention-days: 14",
    ):
        assert tok in text
    steps = wf["jobs"]["ai-quality-gate"]["steps"]
    by_name = {s.get("name"): s for s in steps}
    names = [s.get("name") for s in steps]
    att_env = {
        "PR_HEAD_REF": "${{ github.head_ref }}",
        "PR_HEAD_SHA": "${{ github.event.pull_request.head.sha }}",
    }
    att_idx = next(i for i, s in enumerate(steps) if s.get("env") == att_env)
    assert names.index("Resolve PR governance") < att_idx < names.index("Verify and Gate")
    att = steps[att_idx]
    tid_cond = "steps.governance.outputs.task_id != ''"
    assert (
        att["if"] == by_name["Validate contracts"]["if"] == tid_cond
        and "git fetch" not in att["run"]
    )
    gov, ver = by_name["Resolve PR governance"], by_name["Verify and Gate"]
    cls, qual = by_name["Validate retained task records"], by_name["Maintenance quality checks"]
    assert gov["id"] == "governance" and "tools/ci/resolve_task.py --route" in gov["run"]
    assert ver["if"] == tid_cond and 'run_dir="$TMPDIR/aiflow"' in ver["run"]
    assert (
        'tools.ci.verify_closeout --base "$BASE_SHA" --head "$HEAD_SHA" --task "$task"'
        in cls["run"]
    )
    qs = qual["run"]
    assert (
        qual["if"] == "steps.governance.outputs.bootstrap_active == 'true'"
        and 'check_coverage.py --run-dir "$coverage_dir" --base "$BASE_SHA"' in qs
    )


def test_branch_attachment_and_bootstrap_detection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, base = _repo(tmp_path / "att")
    (root / "head.txt").write_text("event\n", encoding="utf-8")
    ev_head = _commit(root, "event")
    run_git(root, "checkout", "--detach", ev_head)
    _attach(root, "feature/task-0030", ev_head)
    assert run_git(root, "symbolic-ref", "--quiet", "--short", "HEAD") == "feature/task-0030"
    for sb in ("", "bad branch"):
        with pytest.raises((ValueError, subprocess.CalledProcessError)):
            _attach(root, sb, ev_head)
    with pytest.raises(ValueError, match="checkout HEAD"):
        _attach(root, "feature/task-0030", base)

    run_git(root, "checkout", "--detach", ev_head)
    orig = run_git
    monkeypatch.setattr(
        f"{__name__}.run_git",
        lambda p, *a: (
            "other" if a == ("symbolic-ref", "--quiet", "--short", "HEAD") else orig(p, *a)
        ),
    )
    with pytest.raises(ValueError, match="attached branch"):
        _attach(root, "feature/task-0030", ev_head)

    for mk, exp in [
        (None, False),
        (_ACTIVE, True),
        ("mode: bootstrap_auto\nstatus: disabled\n", False),
    ]:
        r, _ = _repo(tmp_path / f"b_{exp}_{mk is None}")
        if mk is not None:
            (r / ".ai/bootstrap-mode.yaml").write_text(mk, encoding="utf-8")
        assert _bootstrap_active(r, _commit(r, "m", empty=True)) is exp


def _add_tasks(root: Path, *ids: str, text: str = "task\n") -> None:
    for tid in ids:
        d = root / ".ai/tasks" / tid
        d.mkdir(parents=True, exist_ok=True)
        (d / "task.yaml").write_text(text, encoding="utf-8")


@pytest.mark.parametrize("count", [0, 1, 2])
def test_diff_task_resolution_requires_exactly_one(tmp_path: Path, count: int) -> None:
    root, base = _repo(tmp_path)
    _add_tasks(root, *(f"TASK-000{i + 1}" for i in range(count)))
    head = _commit(root, "head", empty=True)
    if count == 1:
        assert resolve_task_id(root, base, head) == "TASK-0001"
    else:
        with pytest.raises(ValueError, match="exactly one"):
            resolve_task_id(root, base, head)


def test_non_governance_tail_is_rejected_by_shared_gate() -> None:
    dec = evaluate_gate_facts(
        GateFacts(
            task_id="TASK-0001",
            current_state="APPROVED_FOR_MERGE",
            route="AUTO",
            verification_level="V0",
            repository_current=True,
            scope_current=False,
            classification_current=True,
            specification_current=True,
            ask_answered=True,
            spec_approval_current=True,
            evidence_current=True,
            evidence_passed=True,
            code_approval_current=True,
        )
    )
    assert dec.passed is False and dec.reason_codes == ("GATE_SCOPE_CHANGED",)


def test_task_resolution_router_closeouts_and_ambiguity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    first, base = _repo(tmp_path / "one")
    (first / ".ai/tasks/TASK-0001").mkdir(parents=True)
    assert resolve_task_id(first, base, base, "TASK-0001") == "TASK-0001"

    root, _ = _repo(tmp_path / "m")
    (root / ".ai/bootstrap-mode.yaml").write_text(_ACTIVE, encoding="utf-8")
    p = root / ".ai/policy/hard-rules.yaml"
    p.parent.mkdir()
    p.write_bytes((ROOT / ".ai/policy/hard-rules.yaml").read_bytes())
    b_act = _commit(root, "enable maintenance")
    gov = root / ".github/CODEOWNERS"
    gov.parent.mkdir()
    gov.write_text("initial\n", encoding="utf-8")
    b_gov = _commit(root, "gov")
    (root / "README.md").write_text("guide\n", encoding="utf-8")
    head = _commit(root, "docs")
    monkeypatch.chdir(root)
    out = tmp_path / "output"
    assert main(["--route", "--base", b_gov, "--head", head, "--output", str(out)]) == 0
    assert out.read_text(encoding="utf-8").splitlines() == [
        "bootstrap_active=true",
        "task_id=",
        "closeouts=",
        "retained=",
    ]
    run_git(root, "mv", ".github/CODEOWNERS", "guide.md")
    with pytest.raises(ValueError, match="implementation task"):
        classify_pr(root, b_gov, _commit(root, "mv gov"))

    r3, _ = _repo(tmp_path / "cl")
    (r3 / ".ai/bootstrap-mode.yaml").write_text(_ACTIVE, encoding="utf-8")
    p3 = r3 / ".ai/policy/hard-rules.yaml"
    p3.parent.mkdir()
    p3.write_bytes((ROOT / ".ai/policy/hard-rules.yaml").read_bytes())
    b3 = _commit(r3, "act")
    for tid, st in (("TASK-0001", "MERGED"), ("TASK-0002", "MERGED")):
        _add_tasks(r3, tid, text=f"task_id: {tid}\ncurrent_state: {st}\n")
    (r3 / "README.md").write_text("docs\n", encoding="utf-8")
    ch = _commit(r3, "close two")
    assert classify_pr(r3, b3, ch).closeouts == ("TASK-0001", "TASK-0002")
    _add_tasks(r3, "TASK-0003", text="task_id: TASK-0003\ncurrent_state: FAILED\n")
    _add_tasks(r3, "TASK-0004", text="task_id: TASK-0004\ncurrent_state: APPROVED_FOR_MERGE\n")
    h3 = _commit(r3, "impl+fail")
    r_impl = classify_pr(r3, b3, h3)
    assert (
        r_impl.task_id == "TASK-0004"
        and r_impl.retained == ("TASK-0003",)
        and r_impl.closeouts == ("TASK-0001", "TASK-0002")
    )
    with pytest.raises(ValueError, match="not an implementation candidate"):
        classify_pr(r3, b3, h3, "TASK-0001")
    _add_tasks(r3, "TASK-0005", text="task_id: TASK-0005\ncurrent_state: APPROVED_FOR_MERGE\n")
    amb = _commit(r3, "extra")
    with pytest.raises(ValueError, match="if ambiguous"):
        classify_pr(r3, b3, amb)
    assert classify_pr(r3, b3, amb, "TASK-0005").task_id == "TASK-0005"
    _ = b_act


@pytest.mark.parametrize(
    "earlier_file", ["README.md", "src/aiflow/version.py", "src/aiflow/old.py"]
)
def test_pr_route_checks_the_implementation_range(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    earlier_file: str,
) -> None:
    root, _ = _repo(tmp_path)
    (root / ".ai/bootstrap-mode.yaml").write_text(_ACTIVE, encoding="utf-8")
    p = root / ".ai/policy/hard-rules.yaml"
    p.parent.mkdir()
    p.write_bytes((ROOT / ".ai/policy/hard-rules.yaml").read_bytes())
    base = _commit(root, "act")
    ver = root / "src/aiflow/version.py"
    ver.parent.mkdir(parents=True)
    (root / earlier_file).write_text("first\n", encoding="utf-8")
    tbase = _commit(root, "before")
    _add_tasks(
        root,
        "TASK-0007",
        text=f"task_id: TASK-0007\ncurrent_state: APPROVED_FOR_MERGE\nbase_commit: {tbase}\n",
    )
    (root / earlier_file).rename(ver) if earlier_file == "src/aiflow/old.py" else ver.write_text(
        "reviewed\n", encoding="utf-8"
    )
    head = _commit(root, "candidate")
    monkeypatch.chdir(root)
    rc, out = main(["--route", "--base", base, "--head", head]), capsys.readouterr()
    assert (
        (rc == 0 and "task_id=TASK-0007" in out.out)
        if earlier_file == "README.md"
        else (rc == 1 and f"PR changes precede task base: {earlier_file}" in out.err)
    )


@pytest.mark.parametrize("governed_path", ["setup.py", "tools/hooks/pre_command.py"])
def test_router_requires_task_for_packaging_and_hook_paths(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    governed_path: str,
) -> None:
    root, _ = _repo(tmp_path)
    (root / ".ai/bootstrap-mode.yaml").write_text(_ACTIVE, encoding="utf-8")
    p = root / ".ai/policy/hard-rules.yaml"
    p.parent.mkdir()
    p.write_bytes((ROOT / ".ai/policy/hard-rules.yaml").read_bytes())
    base = _commit(root, "act")
    tgt = root / governed_path
    tgt.parent.mkdir(parents=True, exist_ok=True)
    tgt.write_text("# gov\n", encoding="utf-8")
    head = _commit(root, "mod")
    monkeypatch.chdir(root)
    assert (
        main(["--route", "--base", base, "--head", head]) == 1
        and "implementation task" in capsys.readouterr().err
    )


def _setup_deletion_repo(tmp_path: Path, *, active: bool = True) -> tuple[Path, str]:
    root, _ = _repo(tmp_path)
    if active:
        (root / ".ai/bootstrap-mode.yaml").write_text(_ACTIVE, encoding="utf-8")
    p = root / ".ai/policy/hard-rules.yaml"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes((ROOT / ".ai/policy/hard-rules.yaml").read_bytes())
    _add_tasks(root, "TASK-0001", text="task_id: TASK-0001\ncurrent_state: APPROVED_FOR_MERGE\n")
    (root / ".ai/tasks/TASK-0001/logs").mkdir(parents=True)
    (root / ".ai/tasks/TASK-0001/logs/old.json").write_text("{}\n", encoding="utf-8")
    _add_tasks(root, "TASK-0002", text="task_id: TASK-0002\ncurrent_state: MERGED\n")
    _add_tasks(root, "TASK-0099", text="task_id: TASK-0099\ncurrent_state: APPROVED_FOR_MERGE\n")
    return root, _commit(root, "seed tasks")


def test_task_deletion_routing_authorized_and_mixed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    root, base = _setup_deletion_repo(tmp_path)
    run_git(root, "rm", "-r", ".ai/tasks/TASK-0002")
    run_git(root, "rm", ".ai/tasks/TASK-0001/logs/old.json")
    _add_tasks(
        root,
        "TASK-0010",
        text=(
            "task_id: TASK-0010\n"
            "current_state: APPROVED_FOR_MERGE\n"
            f"base_commit: {base}\n"
            "allowed_scope:\n"
            "  - .ai/tasks/**\n"
        ),
    )
    head = _commit(root, "authorized full and partial deletion")
    monkeypatch.chdir(root)
    assert main(["--route", "--base", base, "--head", head]) == 0
    out = capsys.readouterr().out.splitlines()
    assert out == [
        "bootstrap_active=true",
        "task_id=TASK-0010",
        "closeouts=",
        "retained=",
    ]

    # Mixed D + M stays on closeout/retained route rather than deleted_tasks.
    r_mix, base_mix = _setup_deletion_repo(tmp_path / "mix")
    run_git(r_mix, "rm", ".ai/tasks/TASK-0001/logs/old.json")
    (r_mix / ".ai/tasks/TASK-0001/task.yaml").write_text(
        "task_id: TASK-0001\ncurrent_state: MERGED\n", encoding="utf-8"
    )
    h_mix = _commit(r_mix, "mixed closeout")
    route_mix = classify_pr(r_mix, base_mix, h_mix)
    assert route_mix.task_id is None and route_mix.closeouts == ("TASK-0001",)


def test_task_deletion_routing_fail_closed_cases(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # 1. Unauthorized deletion even when bootstrap_active=True.
    r_unauth, b_unauth = _setup_deletion_repo(tmp_path / "unauth", active=True)
    run_git(r_unauth, "rm", "-r", ".ai/tasks/TASK-0002")
    h_unauth = _commit(r_unauth, "unauth delete")
    with pytest.raises(ValueError, match="implementation task"):
        classify_pr(r_unauth, b_unauth, h_unauth)

    # 2. Explicit ID pointing to partially deleted or non-candidate APPROVED_FOR_MERGE fails.
    run_git(r_unauth, "rm", ".ai/tasks/TASK-0001/logs/old.json")
    h_partial = _commit(r_unauth, "partial delete")
    with pytest.raises(ValueError, match="not an implementation candidate"):
        classify_pr(r_unauth, b_unauth, h_partial, "TASK-0001")
    with pytest.raises(ValueError, match="active implementation candidate"):
        classify_pr(r_unauth, b_unauth, h_partial, "TASK-0099")

    # 3. Deletion outside allowed_scope, wildcard '**', or invalid glob fails.
    for idx, scope_yaml in enumerate(
        (
            "allowed_scope:\n  - docs/**\n",
            "allowed_scope:\n  - '**'\n",
            "allowed_scope:\n  - ../escape\n",
            "allowed_scope: []\n",
        )
    ):
        r_sc, b_sc = _setup_deletion_repo(tmp_path / f"sc_{idx}")
        run_git(r_sc, "rm", "-r", ".ai/tasks/TASK-0002")
        _add_tasks(
            r_sc,
            "TASK-0010",
            text=(
                "task_id: TASK-0010\n"
                "current_state: APPROVED_FOR_MERGE\n"
                f"base_commit: {b_sc}\n"
                f"{scope_yaml}"
            ),
        )
        h_sc = _commit(r_sc, "bad scope")
        with pytest.raises(ValueError, match="allowed_scope"):
            classify_pr(r_sc, b_sc, h_sc)

    # 4. Deletion before task_base fails verify_implementation_range.
    r_pre, b_pre = _setup_deletion_repo(tmp_path / "pre")
    run_git(r_pre, "rm", "-r", ".ai/tasks/TASK-0002")
    tbase = _commit(r_pre, "delete before task_base")
    _add_tasks(
        r_pre,
        "TASK-0010",
        text=(
            "task_id: TASK-0010\n"
            "current_state: APPROVED_FOR_MERGE\n"
            f"base_commit: {tbase}\n"
            "allowed_scope:\n"
            "  - .ai/tasks/**\n"
        ),
    )
    h_pre = _commit(r_pre, "candidate after deletion")
    monkeypatch.chdir(r_pre)
    assert (
        main(["--route", "--base", b_pre, "--head", h_pre]) == 1
        and "PR changes precede task base" in capsys.readouterr().err
    )


@pytest.mark.parametrize("raw", [b"D\0only_one\0extra\0", b"D\0\0", b"\0path\0"])
def test_git_path_statuses_rejects_malformed_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, raw: bytes
) -> None:
    monkeypatch.setattr("tools.ci.resolve_task.git_bytes", lambda *_args: raw)
    with pytest.raises(ValueError, match="name-status"):
        _git_path_statuses(tmp_path, "base", "head")


def _setup_restoration_repo(tmp_path: Path, *, active: bool = True) -> tuple[Path, str]:
    root, _ = _repo(tmp_path)
    if active:
        (root / ".ai/bootstrap-mode.yaml").write_text(_ACTIVE, encoding="utf-8")
    p = root / ".ai/policy/hard-rules.yaml"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes((ROOT / ".ai/policy/hard-rules.yaml").read_bytes())
    _add_tasks(root, "TASK-0001", text="task_id: TASK-0001\ncurrent_state: MERGED\n")
    _add_tasks(root, "TASK-0028", text="task_id: TASK-0028\ncurrent_state: APPROVED_FOR_MERGE\n")
    _add_tasks(root, "TASK-0050", text="task_id: TASK-0050\ncurrent_state: FAILED\n")
    _add_tasks(root, "TASK-0099", text="task_id: TASK-0099\ncurrent_state: APPROVED_FOR_MERGE\n")
    return root, _commit(root, "seed anchor tasks")


def test_task_restoration_routing_authorized_mixed_and_retained(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    root, base = _setup_restoration_repo(tmp_path / "auth")
    (root / ".ai/tasks/TASK-0001/events.jsonl").write_text("{}\n", encoding="utf-8")
    (root / ".ai/tasks/TASK-0028/spec.md").write_text("# spec\n", encoding="utf-8")
    _add_tasks(
        root,
        "TASK-0210",
        text=(
            "task_id: TASK-0210\n"
            "current_state: APPROVED_FOR_MERGE\n"
            f"base_commit: {base}\n"
            "allowed_scope:\n"
            "  - .ai/tasks/TASK-0001/**\n"
            "  - .ai/tasks/TASK-0028/**\n"
        ),
    )
    head = _commit(root, "authorized anchor restoration")
    monkeypatch.chdir(root)
    assert main(["--route", "--base", base, "--head", head]) == 0
    assert capsys.readouterr().out.splitlines() == [
        "bootstrap_active=true",
        "task_id=TASK-0210",
        "closeouts=",
        "retained=",
    ]

    # Mixed A + M (editing task.yaml alongside adding a file) stays on closeout/candidate route.
    r_mix, b_mix = _setup_restoration_repo(tmp_path / "mix")
    (r_mix / ".ai/tasks/TASK-0001/events.jsonl").write_text("{}\n", encoding="utf-8")
    (r_mix / ".ai/tasks/TASK-0001/task.yaml").write_text(
        "task_id: TASK-0001\ncurrent_state: MERGED\n# touched\n", encoding="utf-8"
    )
    h_mix = _commit(r_mix, "mixed closeout")
    route_mix = classify_pr(r_mix, b_mix, h_mix)
    assert route_mix.task_id is None and route_mix.closeouts == ("TASK-0001",)

    # Pure addition to an existing FAILED/BLOCKED task stays on retained route, not restored_tasks.
    r_ret, b_ret = _setup_restoration_repo(tmp_path / "ret")
    (r_ret / ".ai/tasks/TASK-0050/events.jsonl").write_text("{}\n", encoding="utf-8")
    _add_tasks(
        r_ret,
        "TASK-0210",
        text=(
            "task_id: TASK-0210\n"
            "current_state: APPROVED_FOR_MERGE\n"
            f"base_commit: {b_ret}\n"
            "allowed_scope:\n"
            "  - .ai/tasks/TASK-0050/**\n"
        ),
    )
    h_ret = _commit(r_ret, "retained pure addition")
    route_ret = classify_pr(r_ret, b_ret, h_ret)
    assert route_ret.task_id == "TASK-0210" and route_ret.retained == ("TASK-0050",)


def test_task_restoration_routing_fail_closed_cases(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # 1. Unauthorized pure addition even when bootstrap_active=True.
    r_unauth, b_unauth = _setup_restoration_repo(tmp_path / "unauth", active=True)
    (r_unauth / ".ai/tasks/TASK-0001/events.jsonl").write_text("{}\n", encoding="utf-8")
    h_unauth = _commit(r_unauth, "unauth restore")
    with pytest.raises(ValueError, match="implementation task"):
        classify_pr(r_unauth, b_unauth, h_unauth)

    # 2. Explicit ID pointing to restored anchor task or unrelated APPROVED_FOR_MERGE fails.
    with pytest.raises(ValueError, match="not an implementation candidate"):
        classify_pr(r_unauth, b_unauth, h_unauth, "TASK-0001")
    with pytest.raises(ValueError, match="active implementation candidate"):
        classify_pr(r_unauth, b_unauth, h_unauth, "TASK-0099")

    # 3. Restoration outside allowed_scope, wildcard '**', empty, or invalid glob fails.
    for idx, scope_yaml in enumerate(
        (
            "allowed_scope:\n  - docs/**\n",
            "allowed_scope:\n  - '**'\n",
            "allowed_scope:\n  - ../escape\n",
            "allowed_scope: []\n",
        )
    ):
        r_sc, b_sc = _setup_restoration_repo(tmp_path / f"sc_{idx}")
        (r_sc / ".ai/tasks/TASK-0001/events.jsonl").write_text("{}\n", encoding="utf-8")
        _add_tasks(
            r_sc,
            "TASK-0210",
            text=(
                "task_id: TASK-0210\n"
                "current_state: APPROVED_FOR_MERGE\n"
                f"base_commit: {b_sc}\n"
                f"{scope_yaml}"
            ),
        )
        h_sc = _commit(r_sc, "bad restore scope")
        with pytest.raises(ValueError, match="allowed_scope"):
            classify_pr(r_sc, b_sc, h_sc)

    # 4. Restoration before task_base fails verify_implementation_range.
    r_pre, b_pre = _setup_restoration_repo(tmp_path / "pre")
    (r_pre / ".ai/tasks/TASK-0001/events.jsonl").write_text("{}\n", encoding="utf-8")
    tbase = _commit(r_pre, "restore before task_base")
    _add_tasks(
        r_pre,
        "TASK-0210",
        text=(
            "task_id: TASK-0210\n"
            "current_state: APPROVED_FOR_MERGE\n"
            f"base_commit: {tbase}\n"
            "allowed_scope:\n"
            "  - .ai/tasks/TASK-0001/**\n"
        ),
    )
    h_pre = _commit(r_pre, "candidate after restore")
    monkeypatch.chdir(r_pre)
    assert (
        main(["--route", "--base", b_pre, "--head", h_pre]) == 1
        and "PR changes precede task base" in capsys.readouterr().err
    )
