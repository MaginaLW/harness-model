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


def _workflow() -> dict[str, object]:
    return yaml.load(WORKFLOW.read_text(encoding="utf-8"), Loader=yaml.BaseLoader)


def _attach_event_head_to_source_branch(root: Path, source_branch: str, event_head: str) -> None:
    if not source_branch:
        raise ValueError("PR source branch must be nonempty")
    run_git(root, "check-ref-format", "--branch", source_branch)
    if run_git(root, "rev-parse", "HEAD") != event_head:
        raise ValueError("checkout HEAD does not match the event head")
    run_git(root, "switch", "--force-create", source_branch, event_head)
    if run_git(root, "symbolic-ref", "--quiet", "--short", "HEAD") != source_branch:
        raise ValueError("attached branch does not match the PR source branch")
    if run_git(root, "rev-parse", "HEAD") != event_head:
        raise ValueError("attached branch changed the event head")


@pytest.fixture(scope="module", autouse=True)
def _github_workflow_seed_guard(tmp_path_factory: pytest.TempPathFactory) -> Iterator[None]:
    global _SEED_BASE, _REPO_SEED
    _SEED_BASE = tmp_path_factory.mktemp("github-workflow-seeds")
    _REPO_SEED = None
    try:
        yield
        if _REPO_SEED is not None:
            assert seed_tree_sha256(_REPO_SEED[0]) == _REPO_SEED[2]
    finally:
        _REPO_SEED = None
        _SEED_BASE = None


def _commit(root: Path, msg: str, *, allow_empty: bool = False) -> str:
    run_git(root, "add", "-A")
    run_git(root, "commit", *(["--allow-empty"] if allow_empty else []), "-m", msg)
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
        head = _commit(sr, "base")
        _REPO_SEED = (sr, head, seed_tree_sha256(sr))
    root = tmp_path / "checkout"
    shutil.copytree(_REPO_SEED[0], root, copy_function=shutil.copyfile)
    return root, _REPO_SEED[1]


def test_workflow_contract_steps_and_outputs() -> None:
    wf, text = _workflow(), WORKFLOW.read_text(encoding="utf-8")
    assert wf["permissions"] == {"contents": "read"} and "write" not in str(wf["permissions"])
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
        'python-version: "3.11"',
        "actions/checkout@v7",
        "actions/setup-python@v7",
        "astral-sh/setup-uv@v10.0.1",
        'version: "0.12.5"',
        "uv lock --check",
        "uv sync --locked --all-extras",
        "uv run --locked python -m pytest",
        "retention-days: 14",
    ):
        assert tok in text
    assert "pull_request_target" not in text

    steps = wf["jobs"]["ai-quality-gate"]["steps"]
    assert steps[0]["with"] == {
        "fetch-depth": "0",
        "ref": "${{ github.event.pull_request.head.sha }}",
    }
    by_name = {s.get("name"): s for s in steps}
    names = [s.get("name") for s in steps]
    att_idx = next(
        i
        for i, s in enumerate(steps)
        if s.get("env")
        == {
            "PR_HEAD_REF": "${{ github.head_ref }}",
            "PR_HEAD_SHA": "${{ github.event.pull_request.head.sha }}",
        }
    )
    assert names.index("Resolve PR governance") < att_idx < names.index("Verify and Gate")
    assert names.index("Resolve PR governance") < names.index("Validate contracts")
    att = steps[att_idx]
    assert (
        att["if"] == by_name["Validate contracts"]["if"] == "steps.governance.outputs.task_id != ''"
        and att["shell"] == "bash"
    )
    cmds = [
        'test -n "$PR_HEAD_REF"',
        'git check-ref-format --branch "$PR_HEAD_REF"',
        'test "$(git rev-parse HEAD)" = "$PR_HEAD_SHA"',
        'git switch --force-create "$PR_HEAD_REF" "$PR_HEAD_SHA"',
        'test "$(git symbolic-ref --quiet --short HEAD)" = "$PR_HEAD_REF"',
        'test "$(git rev-parse HEAD)" = "$PR_HEAD_SHA"',
    ]
    pos = 0
    for c in cmds:
        pos = att["run"].index(c, pos) + len(c)
    assert "git fetch" not in att["run"] and "git push" not in att["run"]

    gov, ver, cls, qual = (
        by_name["Resolve PR governance"],
        by_name["Verify and Gate"],
        by_name["Validate retained task records"],
        by_name["Maintenance quality checks"],
    )
    assert gov["id"] == "governance" and "tools/ci/resolve_task.py --route" in gov["run"]
    assert (
        ver["if"] == "steps.governance.outputs.task_id != ''"
        and ver["env"]["TMPDIR"] == "${{ runner.temp }}"
        and 'run_dir="$TMPDIR/aiflow"' in ver["run"]
    )
    assert (
        by_name["Upload AI Flow diagnostics"]["if"]
        == "always() && steps.governance.outputs.task_id != ''"
    )
    assert (
        'aiflow validate "$task"' in cls["run"]
        and 'tools.ci.verify_closeout --base "$BASE_SHA" --head "$HEAD_SHA" --task "$task"'
        in cls["run"]
    )
    qs = qual["run"]
    assert (
        qual["if"] == "steps.governance.outputs.bootstrap_active == 'true'"
        and 'coverage_dir="$RUNNER_TEMP/aiflow"' in qs
    )
    assert (
        qs.index('if [[ "$VERIFIED_LEVEL" != V1 && "$VERIFIED_LEVEL" != V2 ]]')
        < qs.index("--cov=aiflow --cov-branch")
        < qs.index("\nfi\n")
        < qs.index('check_coverage.py --run-dir "$coverage_dir" --base "$BASE_SHA"')
    )
    assert (
        'git diff --check "$BASE_SHA..$HEAD_SHA"' in qs
        and "ruff check ." in qs
        and "ruff format --check ." in qs
        and "uv run --locked mypy" in qs
    )


def test_branch_attachment_cases(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root, base = _repo(tmp_path)
    (root / "head.txt").write_text("event head\n", encoding="utf-8")
    ev_head = _commit(root, "event head")
    run_git(root, "checkout", "--detach", ev_head)
    _attach_event_head_to_source_branch(root, "feature/task-0030", ev_head)
    assert (
        run_git(root, "rev-parse", "HEAD") == ev_head
        and run_git(root, "symbolic-ref", "--quiet", "--short", "HEAD") == "feature/task-0030"
    )

    for sb in ("", "bad branch", "refs/heads/"):
        with pytest.raises((ValueError, subprocess.CalledProcessError)):
            _attach_event_head_to_source_branch(root, sb, ev_head)
    with pytest.raises(ValueError, match="checkout HEAD"):
        _attach_event_head_to_source_branch(root, "feature/task-0030", base)

    run_git(root, "checkout", "--detach", ev_head)
    orig = run_git
    monkeypatch.setattr(
        f"{__name__}.run_git",
        lambda p, *a: (
            (_ for _ in ()).throw(subprocess.CalledProcessError(128, ["git", *a]))
            if a[:2] == ("switch", "--force-create")
            else orig(p, *a)
        ),
    )
    with pytest.raises(subprocess.CalledProcessError):
        _attach_event_head_to_source_branch(root, "feature/task-0030", ev_head)

    monkeypatch.setattr(
        f"{__name__}.run_git",
        lambda p, *a: (
            "different-branch"
            if a == ("symbolic-ref", "--quiet", "--short", "HEAD")
            else orig(p, *a)
        ),
    )
    with pytest.raises(ValueError, match="attached branch"):
        _attach_event_head_to_source_branch(root, "feature/task-0030", ev_head)

    run_git(root, "checkout", "--detach", ev_head)
    calls = 0

    def chg(p: Path, *a: str) -> str:
        nonlocal calls
        if a == ("rev-parse", "HEAD"):
            calls += 1
            if calls == 2:
                return "0" * 40
        return orig(p, *a)

    monkeypatch.setattr(f"{__name__}.run_git", chg)
    with pytest.raises(ValueError, match="changed the event head"):
        _attach_event_head_to_source_branch(root, "feature/task-0030", ev_head)


@pytest.mark.parametrize(
    ("marker", "expected"),
    [
        (None, False),
        ("mode: bootstrap_auto\nstatus: active\n", True),
        ("mode: bootstrap_auto\nstatus: disabled\n", False),
        ('mode: "bootstrap_auto"\nstatus: "active"\n', False),
    ],
)
def test_bootstrap_detection_and_transitions(
    tmp_path: Path, marker: str | None, expected: bool
) -> None:
    root, _ = _repo(tmp_path / "det")
    if marker is not None:
        (root / ".ai/bootstrap-mode.yaml").write_text(marker, encoding="utf-8")
    assert _bootstrap_active(root, _commit(root, "m", allow_empty=True)) is expected

    exiting, _ = _repo(tmp_path / "exit")
    em = exiting / ".ai/bootstrap-mode.yaml"
    em.write_text("mode: bootstrap_auto\nstatus: active\n", encoding="utf-8")
    ab = _commit(exiting, "activate")
    em.unlink()
    eh = _commit(exiting, "exit")
    entering, ib = _repo(tmp_path / "enter")
    (entering / ".ai/bootstrap-mode.yaml").write_text(
        "mode: bootstrap_auto\nstatus: active\n", encoding="utf-8"
    )
    enh = _commit(entering, "enter")
    assert _bootstrap_active(exiting, ab) is True and _bootstrap_active(exiting, eh) is False
    assert _bootstrap_active(entering, ib) is False and _bootstrap_active(entering, enh) is True


def _add_tasks(root: Path, *ids: str, text: str = "task\n") -> None:
    for tid in ids:
        d = root / ".ai/tasks" / tid
        d.mkdir(parents=True, exist_ok=True)
        (d / "task.yaml").write_text(text, encoding="utf-8")


@pytest.mark.parametrize("count", [0, 1, 2])
def test_diff_task_resolution_requires_exactly_one(tmp_path: Path, count: int) -> None:
    root, base = _repo(tmp_path)
    _add_tasks(root, *(f"TASK-000{i + 1}" for i in range(count)))
    head = _commit(root, "head", allow_empty=True)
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


def test_task_resolution_and_branch_base_independence(tmp_path: Path) -> None:
    first, base = _repo(tmp_path / "one")
    second, _ = _repo(tmp_path / "two")
    for r in (first, second):
        (r / ".ai/tasks/TASK-0001").mkdir(parents=True)
    assert (
        resolve_task_id(first, base, base, "TASK-0001")
        == resolve_task_id(second, base, base, "TASK-0001")
        == "TASK-0001"
    )

    root, fork = _repo(tmp_path / "adv")
    run_git(root, "checkout", "-b", "advanced-base")
    _add_tasks(root, "TASK-0002")
    adv_b = _commit(root, "base task")
    run_git(root, "checkout", "-b", "feature", fork)
    _add_tasks(root, "TASK-0001")
    assert resolve_task_id(root, adv_b, _commit(root, "head task")) == "TASK-0001"

    _add_tasks(root, "TASK-0003")
    two_head = _commit(root, "second task")
    with pytest.raises(ValueError, match="exactly one"):
        resolve_task_id(root, adv_b, two_head)


def _active_base(root: Path) -> str:
    (root / ".ai/bootstrap-mode.yaml").write_text(
        "mode: bootstrap_auto\nstatus: active\n", encoding="utf-8"
    )
    p = root / ".ai/policy/hard-rules.yaml"
    p.parent.mkdir()
    p.write_bytes((ROOT / ".ai/policy/hard-rules.yaml").read_bytes())
    return _commit(root, "enable maintenance")


def _set_task_state(root: Path, tid: str, state: str) -> None:
    _add_tasks(root, tid, text=f"task_id: {tid}\ncurrent_state: {state}\n")


def test_router_maintenance_closeouts_and_ambiguity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, _ = _repo(tmp_path / "m")
    _active_base(root)
    gov = root / ".github/CODEOWNERS"
    gov.parent.mkdir()
    gov.write_text("initial\n", encoding="utf-8")
    base = _commit(root, "gov file")
    (root / "README.md").write_text("guide\n", encoding="utf-8")
    head = _commit(root, "docs")
    monkeypatch.chdir(root)
    out = tmp_path / "output"
    assert main(["--route", "--base", base, "--head", head, "--output", str(out)]) == 0
    assert out.read_text(encoding="utf-8").splitlines() == [
        "bootstrap_active=true",
        "task_id=",
        "closeouts=",
        "retained=",
    ]
    run_git(root, "mv", ".github/CODEOWNERS", "guide.md")
    with pytest.raises(ValueError, match="implementation task"):
        classify_pr(root, base, _commit(root, "mv gov"))

    r2, b2 = _repo(tmp_path / "nom")
    (r2 / "README.md").write_text("docs\n", encoding="utf-8")
    with pytest.raises(ValueError, match="implementation task"):
        classify_pr(r2, b2, _commit(r2, "docs"))

    r3, _ = _repo(tmp_path / "cl")
    b3 = _active_base(r3)
    _set_task_state(r3, "TASK-0001", "MERGED")
    _set_task_state(r3, "TASK-0002", "MERGED")
    (r3 / "README.md").write_text("docs\n", encoding="utf-8")
    ch = _commit(r3, "close two")
    _set_task_state(r3, "TASK-0001", "NEW")
    route = classify_pr(r3, b3, ch)
    assert route.task_id is None and route.closeouts == ("TASK-0001", "TASK-0002")
    run_git(r3, "restore", ".ai/tasks/TASK-0001/task.yaml")
    _set_task_state(r3, "TASK-0003", "FAILED")
    _set_task_state(r3, "TASK-0004", "APPROVED_FOR_MERGE")
    h3 = _commit(r3, "impl+fail")
    r_impl = classify_pr(r3, b3, h3)
    assert (
        r_impl.task_id == "TASK-0004"
        and r_impl.retained == ("TASK-0003",)
        and r_impl.closeouts == ("TASK-0001", "TASK-0002")
    )
    with pytest.raises(ValueError, match="not an implementation candidate"):
        classify_pr(r3, b3, h3, "TASK-0001")
    _set_task_state(r3, "TASK-0005", "APPROVED_FOR_MERGE")
    amb = _commit(r3, "extra")
    with pytest.raises(ValueError, match="if ambiguous"):
        classify_pr(r3, b3, amb)
    assert classify_pr(r3, b3, amb, "TASK-0005").task_id == "TASK-0005"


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
    base = _active_base(root)
    ver = root / "src/aiflow/version.py"
    ver.parent.mkdir(parents=True)
    (root / earlier_file).write_text("first\n", encoding="utf-8")
    tbase = _commit(root, "before")
    _set_task_state(root, "TASK-0007", "APPROVED_FOR_MERGE")
    with (root / ".ai/tasks/TASK-0007/task.yaml").open("a", encoding="utf-8") as s:
        s.write(f"base_commit: {tbase}\n")
    if earlier_file == "src/aiflow/old.py":
        (root / earlier_file).rename(ver)
    else:
        ver.write_text("reviewed\n", encoding="utf-8")
    head = _commit(root, "candidate")
    monkeypatch.chdir(root)
    rc, out = main(["--route", "--base", base, "--head", head]), capsys.readouterr()
    if earlier_file == "README.md":
        assert rc == 0 and "task_id=TASK-0007" in out.out
    else:
        assert rc == 1 and f"PR changes precede task base: {earlier_file}" in out.err


@pytest.mark.parametrize("governed_path", ["setup.py", "MANIFEST.in", "tools/hooks/pre_command.py"])
def test_router_requires_task_for_packaging_and_hook_paths(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    governed_path: str,
) -> None:
    root, _ = _repo(tmp_path)
    base = _active_base(root)
    tgt = root / governed_path
    tgt.parent.mkdir(parents=True, exist_ok=True)
    tgt.write_text("# governance\n", encoding="utf-8")
    head = _commit(root, f"mod {governed_path}")
    monkeypatch.chdir(root)
    assert (
        main(["--route", "--base", base, "--head", head]) == 1
        and "implementation task" in capsys.readouterr().err
    )
