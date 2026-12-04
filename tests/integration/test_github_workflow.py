from __future__ import annotations

import shutil
import subprocess
from collections.abc import Iterator
from pathlib import Path

import pytest
import yaml

from aiflow.gate import GateFacts, evaluate_gate_facts
from tests._support import run_git, seed_tree_sha256
from tools.ci.resolve_task import _bootstrap_active, classify_pr, main, resolve_task_id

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
            scope_current=False,
        )
    )
    assert dec.passed is False and "GATE_SCOPE_CHANGED" in dec.reason_codes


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
