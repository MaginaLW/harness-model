"""Executable traceability checks for published phase-one and phase-two acceptance indexes."""

from __future__ import annotations

import hashlib
import re
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
MATRIX = ROOT / "docs/implementation/phase-01-acceptance-matrix.md"
PHASE_TWO_MATRIX = ROOT / "docs/implementation/phase-02-acceptance-matrix.md"
PHASE_TWO_INDEX = ROOT / "docs/implementation/phase-02-evidence-index.md"
PHASE_TWO_DESIGN = ROOT / "docs/superpowers/specs/2026-08-22-phase-02-review-verification-design.md"
PHASE_TWO_PLAN = (
    ROOT
    / "docs/superpowers/plans/2026-08-22-phase-02-review-verification-implementation-directory.md"
)
CHAPTER_TWELVE = ROOT / "docs/implementation/chapter-12-runtime-observations-hooks.md"
QUICKSTART = ROOT / "docs/operations/quickstart.md"
RESULTS = ROOT / "docs/pilots/results"
ROW = re.compile(r"^\| (ACC-\d{2}) \|(.+)\|$", re.MULTILINE)
BACKTICK = re.compile(r"`([^`]+)`")
TEST_NODE = re.compile(r"^(tests/[^:]+\.py)::([A-Za-z_][A-Za-z0-9_]*)$")
COMMIT = re.compile(r"^[0-9a-f]{40}$")
PHASE_TWO_ID = re.compile(r"^\| (P2-[A-Z0-9]+-\d{2}) \|(.+)\|$", re.MULTILINE)
PILOTS = {
    "PILOT-AUTO": (
        "pilot/auto-doc",
        "2b1900a0207d106147d21e0d9c7e85a8d450fa4b",
        "7f73a6de232fb362ece6021a868cf1d3013dbe0f",
        "adde5eecd7c4886a5a9f670d30229933e1d272e23d549d559e8953c8767e66e1",
        "dd9567515379ba6bd6583fcff09f22835c853094be01fbadf6db38504e6d7da2",
    ),
    "PILOT-ASK": (
        "pilot/ask-report",
        "e72e5f17d01216210bb05f3811c5ac0c78ec1766",
        "74d4d1570249273dfbb5e095475a3c0239988f61",
        "931959e02ba297eaaeb21e76c7f82e76b5c9f43479ce0e3f2c8a43738c0f5e22",
        "640e3edfb2af9e5a3cc0e9ed796297cc32c2d7adac0a47733f9f6c9b179d0ed9",
    ),
    "PILOT-REVIEW": (
        "pilot/review-policy",
        "f3d70bd41768dab583e3f2582d13ad9088a2630b",
        "2d229c325d68529b5f507b030d802fcb88e7cb4e",
        "b8cc1ef4c06df6dcc6be68536e5c17ef73f42eca85e375421fc8800a2639dbdb",
        "49a6fd9387efd412d0702191661178409da2fa0e87f6629f89e8813ce1ed65b8",
    ),
    "PILOT-BLOCK": (
        "pilot/block-dry-run",
        "7c3e32d6a38b966e2892251068647d83aa295a23",
        "da8ac8990485a1c52ec327d099132ce7d19ab674",
        "5ed088ec0771bbd552adf3a2b27cd3b5ff940bdece17c505c038237a582a7830",
        "dd9567515379ba6bd6583fcff09f22835c853094be01fbadf6db38504e6d7da2",
    ),
}


def _metadata(path: Path) -> dict[str, str]:
    return dict(
        re.findall(r"^- ([a-z_]+): `([^`]+)`", path.read_text(encoding="utf-8"), re.MULTILINE)
    )


def _source_hashes(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        digest, name = line.split("  ", 1)
        assert re.fullmatch(r"[0-9a-f]{64}", digest)
        values[name] = digest
    return values


def test_matrix_has_exactly_twelve_complete_passed_rows() -> None:
    rows = ROW.findall(MATRIX.read_text(encoding="utf-8"))
    assert [i for i, _ in rows] == [f"ACC-{k:02d}" for k in range(1, 13)]
    for _, body in rows:
        cells = [c.strip() for c in body.split("|")]
        assert len(cells) == 7 and cells[-2] == "passed" and all(cells)


def test_matrix_local_files_and_test_nodes_exist() -> None:
    for _, body in ROW.findall(MATRIX.read_text(encoding="utf-8")):
        cells = [c.strip() for c in body.split("|")]
        impl, tgt = BACKTICK.search(cells[1]), BACKTICK.search(cells[2])
        assert impl and (ROOT / impl.group(1)).is_file() and tgt
        matched = TEST_NODE.fullmatch(tgt.group(1))
        assert matched
        tp, fn = matched.groups()
        assert re.search(
            rf"^def {re.escape(fn)}\(", (ROOT / tp).read_text(encoding="utf-8"), re.MULTILINE
        )
        ev_paths = [
            v
            for v in BACKTICK.findall(cells[4])
            if v.startswith(("docs/", "tests/", "src/", ".ai/"))
        ]
        assert ev_paths and all((ROOT / v).exists() for v in ev_paths)


def test_four_pilots_and_artifact_hashes() -> None:
    branches, subjects, attestations = set(), set(), set()
    for pilot, (branch, subj, att, ci_h, gate_h) in PILOTS.items():
        m = _metadata(RESULTS / pilot / "result.md")
        assert (m["task_id"], m["repository_id"], m["pilot_base"]) == (
            "TASK-0001",
            "b85e5a53-4935-4436-bdbc-c26a241bfae8",
            "01e0e282afaead31b9653391584267f20ccbf13a",
        )
        assert (m["source_branch"], m["subject_commit"], m["attestation_commit"]) == (
            branch,
            subj,
            att,
        )
        assert COMMIT.fullmatch(subj) and COMMIT.fullmatch(att)
        branches.add(branch)
        subjects.add(subj)
        attestations.add(att)
        hashes = _source_hashes(RESULTS / pilot / "source-hashes.sha256")
        assert (
            hashes["ci-evidence.json"] == ci_h
            and hashes["gate.json"] == gate_h
            and hashes["task-id.txt"] == hashlib.sha256(b"TASK-0001\n").hexdigest()
        )
    assert len(branches) == len(subjects) == len(attestations) == 4
    block = _source_hashes(RESULTS / "PILOT-BLOCK" / "source-hashes.sha256")
    assert block["scenario-hashes-before.txt"] == block["scenario-hashes-after.txt"]


def test_report_task_is_unique_and_in_expected_state() -> None:
    tid = (RESULTS / "report-task-id.txt").read_text(encoding="utf-8").strip()
    assert tid == "TASK-0001"
    task = yaml.safe_load((ROOT / ".ai/tasks" / tid / "task.yaml").read_text(encoding="utf-8"))
    assert task["task_id"] == tid and task["current_state"] in {
        "IMPLEMENTING",
        "VERIFYING",
        "VERIFIED",
        "APPROVED_FOR_MERGE",
        "MERGED",
    }
    assert task["allowed_scope"] == [
        "docs/pilots/results/**",
        "docs/implementation/phase-01-acceptance-matrix.md",
        "tests/integration/test_acceptance_traceability.py",
    ]


def test_clean_checkout_evidence_is_passed() -> None:
    ev = (RESULTS / "clean-checkout.md").read_text(encoding="utf-8")
    assert (
        "- conclusion: `passed`" in ev
        and "575 passed, 3 skipped" in ev
        and "python -m pip install -e `" not in ev
        and "python -m aiflow --help" in ev
    )


def test_phase_two_matrix_index_and_artifacts() -> None:
    text, index = (
        PHASE_TWO_MATRIX.read_text(encoding="utf-8"),
        PHASE_TWO_INDEX.read_text(encoding="utf-8"),
    )
    rows = PHASE_TWO_ID.findall(text)
    ids = ["P2-REV-01", "P2-V2-01", "P2-VER-01", "P2-MUT-01", "P2-ESC-01", "P2-HOOK-01"]
    assert (
        "状态：`completed`" in text and "状态：`completed`" in index and [i for i, _ in rows] == ids
    )
    for _, body in rows:
        cells = [c.strip() for c in body.split("|")]
        assert (
            len(cells) == 7
            and all(cells)
            and "python -m pytest" in cells[4]
            and re.search(r"\b(?:[0-9a-f]{40}|[0-9a-f]{64})\b", cells[3])
        )
        paths = [
            v
            for v in BACKTICK.findall("|".join(cells[:4]))
            if v.startswith(("docs/", "tests/", "src/", "tools/", ".ai/"))
        ]
        assert paths and all((ROOT / p).exists() for p in paths)
    assert (
        all(s in text for s in ("## 阶段二总验收", "741790f14ccdc79748a1c83a83536c88fd6095bd"))
        and "pending final run" not in text
    )
    assert all(
        s in index
        for s in (
            *ids,
            "not current approval",
            "current HEAD approval",
            "`TASK-0028` H1",
            "must not be reported as current merge-ready",
            "`merge_readiness: reverification_required`",
            "bootstrap 自举例外",
            "741790f14ccdc79748a1c83a83536c88fd6095bd",
        )
    )
    assert "current action-authorized" not in index and "<CURRENT-TASK>" not in index
    for rel, dg in {
        ".ai/tasks/TASK-0028/evidence-h1-b7c7fb4a.json": (
            "4fc5729ef5e40f468b8966e35696a84e47b2de05e363d517293ac9e2f9823662"
        ),
        (
            ".ai/tasks/TASK-0028/action-use-"
            "5a3071cd2e446dea89d5b8acb5c6c26399cf69a4ba141da0f3995706bfa28020.md"
        ): "3d420bb8ec5845287744b6e19b1890997dba58fdfab158803a84a0bcf86eff94",
    }.items():
        assert hashlib.sha256((ROOT / rel).read_bytes()).hexdigest() == dg and dg in index
    sc = yaml.safe_load((ROOT / ".ai/tasks/TASK-0028/task.yaml").read_text(encoding="utf-8"))[
        "subject_commit"
    ]
    assert sc == "cb1e15b547a8280ddf7b7515f45367aec14aa490" and sc in index
    for doc in (PHASE_TWO_MATRIX, PHASE_TWO_INDEX):
        ps = [
            v
            for v in BACKTICK.findall(doc.read_text(encoding="utf-8"))
            if v.startswith(("docs/", "tests/", "src/", "tools/", ".ai/")) and "*" not in v
        ]
        assert ps and all((ROOT / p).exists() for p in ps)


def test_phase_two_closeout_and_quality_replay_docs() -> None:
    design, plan, ch12 = (
        PHASE_TWO_DESIGN.read_text(encoding="utf-8"),
        PHASE_TWO_PLAN.read_text(encoding="utf-8"),
        CHAPTER_TWELVE.read_text(encoding="utf-8"),
    )
    assert "状态：completed（历史设计；" in design and "状态：completed（历史实施目录；" in plan
    assert "状态：proposed" not in design and "状态：proposed" not in plan
    assert (
        "这是 H2 投影时的历史事实" in ch12
        and "Chapter 13 exits 与阶段二总验收均已完成" in ch12
        and ch12.count("[阶段二验收报告](phase-02-acceptance-report.md)") == 2
    )

    qs = QUICKSTART.read_text(encoding="utf-8")
    replay, index = qs.split("## 阶段二基线重放", 1)[1], PHASE_TWO_INDEX.read_text(encoding="utf-8")
    unsafe = (
        "python -m pytest --cov=aiflow --cov-branch --cov-report=term-missing --cov-fail-under=85"
    )
    assert all(
        s in qs
        for s in (
            "Join-Path ([System.IO.Path]::GetTempPath()) $runId",
            "$env:COVERAGE_FILE = $coverageFile",
            '--cov-report="xml:$coverageXml"',
            "Remove-Item Env:COVERAGE_FILE -ErrorAction SilentlyContinue",
            "uv pip check --python .\\.venv\\Scripts\\python.exe",
            "uv pip check --python .venv/bin/python",
        )
    )
    assert (
        qs.count(".\\.venv\\Scripts\\python.exe -m pip check") == 1
        and qs.count(".venv/bin/python -m pip check") == 1
    )
    assert all(
        s in replay
        for s in (
            "--cov=aiflow --cov-branch",
            "tools/ci/check_coverage.py --run-dir $runDir --base $baseCommit",
            "coverage-core.xml",
            "核心域须",
            "总分支覆盖率不低于 85%",
            "变更覆盖率不低于 90%",
            ".\\.venv\\Scripts\\python.exe -m mypy\n",
        )
    )
    assert all(
        s not in replay
        for s in (
            "--cov=tools/analysis",
            "coverage-analysis.xml",
            "-m mypy src",
            "mypy src tools/analysis",
        )
    )
    assert unsafe not in qs and unsafe not in index
    assert all(
        s in index
        for s in (
            "../operations/quickstart.md#阶段二基线重放",
            "`COVERAGE_FILE`",
            "显式 XML 路径",
            "`diff-cover` 变更覆盖率 90%",
        )
    )
    assert all(
        s in plan
        for s in (
            "历史命令提示",
            "../../operations/quickstart.md#阶段二基线重放",
            "不应直接执行其中未隔离",
        )
    )
