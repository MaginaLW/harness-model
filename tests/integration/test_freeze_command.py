"""Integration coverage for explicit specification freezing."""

from __future__ import annotations

from pathlib import Path

import pytest

from aiflow.cli import main
from aiflow.storage import resolve_task_path
from aiflow.task_service import load_task_record, specification_is_current, transition_task_record
from tests.e2e.scenario_support import create_test_repo, start_task_cli

VALID_SPEC = (
    "# Task Specification\n\n## 目标\n\n交付。\n\n## 范围\n\n仅修改本地文件。\n\n"
    "## 非目标\n\n无外部动作。\n\n## 验收条件\n\n- 运行定向测试并得到通过结果。\n\n"
    "## 禁止动作\n\n不得推送。\n\n## 错误行为\n\n拒绝。\n\n## 回滚\n\n恢复。\n"
)


def _prepare(tmp_path: Path, mp: pytest.MonkeyPatch, *, state: str = "NEW") -> Path:
    repo = create_test_repo(tmp_path / "repository")
    start_task_cli(repo, mp)
    resolve_task_path(repo, "TASK-0001", "spec.md").write_bytes(
        VALID_SPEC.replace("\n", "\r\n").encode("utf-8")
    )
    if state != "NEW":
        transition_task_record(
            repo,
            "TASK-0001",
            target_state="CLASSIFIED",
            event_type="classification_recorded",
            actor="c",
            payload={},
            satisfied_preconditions={"classification_available"},
        )
        if state != "CLASSIFIED":
            ev = {
                "WAITING_FOR_ASK": "ask_required",
                "WAITING_FOR_SPEC_REVIEW": "spec_review_required",
                "READY_TO_IMPLEMENT": "implementation_ready",
            }[state]
            transition_task_record(
                repo,
                "TASK-0001",
                target_state=state,
                event_type=ev,
                actor="c",
                payload={},
                satisfied_preconditions={"classification_route_selected"},
            )
    return repo


def test_freeze_records_digest_without_changing_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for state in ("NEW", "CLASSIFIED", "WAITING_FOR_SPEC_REVIEW", "READY_TO_IMPLEMENT"):
        repo = _prepare(tmp_path / state, monkeypatch, state=state)
        before = load_task_record(repo, "TASK-0001")
        assert main(["freeze", "TASK-0001", "--actor", "specifier"]) == 0
        after = load_task_record(repo, "TASK-0001")
        assert (
            after.task["current_state"] == state
            and after.task["frozen_spec_sha256"] == after.events[-1]["payload"]["spec_sha256"]
        )
        assert after.task["spec_frozen_at"] == after.events[-1]["occurred_at"] and (
            after.events[-1]["event_type"],
            after.events[-1]["actor"],
        ) == ("spec_frozen", "specifier")
        assert (
            after.events[-1]["payload"]["normalized"] is True
            and len(after.events) == len(before.events) + 1
        )
        assert (
            specification_is_current(repo, "TASK-0001")
            and b"\r\n" not in resolve_task_path(repo, "TASK-0001", "spec.md").read_bytes()
        )


def test_freeze_rejects_ask_invalid_spec_and_tracks_tamper(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    r_ask = _prepare(tmp_path / "ask", monkeypatch, state="WAITING_FOR_ASK")
    b_ask = load_task_record(r_ask, "TASK-0001")
    assert (
        main(["freeze", "TASK-0001", "--actor", "s"]) == 1
        and "current state" in capsys.readouterr().err.lower()
    )
    a_ask = load_task_record(r_ask, "TASK-0001")
    assert (a_ask.task, a_ask.events) == (b_ask.task, b_ask.events)

    r_tamper = _prepare(tmp_path / "tamper", monkeypatch)
    assert main(["freeze", "TASK-0001", "--actor", "s"]) == 0
    first = load_task_record(r_tamper, "TASK-0001")
    d1, sp = first.task["frozen_spec_sha256"], resolve_task_path(r_tamper, "TASK-0001", "spec.md")
    sp.write_text(sp.read_text(encoding="utf-8").replace("本地文件", "仓库文件"), encoding="utf-8")
    assert (
        not specification_is_current(r_tamper, "TASK-0001")
        and main(["freeze", "TASK-0001", "--actor", "s"]) == 0
    )
    sec = load_task_record(r_tamper, "TASK-0001")
    assert (
        sec.task["frozen_spec_sha256"] != d1
        and sec.events[-1]["payload"]["previous_spec_sha256"] == d1
        and len(sec.events) == len(first.events) + 1
    )
    assert specification_is_current(r_tamper, "TASK-0001")

    r_bad = _prepare(tmp_path / "bad", monkeypatch)
    resolve_task_path(r_bad, "TASK-0001", "spec.md").write_text(
        VALID_SPEC.replace("运行定向测试并得到通过结果。", "TODO"), encoding="utf-8"
    )
    b_bad = load_task_record(r_bad, "TASK-0001")
    assert (
        main(["freeze", "TASK-0001", "--actor", "s"]) == 1
        and "incomplete" in capsys.readouterr().err.lower()
    )
    a_bad = load_task_record(r_bad, "TASK-0001")
    assert (a_bad.task, a_bad.events) == (b_bad.task, b_bad.events)
