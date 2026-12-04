"""CLI error boundaries keep machine output useful without exposing internal details."""

from __future__ import annotations

import io
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from aiflow import cli
from aiflow.classification_service import classify_task
from aiflow.contracts import schema_directory_context
from aiflow.errors import AiflowError, StorageError
from aiflow.facts_service import record_risk_facts
from aiflow.gate import GateDecision
from aiflow.review_service import build_review_context, record_review
from aiflow.status_service import StatusSummary, TaskListEntry, TaskListReport
from aiflow.task_service import freeze_task, start_task
from tests._support import run_git

PROJECT_ROOT = Path(__file__).resolve().parents[2]
UNICODE_PAYLOAD = "中文目标 🎯"
JSON_COMMANDS = [
    ("status", "TASK-0001"),
    ("advise", "TASK-0001"),
    ("gate", "TASK-0001"),
    ("review", "show", "TASK-0001"),
]


def _summary(goal: str = UNICODE_PAYLOAD) -> StatusSummary:
    return StatusSummary(
        task_id="TASK-0001",
        goal=goal,
        repository_id="123e4567-e89b-42d3-a456-426614174000",
        current_state="NEW",
        merge_readiness="not_applicable",
        route="REVIEW",
        verification_level="V1",
        next_events=(),
        missing_conditions=(),
        base_commit="0" * 40,
        subject_commit="0" * 40,
        observed_head="0" * 40,
        worktree_dirty=False,
        dirty_paths=(),
        classification="fresh",
        approvals="not_available",
        evidence="not_available",
    )


@pytest.mark.parametrize("command", JSON_COMMANDS)
@pytest.mark.parametrize("fmt_args", [("--format", "json"), ("--format=json",)])
def test_json_domain_failure_emits_only_code_and_message(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    command: tuple[str, ...],
    fmt_args: tuple[str, ...],
) -> None:
    def fail(*_a: object) -> int:
        raise StorageError(
            "Could not read task document",
            code="STORAGE_READ_FAILED",
            details={"private": "private-detail-marker", "unserializable": object()},
        ) from RuntimeError("private-cause-marker")

    monkeypatch.setattr(cli, "resolve_repository_root", lambda _cwd: tmp_path)
    monkeypatch.setattr(cli, "_dispatch", fail)
    assert cli.main([*command, *fmt_args]) == 1
    cap = capsys.readouterr()
    assert (
        cap.out == ""
        and cap.err.endswith("\n")
        and "private-" not in cap.err
        and "Traceback" not in cap.err
    )
    assert json.loads(cap.err) == {
        "code": "STORAGE_READ_FAILED",
        "message": "Could not read task document",
    }


@pytest.mark.parametrize("command", JSON_COMMANDS)
def test_json_repository_failure_uses_parsed_format(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], command: tuple[str, ...]
) -> None:
    monkeypatch.setattr(
        cli,
        "resolve_repository_root",
        lambda _cwd: (_ for _ in ()).throw(
            AiflowError(
                "Could not resolve repository root",
                code="GIT_REPOSITORY_ROOT_INVALID",
                details={"path": "private-marker"},
            )
        ),
    )
    assert cli.main([*command, "--format", "json"]) == 1
    cap = capsys.readouterr()
    assert cap.out == "" and json.loads(cap.err) == {
        "code": "GIT_REPOSITORY_ROOT_INVALID",
        "message": "Could not resolve repository root",
    }


@pytest.mark.parametrize("command", JSON_COMMANDS)
@pytest.mark.parametrize("fmt_args", [(), ("--format", "text")])
def test_text_domain_failure_retains_existing_contract(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    command: tuple[str, ...],
    fmt_args: tuple[str, ...],
) -> None:
    monkeypatch.setattr(cli, "resolve_repository_root", lambda _cwd: tmp_path)
    monkeypatch.setattr(
        cli,
        "_dispatch",
        lambda *_a: (_ for _ in ()).throw(
            AiflowError("Readable domain failure", details={"secret": "private-detail-marker"})
        ),
    )
    assert cli.main([*command, *fmt_args]) == 1
    cap = capsys.readouterr()
    assert cap.out == "" and cap.err == "Readable domain failure\n"


@pytest.mark.parametrize(
    ("command", "filename"),
    [
        (("status", "TASK-0001"), "task.yaml"),
        (("advise", "TASK-0001"), "task.yaml"),
        (("gate", "TASK-0001"), "task.yaml"),
        (("review", "show", "TASK-0001"), "reviews/REV-0001-r0001.json"),
    ],
)
@pytest.mark.parametrize("format_name", ["text", "json"])
def test_non_utf8_task_input_reports_safe_failure_without_mutation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    command: tuple[str, ...],
    filename: str,
    format_name: str,
) -> None:
    p = tmp_path / ".ai/tasks/TASK-0001" / filename
    p.parent.mkdir(parents=True)
    p.write_bytes(b"private-document-marker\xff")
    before = {i.relative_to(tmp_path): i.read_bytes() for i in tmp_path.rglob("*") if i.is_file()}
    monkeypatch.setattr(cli, "resolve_repository_root", lambda _cwd: tmp_path)
    assert cli.main([*command, "--format", format_name]) == 1
    cap = capsys.readouterr()
    assert (
        cap.out == ""
        and "private-document-marker" not in cap.err
        and str(tmp_path) not in cap.err
        and "Traceback" not in cap.err
    )
    if format_name == "json":
        assert json.loads(cap.err) == {
            "code": "STORAGE_READ_FAILED",
            "message": "Could not read task document",
        }
    else:
        assert cap.err == "Could not read task document\n"
    assert {
        i.relative_to(tmp_path): i.read_bytes() for i in tmp_path.rglob("*") if i.is_file()
    } == before


@pytest.mark.parametrize(
    "arguments",
    [
        ["status", "--format", "json"],
        ["advise", "--format", "json"],
        ["review", "show", "--format", "json"],
        ["gate", "TASK-0001", "--format", "invalid"],
        ["start", "--format", "json"],
    ],
)
def test_invalid_arguments_keep_argparse_text_and_exit_two(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], arguments: list[str]
) -> None:
    monkeypatch.setattr(
        cli, "resolve_repository_root", lambda _cwd: pytest.fail("must not resolve root")
    )
    with pytest.raises(SystemExit) as caught:
        cli.main(arguments)
    cap = capsys.readouterr()
    assert (
        caught.value.code == 2
        and cap.out == ""
        and "usage:" in cap.err
        and "error:" in cap.err
        and "Traceback" not in cap.err
    )


def test_json_success_and_unexpected_fault_contracts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(cli, "resolve_repository_root", lambda _cwd: tmp_path)
    monkeypatch.setattr(
        cli,
        "summarize_task",
        lambda *_a: SimpleNamespace(
            to_json=lambda: '{"task_id": "TASK-0001", "current_state": "CREATED"}'
        ),
    )
    assert cli.main(["status", "TASK-0001", "--format", "json"]) == 0
    assert capsys.readouterr().out == '{"task_id": "TASK-0001", "current_state": "CREATED"}\n'

    for passed in (False, True):
        dec = GateDecision("TASK-0001", passed, "REVIEW", "V1", (), ())
        monkeypatch.setattr(cli, "evaluate_gate", lambda *_a, **_kw: dec)
        assert cli.main(["gate", "TASK-0001", "--format", "json"]) == (0 if passed else 2)
        assert json.loads(capsys.readouterr().out) == dec.to_dict()

    assert cli.main(["review", "show", "TASK-0001", "--format", "json"]) == 0
    assert json.loads(capsys.readouterr().out) == {"task_id": "TASK-0001", "reviews": []}

    monkeypatch.setattr(
        cli,
        "_dispatch",
        lambda *_a: (_ for _ in ()).throw(RuntimeError("unexpected implementation fault")),
    )
    with pytest.raises(RuntimeError, match="unexpected implementation fault"):
        cli.main(["status", "TASK-0001", "--format", "json"])
    cap = capsys.readouterr()
    assert cap.out == cap.err == ""


def test_stdout_json_commands_escape_non_ascii_and_round_trip(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(cli, "resolve_repository_root", lambda _cwd: tmp_path)
    monkeypatch.setattr(cli, "summarize_task", lambda *_a: _summary())
    assert cli.main(["status", "TASK-0001", "--format", "json"]) == 0
    assert json.loads(capsys.readouterr().out)["goal"] == UNICODE_PAYLOAD

    monkeypatch.setattr(
        cli,
        "evaluate_gate",
        lambda *_a, **_kw: GateDecision("TASK-0001", True, "REVIEW", "V1", (UNICODE_PAYLOAD,), ()),
    )
    assert cli.main(["gate", "TASK-0001", "--format", "json"]) == 0
    assert json.loads(capsys.readouterr().out)["reason_codes"] == [UNICODE_PAYLOAD]

    monkeypatch.setattr(cli, "advise_task", lambda *_a: {"goal": UNICODE_PAYLOAD})
    assert cli.main(["advise", "TASK-0001", "--format", "json"]) == 0
    assert json.loads(capsys.readouterr().out)["goal"] == UNICODE_PAYLOAD

    monkeypatch.setattr(
        cli,
        "list_review_records",
        lambda *_a, **_kw: (
            {
                "review_id": "REV-0001",
                "revision": 1,
                "review_stage": "design",
                "outcome": "APPROVE",
                "summary": UNICODE_PAYLOAD,
            },
        ),
    )
    assert cli.main(["review", "show", "TASK-0001", "--format", "json"]) == 0
    assert json.loads(capsys.readouterr().out)["reviews"][0]["summary"] == UNICODE_PAYLOAD

    monkeypatch.setattr(
        cli, "build_review_context", lambda *_a: {"task_id": "TASK-0001", "goal": UNICODE_PAYLOAD}
    )
    assert cli.main(["review", "context", "TASK-0001", "--stage", "design"]) == 0
    out = capsys.readouterr().out
    assert out.isascii() and json.loads(out)["goal"] == UNICODE_PAYLOAD


@pytest.fixture(scope="module")
def unicode_task_repository(tmp_path_factory: pytest.TempPathFactory) -> Path:
    repo = tmp_path_factory.mktemp("cli-json-ascii-pipes")
    run_git(repo, "init", "-b", "main")
    ai = repo / ".ai"
    ai.mkdir()
    for folder in ("schemas", "policy", "templates"):
        shutil.copytree(PROJECT_ROOT / ".ai" / folder, ai / folder)
    (ai / "repository-id").write_text("123e4567-e89b-42d3-a456-426614174000\n", encoding="utf-8")
    (repo / "README.md").write_text("seed\n", encoding="utf-8")
    run_git(repo, "add", ".ai", "README.md")
    run_git(
        repo,
        "-c",
        "user.name=AI Flow Tests",
        "-c",
        "user.email=aiflow@example.invalid",
        "commit",
        "-m",
        "initial",
    )

    facts = {
        "scope": {"clear": True},
        "impact": {"level": "low"},
        "protections": {"verified_backup": True, "dry_run": True},
        "verification": {"automatic": True, "tools_missing": False},
        "impact_categories": ["documentation"],
        "controlled_actions": [],
        "business_direction_count": 1,
        "change_characteristics": {
            "mechanical": False,
            "behavior_changed": True,
            "code_modified": True,
            "interaction_scope": "cross_module",
            "regression_risk": True,
            "error_detectability": "high",
        },
        "verification_requirements": {
            "acceptance_required": False,
            "integration_required": False,
            "targeted_mutation_required": False,
            "independent_verifier_required": False,
        },
        "reversibility": "reversible",
        "external_side_effects": [],
        "permission_requirements": [],
    }
    facts_file = repo.parent / "unicode-facts.json"
    facts_file.write_text(json.dumps(facts), encoding="utf-8")
    with schema_directory_context(ai / "schemas"):
        tid = start_task(
            repo,
            objective=UNICODE_PAYLOAD,
            allowed_scope=("src/aiflow/cli.py",),
            forbidden_actions=(),
        ).task_id
        (ai / "tasks" / tid / "spec.md").write_text(
            f"# Task Specification\n\n## 目标\n{UNICODE_PAYLOAD}\n\n"
            "## 范围\nsrc/aiflow/cli.py\n\n## 非目标\n无\n\n## 验收条件\n通过测试\n\n"
            "## 禁止动作\n无\n\n## 错误行为\n失败退出\n\n## 回滚\ngit revert\n",
            encoding="utf-8",
        )
        record_risk_facts(
            repo, tid, decision_unit_id="DU-001", input_path=facts_file, actor="author"
        )
        classify_task(repo, tid, actor="author")
        freeze_task(repo, tid, actor="author")
        ctx = build_review_context(repo, tid, "design")
        rfile = repo.parent / "unicode-review.json"
        rfile.write_text(
            json.dumps(
                {
                    "schema_version": "1.0",
                    "review_id": "REV-0001",
                    "review_stage": "design",
                    "recorded_at": "2026-11-28T06:00:00Z",
                    "context_sha256": ctx["context_sha256"],
                    "outcome": "APPROVE",
                    "summary": UNICODE_PAYLOAD,
                    "findings": [],
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        record_review(repo, tid, input_path=rfile, actor="reviewer")
    return repo


@pytest.mark.parametrize("encoding", ["cp1252", "gbk", "utf-8"])
def test_default_text_output_escapes_unencodable_chars(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, encoding: str
) -> None:
    exp = UNICODE_PAYLOAD.encode(encoding, errors="backslashreplace").decode(encoding)
    monkeypatch.setattr(cli, "resolve_repository_root", lambda _cwd: tmp_path)

    def run_streams(argv: list[str]) -> tuple[int, bytes, bytes]:
        out_r, err_r = io.BytesIO(), io.BytesIO()
        monkeypatch.setattr(
            sys,
            "stdout",
            io.TextIOWrapper(out_r, encoding=encoding, newline="\n", write_through=True),
        )
        monkeypatch.setattr(
            sys,
            "stderr",
            io.TextIOWrapper(err_r, encoding=encoding, newline="\n", write_through=True),
        )
        return cli.main(argv), out_r.getvalue(), err_r.getvalue()

    tlist = TaskListReport(
        repository_id="123e4567-e89b-42d3-a456-426614174000",
        include_merged=False,
        states=(),
        counts_by_state={"NEW": 1},
        incomplete_tasks=(),
        logs_only_tasks=(),
        tasks=(
            TaskListEntry(
                "TASK-0001",
                "NEW",
                UNICODE_PAYLOAD,
                "codex/test",
                "2026-11-28T06:00:00Z",
                "2026-11-28T06:00:00Z",
            ),
        ),
    )
    monkeypatch.setattr(cli, "list_tasks", lambda *_a, **_kw: tlist)
    code, out, err = run_streams(["list"])
    assert code == 0 and err == b"" and exp in out.decode(encoding)

    monkeypatch.setattr(cli, "summarize_task", lambda *_a: _summary())
    code, out, err = run_streams(["status", "TASK-0001"])
    assert code == 0 and out.decode(encoding).startswith(f"Task: TASK-0001\nGoal: {exp}\n")

    monkeypatch.setattr(cli, "advise_task", lambda *_a: {"goal": UNICODE_PAYLOAD})
    monkeypatch.setattr(cli, "format_advisory_text", lambda r: f"Goal: {r['goal']}")
    code, out, err = run_streams(["advise", "TASK-0001"])
    assert code == 0 and out.decode(encoding) == f"Goal: {exp}\n"

    monkeypatch.setattr(
        cli,
        "evaluate_gate",
        lambda *_a, **_kw: GateDecision("TASK-0001", False, "REVIEW", "V1", (UNICODE_PAYLOAD,), ()),
    )
    code, out, err = run_streams(["gate", "TASK-0001"])
    assert code == 2 and f"Reasons: {exp}\n" in out.decode(encoding)

    monkeypatch.setattr(
        cli,
        "list_review_records",
        lambda *_a, **_kw: (
            {
                "review_id": "REV-0001",
                "revision": 1,
                "review_stage": UNICODE_PAYLOAD,
                "outcome": "APPROVE",
            },
        ),
    )
    code, out, err = run_streams(["review", "show", "TASK-0001"])
    assert code == 0 and out.decode(encoding) == f"REV-0001 r0001 {exp} APPROVE\n"

    monkeypatch.setattr(
        cli,
        "_dispatch",
        lambda *_a: (_ for _ in ()).throw(AiflowError(f"Domain failure: {UNICODE_PAYLOAD}")),
    )
    code, out, err = run_streams(["status", "TASK-0001"])
    assert code == 1 and out == b"" and err.decode(encoding) == f"Domain failure: {exp}\n"


@pytest.mark.parametrize("encoding", ["cp1252", "gbk", "utf-8"])
def test_cli_pipe_encodings_preserve_ascii_json_and_escaped_text(
    unicode_task_repository: Path, encoding: str
) -> None:
    env = {**os.environ, "PYTHONPATH": str(PROJECT_ROOT / "src"), "PYTHONIOENCODING": encoding}
    env.pop("PYTHONUTF8", None)
    exp = UNICODE_PAYLOAD.encode(encoding, errors="backslashreplace").decode(encoding)

    def _run_py(*args: str, code: int = 0, module: bool = True) -> tuple[bytes, bytes]:
        cmd = [sys.executable, *(["-m", "aiflow", *args] if module else ["-c", *args])]
        res = subprocess.run(
            cmd, cwd=unicode_task_repository, env=env, capture_output=True, check=False, timeout=30
        )
        assert res.returncode == code, res.stderr.decode(encoding, errors="replace")
        assert b"UnicodeEncodeError" not in res.stderr
        return res.stdout, res.stderr

    if encoding != "utf-8":
        dec = {}
        for args, code in [
            (("status", "TASK-0001", "--format", "json"), 0),
            (("advise", "TASK-0001", "--format", "json"), 0),
            (("gate", "TASK-0001", "--format", "json"), 2),
            (("review", "show", "TASK-0001", "--format", "json"), 0),
            (("review", "context", "TASK-0001", "--stage", "design"), 0),
        ]:
            out, err = _run_py(*args, code=code)
            assert err == b"" and out.decode(encoding).isascii()
            dec[args[0] if args[0] != "review" else f"review_{args[1]}"] = json.loads(
                out.decode(encoding)
            )
        assert (
            dec["status"]["goal"]
            == dec["review_show"]["reviews"][0]["summary"]
            == dec["review_context"]["content"]["goal"]
            == UNICODE_PAYLOAD
        )

    txt = {}
    for args, code in [
        (("list",), 0),
        (("status", "TASK-0001"), 0),
        (("advise", "TASK-0001"), 0),
        (("gate", "TASK-0001"), 2),
        (("review", "show", "TASK-0001"), 0),
    ]:
        out, err = _run_py(*args, code=code)
        assert err == b""
        txt[args[0] if args[0] != "review" else f"review_{args[1]}"] = out.decode(
            encoding, errors="strict"
        )
    assert exp in txt["list"] and f"Goal: {exp}" in txt["status"] and "TASK-0001" in txt["advise"]
    assert "Gate: REJECT" in txt["gate"] and "REV-0001 r0001 design APPROVE" in txt["review_show"]

    err_msg = repr(f"Domain failure: {UNICODE_PAYLOAD}")
    err_script = (
        "import sys; from aiflow import cli, errors; "
        f"cli._dispatch = lambda *_: (_ for _ in ()).throw(errors.AiflowError({err_msg})); "
        "sys.exit(cli.main(['status', 'TASK-0001']))"
    )
    out, err = _run_py(err_script, code=1, module=False)
    assert out == b"" and err.decode(encoding, errors="strict").splitlines() == [
        f"Domain failure: {exp}"
    ]
