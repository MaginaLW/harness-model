"""ASK answer core integration tests."""

from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest
from test_begin_close_commands import classification as base_classification
from test_begin_close_commands import create_repository, start

from aiflow import ask_service
from aiflow.ask_service import prepare_answer, target_state_after_answer, validate_ask_options
from aiflow.classification_service import _stable_input
from aiflow.cli import main
from aiflow.decision_units import parse_decision_units
from aiflow.errors import ContractError, StateTransitionError, StorageError
from aiflow.policy import load_policy_bundle
from aiflow.storage import (
    atomic_write_json,
    atomic_write_yaml,
    read_task_json,
    read_task_yaml,
    resolve_task_path,
)
from aiflow.task_service import load_task_record, specification_is_current, transition_task_record
from tests.e2e.scenario_support import base_unit, cli_fail, cli_ok, snap_files

ANSWERED_AT = "2026-08-21T00:00:00Z"


def specification() -> str:
    return (
        "# Task Specification\n\n## 目标\n实现确定性 ASK 回答。\n\n## 范围\n只修改任务记录。\n\n"
        "## 非目标\n不自动批准审核。\n\n## 验收条件\n- `pytest` 通过。\n\n"
        "## 禁止动作\n不得推送远端。\n\n"
        "## 错误行为\n非法选择必须拒绝。\n\n## 回滚\n恢复任务记录。\n"
    )


def options(count: int = 2, **changes: object) -> dict[str, object]:
    return {
        "schema_version": "1.0",
        "task_id": "TASK-0001",
        "decision_unit_id": "DU-001",
        "generated_at": ANSWERED_AT,
        "options": [
            {
                "option_id": f"OPT-{i:02d}",
                "description": f"option {i}",
                "benefit": "benefit",
                "cost": "cost",
                "risk": "risk",
                "recommended": i == 1,
            }
            for i in range(1, count + 1)
        ],
        **changes,
    }


def classification(*routes: str) -> dict[str, object]:
    return {
        "task_id": "TASK-0001",
        "classifications": [
            {"decision_unit_id": f"DU-{i:03d}", "route": r} for i, r in enumerate(routes, start=1)
        ],
    }


def _co_matched_unit() -> dict[str, object]:
    return base_unit(
        "TASK-0001", business_direction_count=2, impact_categories=["ci"], controlled_actions=[]
    )


def _classification_for(repository: Path, *, mixed: bool) -> dict[str, object]:
    t = read_task_yaml(repository, "TASK-0001", "task.yaml", contract_name="task")
    assert isinstance(t, dict)
    doc, pol = base_classification("ASK"), load_policy_bundle(repository)
    doc.update(
        classification_input_sha256=_stable_input(t, parse_decision_units(t)),
        policy_version=pol.policy_version,
        policy_sha256=pol.sha256,
        base_commit=t["base_commit"],
        subject_commit=t["subject_commit"],
    )
    doc["classifications"][0].update(policy_version=pol.policy_version, policy_sha256=pol.sha256)
    if mixed:
        rev = copy.deepcopy(doc["classifications"][0])
        rev.update(
            decision_unit_id="DU-002",
            route="REVIEW",
            rule_id="TEST-REVIEW",
            explanation="review required",
            explanations=["review required"],
        )
        rev["matched_rules"][0].update(
            rule_id="TEST-REVIEW", route="REVIEW", explanation="review required"
        )
        doc["classifications"].append(rev)
        doc["effective_route"] = "REVIEW"
    return doc


def _prepare_repository(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, mixed: bool = False
) -> tuple[Path, Path]:
    repo = create_repository(tmp_path / "repository")
    start(repo, monkeypatch)
    tp = resolve_task_path(repo, "TASK-0001", "task.yaml")
    t = read_task_yaml(repo, "TASK-0001", "task.yaml", contract_name="task")
    assert isinstance(t, dict)
    if mixed:
        t["decision_units"].append(
            {**copy.deepcopy(t["decision_units"][0]), "decision_unit_id": "DU-002"}
        )
        atomic_write_yaml(tp, t)
    resolve_task_path(repo, "TASK-0001", "spec.md").write_text(specification(), encoding="utf-8")
    atomic_write_json(
        resolve_task_path(repo, "TASK-0001", "classification.json"),
        _classification_for(repo, mixed=mixed),
    )
    for tgt, et, pre in (
        ("CLASSIFIED", "classification_recorded", {"classification_available"}),
        ("WAITING_FOR_ASK", "ask_required", {"classification_route_selected"}),
    ):
        transition_task_record(
            repo,
            "TASK-0001",
            target_state=tgt,
            event_type=et,
            actor="classifier",
            payload={},
            satisfied_preconditions=pre,
        )
    op = tmp_path / "options.json"
    op.write_text(json.dumps(options(), ensure_ascii=False), encoding="utf-8")
    return repo, op


def test_options_and_pure_answer_validation() -> None:
    for cnt in (1, 5):
        with pytest.raises(ContractError) as c:
            validate_ask_options(options(cnt), task_id="TASK-0001")
        assert c.value.code == "ASK_OPTIONS_INVALID"
    assert len(validate_ask_options(options(2), task_id="TASK-0001")["options"]) == 2

    dup = options()
    dup["options"][1] = {**dup["options"][1], "option_id": "OPT-01"}  # type: ignore[index]
    with pytest.raises(ContractError) as c1:
        validate_ask_options(dup, task_id="TASK-0001")
    assert c1.value.code == "ASK_OPTION_IDS_DUPLICATE"

    rec = options()
    rec["options"][1] = {**rec["options"][1], "recommended": True}  # type: ignore[index]
    with pytest.raises(ContractError) as c2:
        validate_ask_options(rec, task_id="TASK-0001")
    assert c2.value.code == "ASK_RECOMMENDATION_MULTIPLE"

    res = prepare_answer(
        task_state="WAITING_FOR_ASK",
        classification=classification("ASK"),
        specification=specification(),
        options_document=options(),
        selected_option_id="OPT-02",
        actor="operator",
        reason="bounded",
        answered_at=ANSWERED_AT,
    )
    assert (
        res.target_state == "READY_TO_IMPLEMENT"
        and res.event_payload["selected_option_id"] == "OPT-02"
    )
    assert (
        "## 已冻结决策" in res.frozen_specification
        and "`OPT-02`" in res.decisions_markdown
        and res.event_payload["semantic_distinctness_verified"] is False
    )
    assert target_state_after_answer(classification("ASK", "REVIEW")) == "WAITING_FOR_SPEC_REVIEW"

    rep = prepare_answer(
        task_state="WAITING_FOR_ASK",
        classification=classification("ASK"),
        specification=res.frozen_specification,
        options_document=options(),
        selected_option_id="OPT-01",
        actor="operator",
        reason="second",
        answered_at=ANSWERED_AT,
    )
    assert (
        rep.frozen_specification.count("## 已冻结决策") == 1
        and "理由：second" in rep.frozen_specification
    )

    for sel, rsn, st, code in [
        ("OPT-99", "r", "WAITING_FOR_ASK", "ASK_SELECTION_INVALID"),
        ("OPT-01", " ", "WAITING_FOR_ASK", "ASK_REASON_REQUIRED"),
        ("OPT-01", "r", "READY_TO_IMPLEMENT", "ASK_STATE_INVALID"),
    ]:
        err_t: type[Exception] = (
            StateTransitionError if code == "ASK_STATE_INVALID" else ContractError
        )
        with pytest.raises(err_t) as c3:
            prepare_answer(
                task_state=st,
                classification=classification("ASK"),
                specification=specification(),
                options_document=options(),
                selected_option_id=sel,
                actor="o",
                reason=rsn,
                answered_at=ANSWERED_AT,
            )
        assert getattr(c3.value, "code") == code

    with pytest.raises(ContractError) as c4:
        prepare_answer(
            task_state="WAITING_FOR_ASK",
            classification=classification("ASK", "ASK"),
            specification=specification(),
            options_document=options(),
            selected_option_id="OPT-01",
            actor="o",
            reason="c",
            answered_at=ANSWERED_AT,
        )
    assert c4.value.code == "ASK_DECISION_UNIT_COUNT_UNSUPPORTED"


def test_co_matched_ask_and_review_lifecycle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from test_approve_command import _record_review, review_package
    from test_verify_command import _plan

    from aiflow import verification_service

    repo = create_repository(tmp_path / "repository")
    start(repo, monkeypatch)
    tp = resolve_task_path(repo, "TASK-0001", "task.yaml")
    t = read_task_yaml(repo, "TASK-0001", "task.yaml", contract_name="task")
    t["decision_units"] = [_co_matched_unit()]
    atomic_write_yaml(tp, t)
    assert (
        main(["classify", "TASK-0001", "--actor", "classifier"]) == 0
        and load_task_record(repo, "TASK-0001").task["current_state"] == "WAITING_FOR_ASK"
    )
    op = tmp_path / "options.json"
    op.write_text(json.dumps(options(), ensure_ascii=False), encoding="utf-8")
    cli_ok(f"answer TASK-0001 --options-file {op} --select OPT-01 --actor operator --reason choose")
    assert (
        load_task_record(repo, "TASK-0001").task["current_state"] == "WAITING_FOR_SPEC_REVIEW"
        and main(["begin", "TASK-0001", "--actor", "implementer"]) == 1
    )
    resolve_task_path(repo, "TASK-0001", "review-package.md").write_text(
        review_package(), encoding="utf-8"
    )
    _record_review(repo, tmp_path, stage="design", review_id="REV-9046")
    cli_ok("approve TASK-0001 --type spec --actor reviewer --reason spec")
    cli_ok("begin TASK-0001 --actor implementer")
    monkeypatch.setattr(verification_service, "parse_verification_plan", _plan())
    cli_ok("verify TASK-0001 --actor verifier")
    capsys.readouterr()
    assert (
        main(["gate", "TASK-0001", "--format", "json"]) == 2
        and "GATE_CODE_APPROVAL_STALE" in json.loads(capsys.readouterr().out)["reason_codes"]
    )
    _record_review(repo, tmp_path, stage="implementation", review_id="REV-9047")
    cli_ok("approve TASK-0001 --type code --actor reviewer --reason code")
    assert (
        main(["gate", "TASK-0001", "--format", "json"]) == 0
        and json.loads(capsys.readouterr().out.splitlines()[-1])["passed"] is True
    )


@pytest.mark.parametrize(
    ("mixed", "expected_state"), [(False, "READY_TO_IMPLEMENT"), (True, "WAITING_FOR_SPEC_REVIEW")]
)
def test_answer_cli_persists_decision_freeze_and_state(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    mixed: bool,
    expected_state: str,
) -> None:
    repo, op = _prepare_repository(tmp_path, monkeypatch, mixed=mixed)
    cli_ok(f"answer TASK-0001 --options-file {op} --select OPT-02 --actor operator --reason choice")
    assert "semantic exclusivity was not proven" in capsys.readouterr().out
    rec = load_task_record(repo, "TASK-0001")
    assert (
        rec.task["current_state"] == expected_state
        and rec.events[-1]["payload"]["selected_option_id"] == "OPT-02"
    )
    assert specification_is_current(repo, "TASK-0001") is True and "OPT-02" in resolve_task_path(
        repo, "TASK-0001", "decisions.md"
    ).read_text(encoding="utf-8")
    if not mixed:
        cli_ok("begin TASK-0001 --actor implementer")
        assert load_task_record(repo, "TASK-0001").task["current_state"] == "IMPLEMENTING"


def test_answer_cli_rejects_bad_rules_or_selection_and_recovers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    r, op = _prepare_repository(tmp_path / "mal", monkeypatch)
    cp = resolve_task_path(r, "TASK-0001", "classification.json")
    doc = read_task_json(r, "TASK-0001", "classification.json")
    doc["classifications"][0]["matched_rules"] = []
    atomic_write_json(cp, doc)
    td = resolve_task_path(r, "TASK-0001")
    bef = snap_files(td)
    cli_fail(
        f"answer TASK-0001 --options-file {op} --select OPT-01 --actor operator --reason choice"
    )
    assert snap_files(td) == bef and not (td / "decisions.md").exists()

    ri, opi = _prepare_repository(tmp_path / "invsel", monkeypatch)
    b_rec = load_task_record(ri, "TASK-0001")
    cli_fail(
        f"answer TASK-0001 --options-file {opi} --select OPT-99 --actor operator --reason choice"
    )
    assert load_task_record(ri, "TASK-0001") == b_rec

    rr, opr = _prepare_repository(tmp_path / "rec", monkeypatch)
    orig = ask_service._persist_event_and_task
    monkeypatch.setattr(
        ask_service,
        "_persist_event_and_task",
        lambda *_a, **_kw: (_ for _ in ()).throw(StorageError("inj", code="STORAGE_WRITE_FAILED")),
    )
    cmd = f"answer TASK-0001 --options-file {opr} --select OPT-01 --actor operator --reason choice"
    cli_fail(cmd)
    assert (
        load_task_record(rr, "TASK-0001").task["current_state"] == "WAITING_FOR_ASK"
        and resolve_task_path(rr, "TASK-0001", "answer_pending.json").is_file()
    )
    monkeypatch.setattr(ask_service, "_persist_event_and_task", orig)
    cli_ok(cmd)
    assert (
        load_task_record(rr, "TASK-0001").task["current_state"] == "READY_TO_IMPLEMENT"
        and not resolve_task_path(rr, "TASK-0001", "answer_pending.json").exists()
    )
