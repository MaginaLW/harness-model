"""CLI error boundaries keep machine output useful without exposing internal details."""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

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
from tests.e2e.scenario_support import DEFAULT_REPO_ID, populate_test_repo

PROJECT_ROOT = Path(__file__).resolve().parents[2]
UNICODE_PAYLOAD = "中文目标 🎯"
JSON_COMMANDS = [
    ("status", "TASK-0001"),
    ("advise", "TASK-0001"),
    ("gate", "TASK-0001"),
    ("review", "show", "TASK-0001"),
]


def _summary(goal: str = UNICODE_PAYLOAD) -> StatusSummary:
    z = "0" * 40
    return StatusSummary(
        "TASK-0001",
        goal,
        DEFAULT_REPO_ID,
        "NEW",
        "not_applicable",
        "REVIEW",
        "V1",
        (),
        (),
        z,
        z,
        z,
        False,
        (),
        "fresh",
        "not_available",
        "not_available",
    )


def _throw(exc: Exception) -> Any:
    return lambda *_a, **_kw: (_ for _ in ()).throw(exc)


@pytest.mark.parametrize("command", JSON_COMMANDS)
def test_domain_and_repository_failures_and_fmt(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    command: tuple[str, ...],
) -> None:
    def fail(*_a: object) -> int:
        raise StorageError(
            "Could not read task document", code="STORAGE_READ_FAILED", details={"private": "p"}
        )

    monkeypatch.setattr(cli, "resolve_repository_root", lambda _cwd: tmp_path)
    monkeypatch.setattr(cli, "_dispatch", fail)
    for fmt in (("--format", "json"), ("--format=json",)):
        assert cli.main([*command, *fmt]) == 1
        cap = capsys.readouterr()
        assert (
            cap.out == ""
            and "Traceback" not in cap.err
            and json.loads(cap.err)
            == {"code": "STORAGE_READ_FAILED", "message": "Could not read task document"}
        )

    monkeypatch.setattr(
        cli, "_dispatch", _throw(AiflowError("Readable failure", details={"s": "private"}))
    )
    for fmt in ((), ("--format", "text")):
        assert cli.main([*command, *fmt]) == 1 and capsys.readouterr().err == "Readable failure\n"

    err = AiflowError("Root invalid", code="GIT_REPOSITORY_ROOT_INVALID", details={"path": "p"})
    monkeypatch.setattr(cli, "resolve_repository_root", _throw(err))
    assert cli.main([*command, "--format", "json"]) == 1
    assert json.loads(capsys.readouterr().err) == {
        "code": "GIT_REPOSITORY_ROOT_INVALID",
        "message": "Root invalid",
    }


@pytest.mark.parametrize(
    ("command", "filename"),
    [
        (("status", "TASK-0001"), "task.yaml"),
        (("advise", "TASK-0001"), "task.yaml"),
        (("gate", "TASK-0001"), "task.yaml"),
        (("review", "show", "TASK-0001"), "reviews/REV-0001-r0001.json"),
    ],
)
@pytest.mark.parametrize("fmt", ["text", "json"])
def test_non_utf8_task_input_reports_safe_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    command: tuple[str, ...],
    filename: str,
    fmt: str,
) -> None:
    p = tmp_path / ".ai/tasks/TASK-0001" / filename
    p.parent.mkdir(parents=True)
    p.write_bytes(b"private-document-marker\xff")
    before = {i.relative_to(tmp_path): i.read_bytes() for i in tmp_path.rglob("*") if i.is_file()}
    monkeypatch.setattr(cli, "resolve_repository_root", lambda _cwd: tmp_path)
    assert cli.main([*command, "--format", fmt]) == 1
    cap = capsys.readouterr()
    assert cap.out == "" and "private-document-marker" not in cap.err and "Traceback" not in cap.err
    if fmt == "json":
        assert json.loads(cap.err) == {
            "code": "STORAGE_READ_FAILED",
            "message": "Could not read task document",
        }
    else:
        assert cap.err == "Could not read task document\n"
    assert {
        i.relative_to(tmp_path): i.read_bytes() for i in tmp_path.rglob("*") if i.is_file()
    } == before


def test_invalid_arguments_json_success_and_unicode_escape(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(
        cli, "resolve_repository_root", lambda _c: pytest.fail("must not resolve root")
    )
    for args in (["status", "--format", "json"], ["gate", "TASK-0001", "--format", "invalid"]):
        with pytest.raises(SystemExit) as caught:
            cli.main(args)
        assert caught.value.code == 2 and "usage:" in capsys.readouterr().err

    monkeypatch.setattr(cli, "resolve_repository_root", lambda _cwd: tmp_path)
    monkeypatch.setattr(cli, "summarize_task", lambda *_a: _summary())
    assert cli.main(["status", "TASK-0001", "--format", "json"]) == 0
    assert json.loads(capsys.readouterr().out)["goal"] == UNICODE_PAYLOAD

    dec = GateDecision("TASK-0001", True, "REVIEW", "V1", (UNICODE_PAYLOAD,), ())
    monkeypatch.setattr(cli, "evaluate_gate", lambda *_a, **_kw: dec)
    assert cli.main(["gate", "TASK-0001", "--format", "json"]) == 0
    assert json.loads(capsys.readouterr().out) == dec.to_dict()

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

    monkeypatch.setattr(cli, "_dispatch", _throw(RuntimeError("unexpected fault")))
    with pytest.raises(RuntimeError, match="unexpected fault"):
        cli.main(["status", "TASK-0001", "--format", "json"])


def test_json_error_stderr_escapes_non_ascii(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    err = AiflowError(UNICODE_PAYLOAD, code="CLI_UNICODE_FAILURE")
    monkeypatch.setattr(cli, "resolve_repository_root", lambda _cwd: tmp_path)
    monkeypatch.setattr(cli, "_dispatch", _throw(err))

    assert cli.main(["status", "TASK-0001", "--format", "json"]) == 1
    cap = capsys.readouterr()
    assert cap.out == "" and cap.err.isascii()
    assert cap.err == json.dumps({"code": "CLI_UNICODE_FAILURE", "message": UNICODE_PAYLOAD}) + "\n"
    assert json.loads(cap.err) == {"code": "CLI_UNICODE_FAILURE", "message": UNICODE_PAYLOAD}


@pytest.fixture(scope="module")
def unicode_task_repository(tmp_path_factory: pytest.TempPathFactory) -> Path:
    repo = populate_test_repo(tmp_path_factory.mktemp("cli-json-ascii-pipes"))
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
        "verification_requirements": dict.fromkeys(
            (
                "acceptance_required",
                "integration_required",
                "targeted_mutation_required",
                "independent_verifier_required",
            ),
            False,
        ),
        "reversibility": "reversible",
        "external_side_effects": [],
        "permission_requirements": [],
    }
    facts_file = repo.parent / "unicode-facts.json"
    facts_file.write_text(json.dumps(facts), encoding="utf-8")
    with schema_directory_context(repo / ".ai/schemas"):
        tid = start_task(
            repo,
            objective=UNICODE_PAYLOAD,
            allowed_scope=("src/aiflow/cli.py",),
            forbidden_actions=(),
        ).task_id
        (repo / ".ai/tasks" / tid / "spec.md").write_text(
            f"# Task Specification\n\n## 目标\n{UNICODE_PAYLOAD}\n\n## 范围\nsrc/aiflow/cli.py\n\n"
            "## 非目标\n无\n\n## 验收条件\n通过测试\n\n"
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
        repository_id=DEFAULT_REPO_ID,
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
    assert run_streams(["list"])[0] == 0

    monkeypatch.setattr(cli, "summarize_task", lambda *_a: _summary())
    code, out, _ = run_streams(["status", "TASK-0001"])
    assert code == 0 and out.decode(encoding).startswith(f"Task: TASK-0001\nGoal: {exp}\n")

    monkeypatch.setattr(cli, "advise_task", lambda *_a: {"goal": UNICODE_PAYLOAD})
    monkeypatch.setattr(cli, "format_advisory_text", lambda r: f"Goal: {r['goal']}")
    assert run_streams(["advise", "TASK-0001"])[1].decode(encoding) == f"Goal: {exp}\n"

    monkeypatch.setattr(
        cli,
        "evaluate_gate",
        lambda *_a, **_kw: GateDecision("TASK-0001", False, "REVIEW", "V1", (UNICODE_PAYLOAD,), ()),
    )
    code, out, _ = run_streams(["gate", "TASK-0001"])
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
    assert (
        run_streams(["review", "show", "TASK-0001"])[1].decode(encoding)
        == f"REV-0001 r0001 {exp} APPROVE\n"
    )

    monkeypatch.setattr(cli, "_dispatch", _throw(AiflowError(f"Domain failure: {UNICODE_PAYLOAD}")))
    assert run_streams(["status", "TASK-0001"])[2].decode(encoding) == f"Domain failure: {exp}\n"


@pytest.mark.parametrize("encoding", ["cp1252", "utf-8"])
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
        assert res.returncode == code and b"UnicodeEncodeError" not in res.stderr
        return res.stdout, res.stderr

    for args, code in [
        (("status", "TASK-0001", "--format", "json"), 0),
        (("review", "show", "TASK-0001", "--format", "json"), 0),
    ]:
        out, err = _run_py(*args, code=code)
        assert err == b"" and out.decode(encoding).isascii()

    for args, code, needle in [
        (("list",), 0, exp),
        (("status", "TASK-0001"), 0, f"Goal: {exp}"),
        (("gate", "TASK-0001"), 2, "Gate: REJECT"),
        (("review", "show", "TASK-0001"), 0, "REV-0001 r0001 design APPROVE"),
    ]:
        out, err = _run_py(*args, code=code)
        assert err == b"" and needle in out.decode(encoding, errors="strict")

    err_msg = repr(f"Domain failure: {UNICODE_PAYLOAD}")
    err_script = (
        f"import sys; from aiflow import cli, errors; "
        f"cli._dispatch = lambda *_: (_ for _ in ()).throw(errors.AiflowError({err_msg})); "
        f"sys.exit(cli.main(['status', 'TASK-0001']))"
    )
    out, err = _run_py(err_script, code=1, module=False)
    assert out == b"" and err.decode(encoding, errors="strict").splitlines() == [
        f"Domain failure: {exp}"
    ]


@pytest.mark.parametrize("encoding", ["utf-8", "cp1252", "gbk", "cp037", "utf-7"])
@pytest.mark.parametrize("text", [UNICODE_PAYLOAD, "café+1", "中文目标+1"])
def test_observe_compact_json_encoding_contract(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    encoding: str,
    text: str,
) -> None:
    payload = {"task_id": "TASK-0001", "summary": text}
    fake_obs = SimpleNamespace(decision=SimpleNamespace(execution_allowed=False))
    monkeypatch.setattr(cli, "resolve_repository_root", lambda _cwd: tmp_path)
    monkeypatch.setattr("aiflow.initialization.require_initialization_ready", lambda _root: None)
    monkeypatch.setattr(cli, "run_observation_file", lambda *_a, **_kw: fake_obs)
    monkeypatch.setattr(cli, "serialize_observation_result", lambda _obs: payload)

    out_buf, err_buf = io.BytesIO(), io.BytesIO()
    monkeypatch.setattr(
        sys,
        "stdout",
        io.TextIOWrapper(out_buf, encoding=encoding, newline="\n", write_through=True),
    )
    monkeypatch.setattr(
        sys,
        "stderr",
        io.TextIOWrapper(err_buf, encoding=encoding, newline="\n", write_through=True),
    )

    code = cli.main(["observe", "TASK-0001", "--input", "obs.json", "--mode", "dry-run"])
    assert code == 2 and err_buf.getvalue() == b""
    raw = out_buf.getvalue()
    if encoding == "utf-8":
        expected = (
            json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode(
                "utf-8"
            )
            + b"\n"
        )
    else:
        expected = (
            json.dumps(payload, ensure_ascii=True, sort_keys=True, separators=(",", ":")).encode(
                "ascii"
            )
            + b"\n"
        )
        assert raw.isascii()
    assert raw == expected
    assert json.loads(raw) == payload


def test_write_compact_json_text_only_and_unknown_codec_streams() -> None:
    payload = {"task_id": "TASK-0001", "summary": UNICODE_PAYLOAD}

    mem = io.StringIO()
    cli._write_compact_json(payload, stream=mem)
    assert mem.getvalue() == (
        json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n"
    )

    class _UnknownEncodingStringIO(io.StringIO):
        encoding = "unknown-codec-for-test"

    unknown_stream = _UnknownEncodingStringIO()
    cli._write_compact_json(payload, stream=unknown_stream)
    expected_ascii = (
        json.dumps(payload, ensure_ascii=True, sort_keys=True, separators=(",", ":")) + "\n"
    )
    assert unknown_stream.getvalue() == expected_ascii
    assert json.loads(unknown_stream.getvalue()) == payload


def test_observe_missing_args_survives_unknown_stderr_codec(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _UnknownEncodingStringIO(io.StringIO):
        encoding = "unknown-codec-for-test"

    out_stream = io.StringIO()
    err_stream = _UnknownEncodingStringIO()
    monkeypatch.setattr(cli, "resolve_repository_root", lambda _cwd: tmp_path)
    monkeypatch.setattr("aiflow.initialization.require_initialization_ready", lambda _root: None)
    monkeypatch.setattr(sys, "stdout", out_stream)
    monkeypatch.setattr(sys, "stderr", err_stream)

    assert cli.main(["observe"]) == 1
    assert out_stream.getvalue() == ""
    assert err_stream.getvalue() == "Observation task, input and mode are required\n"
