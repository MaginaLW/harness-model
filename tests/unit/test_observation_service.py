from __future__ import annotations

from copy import deepcopy
from dataclasses import replace
from pathlib import Path

import pytest

from aiflow.errors import ContractError
from aiflow.git_context import GitContext
from aiflow.observation import Observation, ObservationSource, parse_observation
from aiflow.observation_decision import (
    DecisionRoute,
    VerificationLevel,
    decide_observation,
    observation_digest,
)
from aiflow.observation_service import (
    _audit_payload,
    _current_facts,
    apply_observation,
    evaluate_observation,
)
from aiflow.policy import PolicyBundle
from aiflow.task_service import TaskRecord, TransitionResult

ROOT, BASE, SUBJECT, POLICY = Path("."), "a" * 40, "b" * 40, "c" * 64
MOD = "aiflow.observation_service"


def _obs(kind: str, *, source: str = "cli") -> Observation:
    summary: dict[str, object] = (
        {"artifact": "evidence", "reason_code": "stale"}
        if kind == "evidence_missing"
        else {"paths": ["src/new.py"]}
    )
    return parse_observation(
        {
            "schema_version": "1.0",
            "task_id": "TASK-0018",
            "base_commit": BASE,
            "subject_commit": SUBJECT,
            "policy_sha256": POLICY,
            "source": source,
            "kind": kind,
            "summary": summary,
        }
    )


def _rec(state: str = "IMPLEMENTING", events: tuple[dict[str, object], ...] = ()) -> TaskRecord:
    return TaskRecord(
        task={
            "task_id": "TASK-0018",
            "base_commit": BASE,
            "subject_commit": SUBJECT,
            "current_state": state,
        },
        events=events,
    )


def _mock_writes(
    mp: pytest.MonkeyPatch, audit: dict[str, object] | None = None
) -> tuple[list[str], list[dict[str, object]]]:
    writes: list[str] = []
    escs: list[dict[str, object]] = []

    def rec_ev(*_a: object, **kw: object) -> TransitionResult:
        writes.append(str(kw["event_type"]))
        if audit is not None:
            audit["payload"] = kw["payload"]
        return TransitionResult(task=_rec().task, event=audit or {"event_type": kw["event_type"]})

    mp.setattr(f"{MOD}.record_task_event", rec_ev)
    mp.setattr(
        f"{MOD}.escalate_task",
        lambda *_a, **kw: (
            escs.append(dict(kw))
            or TransitionResult(task=_rec("ESCALATED").task, event={"event_type": "task_escalated"})
        ),
    )
    return writes, escs


def _facts(mp: pytest.MonkeyPatch, route: DecisionRoute) -> None:
    mp.setattr(
        f"{MOD}._current_facts",
        lambda _r, _t, _o: (_rec().task, {}, route, VerificationLevel.V1),
    )


def _install_real_facts(
    mp: pytest.MonkeyPatch,
    *,
    task_ch: dict[str, object] | None = None,
    cls_ch: dict[str, object] | None = None,
    obs_ch: dict[str, object] | None = None,
    ctx_ch: dict[str, object] | None = None,
    ancestral: bool = True,
) -> tuple[Observation, list[str]]:
    task: dict[str, object] = {
        **_rec().task,
        "repository_id": "repo-1",
        "branch": "main",
        **(task_ch or {}),
    }
    cls: dict[str, object] = {
        "task_id": "TASK-0018",
        "base_commit": BASE,
        "subject_commit": SUBJECT,
        "policy_sha256": POLICY,
        "classification_input_sha256": "d" * 64,
        "effective_route": "AUTO",
        "effective_verification_level": "V1",
        **(cls_ch or {}),
    }
    ctx: dict[str, object] = {
        "repository_id": "repo-1",
        "repository_path": "D:/Repos/harness-model",
        "branch": "main",
        "head": SUBJECT,
        "worktree_dirty": False,
        "dirty_paths": (),
        **(ctx_ch or {}),
    }
    mp.setattr(f"{MOD}.load_task_record", lambda *_a: TaskRecord(task, ()))
    mp.setattr(f"{MOD}.collect_git_context", lambda *_a: GitContext(**ctx))  # type: ignore[arg-type]
    mp.setattr(f"{MOD}.commits_are_ancestral", lambda *_a, **_kw: ancestral)
    mp.setattr(
        f"{MOD}.load_policy_bundle",
        lambda *_a: PolicyBundle(documents={}, policy_version="1.0", sha256=POLICY),
    )
    mp.setattr(f"{MOD}._classification", lambda *_a: cls)
    mp.setattr(f"{MOD}.parse_decision_units", lambda *_a: ())
    mp.setattr(f"{MOD}.current_classification_input_digest", lambda *_a: ("d" * 64, False))
    writes, _ = _mock_writes(mp)
    return replace(_obs("scope_out_of_bounds"), **(obs_ch or {})), writes  # type: ignore[arg-type]


def test_ci_observation_rejected_for_persistence_and_allowed_read_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    writes, escs = _mock_writes(monkeypatch)
    monkeypatch.setattr(f"{MOD}.load_task_record", lambda *_a: writes.append("load"))
    with pytest.raises(ContractError) as err:
        apply_observation(
            ROOT, "TASK-0018", _obs("scope_out_of_bounds", source="ci"), actor="tester"
        )
    assert err.value.code == "OBSERVATION_CI_PERSISTENCE_FORBIDDEN" and not writes and not escs

    obs, rw = _install_real_facts(monkeypatch)
    ci_obs = replace(obs, source=ObservationSource.CI)
    dec = evaluate_observation(ROOT, "TASK-0018", ci_obs)
    assert dec == decide_observation(ci_obs, DecisionRoute.AUTO, VerificationLevel.V1)
    assert dec.execution_allowed is False and rw == []


@pytest.mark.parametrize(
    "t_ch,c_ch,o_ch,g_ch,anc,code",
    [
        ({"task_id": "TASK-9999"}, {}, {}, {}, True, "OBSERVATION_BINDING_STALE"),
        ({}, {}, {"task_id": "TASK-9999"}, {}, True, "OBSERVATION_BINDING_STALE"),
        ({}, {}, {"base_commit": "e" * 40}, {}, True, "OBSERVATION_BINDING_STALE"),
        ({}, {}, {"subject_commit": "e" * 40}, {}, True, "OBSERVATION_BINDING_STALE"),
        ({}, {}, {"policy_sha256": "e" * 64}, {}, True, "OBSERVATION_POLICY_STALE"),
        ({}, {"task_id": "TASK-9999"}, {}, {}, True, "OBSERVATION_CLASSIFICATION_STALE"),
        ({}, {"base_commit": "e" * 40}, {}, {}, True, "OBSERVATION_CLASSIFICATION_STALE"),
        ({}, {"subject_commit": "e" * 40}, {}, {}, True, "OBSERVATION_CLASSIFICATION_STALE"),
        ({}, {"policy_sha256": "e" * 64}, {}, {}, True, "OBSERVATION_CLASSIFICATION_STALE"),
        (
            {},
            {"classification_input_sha256": "e" * 64},
            {},
            {},
            True,
            "OBSERVATION_CLASSIFICATION_STALE",
        ),
        ({}, {}, {}, {"repository_id": "repo-2"}, True, "OBSERVATION_GIT_BINDING_STALE"),
        ({}, {}, {}, {"branch": "other"}, True, "OBSERVATION_GIT_BINDING_STALE"),
        ({}, {}, {}, {"head": "e" * 40}, True, "OBSERVATION_GIT_BINDING_STALE"),
        ({}, {}, {}, {}, False, "OBSERVATION_GIT_BINDING_STALE"),
        ({"current_state": "NEW"}, {}, {}, {}, True, "OBSERVATION_STATE_INVALID"),
        ({}, {"effective_route": "INVALID"}, {}, {}, True, "OBSERVATION_CLASSIFICATION_INVALID"),
        (
            {},
            {"effective_verification_level": "INVALID"},
            {},
            {},
            True,
            "OBSERVATION_CLASSIFICATION_INVALID",
        ),
    ],
)
def test_current_facts_rejects_stale_or_invalid_inputs_before_persistence(
    monkeypatch: pytest.MonkeyPatch,
    t_ch: dict[str, object],
    c_ch: dict[str, object],
    o_ch: dict[str, object],
    g_ch: dict[str, object],
    anc: bool,
    code: str,
) -> None:
    obs, writes = _install_real_facts(
        monkeypatch, task_ch=t_ch, cls_ch=c_ch, obs_ch=o_ch, ctx_ch=g_ch, ancestral=anc
    )
    with pytest.raises(ContractError) as err:
        apply_observation(ROOT, "TASK-0018", obs, actor="tester")
    assert err.value.code == code and writes == []


def test_current_facts_audited_sync_and_missing_task(monkeypatch: pytest.MonkeyPatch) -> None:
    obs, writes = _install_real_facts(monkeypatch, cls_ch={"subject_commit": "e" * 40})
    monkeypatch.setattr(f"{MOD}.current_classification_input_digest", lambda *_a: ("d" * 64, True))
    _t, cls, route, lvl = _current_facts(ROOT, "TASK-0018", obs)
    assert (
        cls["subject_commit"] == "e" * 40
        and route is DecisionRoute.AUTO
        and lvl is VerificationLevel.V1
        and not writes
    )

    mw, _ = _mock_writes(monkeypatch)
    monkeypatch.setattr(
        f"{MOD}.load_task_record",
        lambda *_a: (_ for _ in ()).throw(ContractError("missing", code="TASK_NOT_FOUND")),
    )
    with pytest.raises(ContractError) as err:
        apply_observation(ROOT, "TASK-0018", _obs("scope_out_of_bounds"), actor="tester")
    assert err.value.code == "TASK_NOT_FOUND" and mw == []


@pytest.mark.parametrize(
    ("kind", "route", "ev_type"),
    [
        ("scope_out_of_bounds", DecisionRoute.BLOCK, "observation_recorded"),
        ("evidence_missing", DecisionRoute.REVIEW, "observation_refused"),
    ],
)
def test_record_refuse_replay_and_blocked_audit_events(
    monkeypatch: pytest.MonkeyPatch, kind: str, route: DecisionRoute, ev_type: str
) -> None:
    _facts(monkeypatch, route)
    audit: dict[str, object] = {"event_type": ev_type, "payload": {}}
    recs = [_rec(), _rec(events=(audit,))]
    monkeypatch.setattr(f"{MOD}.load_task_record", lambda *_a: recs.pop(0))
    writes, escs = _mock_writes(monkeypatch, audit)

    r1 = apply_observation(ROOT, "TASK-0018", _obs(kind), actor="tester")
    r2 = apply_observation(ROOT, "TASK-0018", _obs(kind), actor="tester")
    assert (
        r1.escalation_event is None
        and r1.audit_event == r2.audit_event == audit
        and writes == [ev_type]
        and not escs
    )

    if route is DecisionRoute.BLOCK:
        _facts(monkeypatch, DecisionRoute.BLOCK)
        blk = _rec("BLOCKED")
        monkeypatch.setattr(f"{MOD}.load_task_record", lambda *_a: blk)
        w2, e2 = _mock_writes(monkeypatch)
        res = apply_observation(ROOT, "TASK-0018", _obs("scope_out_of_bounds"), actor="tester")
        assert (
            res.audit_event == {"event_type": "observation_recorded"}
            and res.escalation_event is None
            and w2 == ["observation_recorded"]
            and not e2
        )


def test_escalation_persists_once_retries_on_failure_and_idempotent_replay(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _facts(monkeypatch, DecisionRoute.AUTO)
    audit: dict[str, object] = {"event_type": "observation_recorded", "payload": {}}
    recs = [_rec(), _rec(), _rec(events=(audit,)), _rec(events=(audit,))]
    monkeypatch.setattr(f"{MOD}.load_task_record", lambda *_a: recs.pop(0))
    writes, escs = _mock_writes(monkeypatch, audit)

    f = apply_observation(ROOT, "TASK-0018", _obs("scope_out_of_bounds"), actor="tester")
    s = apply_observation(ROOT, "TASK-0018", _obs("scope_out_of_bounds"), actor="tester")
    assert f.escalation_event == s.escalation_event == {"event_type": "task_escalated"}
    assert writes == ["observation_recorded"] and len(escs) == 2
    assert escs[0]["target_route"] == "REVIEW" and escs[0]["reason_code"] == "scope_expanded"

    recs2 = [_rec(), _rec(), _rec("ESCALATED", events=(audit,)), _rec("ESCALATED", events=(audit,))]
    monkeypatch.setattr(f"{MOD}.load_task_record", lambda *_a: recs2.pop(0))
    w2, e2 = _mock_writes(monkeypatch, audit)
    apply_observation(ROOT, "TASK-0018", _obs("scope_out_of_bounds"), actor="tester")
    rep = apply_observation(ROOT, "TASK-0018", _obs("scope_out_of_bounds"), actor="tester")
    assert rep.escalation_event is None and w2 == ["observation_recorded"] and len(e2) == 1

    monkeypatch.setattr(f"{MOD}.load_task_record", lambda *_a: _rec())
    w3, _ = _mock_writes(monkeypatch)
    monkeypatch.setattr(
        f"{MOD}.escalate_task",
        lambda *_a, **_kw: (_ for _ in ()).throw(ContractError("failed", code="ESCALATION_FAILED")),
    )
    with pytest.raises(ContractError) as err:
        apply_observation(ROOT, "TASK-0018", _obs("scope_out_of_bounds"), actor="tester")
    assert err.value.code == "ESCALATION_FAILED" and w3 == ["observation_recorded"]


@pytest.mark.parametrize(
    ("mode", "spec"),
    [
        ("tamper", {"observation_sha256": "same", "decision_sha256": "0" * 64}),
        (
            "tamper",
            {
                "observation_sha256": "same",
                "decision_sha256": "0" * 64,
                "observation": {"tampered": True},
            },
        ),
        (
            "tamper",
            {
                "observation_sha256": "same",
                "decision_sha256": "0" * 64,
                "decision": {"execution_allowed": True},
            },
        ),
        ("canonical", "observation_digest"),
        ("canonical", "decision_digest"),
        ("canonical", "observation_payload"),
        ("canonical", "event_type"),
    ],
)
def test_audit_conflict_or_tamper_fails_closed(
    monkeypatch: pytest.MonkeyPatch, mode: str, spec: dict[str, object] | str
) -> None:
    _facts(monkeypatch, DecisionRoute.BLOCK)
    obs = _obs("scope_out_of_bounds")
    if mode == "tamper":
        assert isinstance(spec, dict)
        payload = {**spec, "observation_sha256": observation_digest(obs)}
        ev_type = "observation_refused"
    else:
        payload = _audit_payload(
            obs, decide_observation(obs, DecisionRoute.BLOCK, VerificationLevel.V1)
        )
        ev_type = "observation_recorded"
        if spec == "observation_digest":
            payload["observation_sha256"] = "0" * 64
        elif spec == "decision_digest":
            payload["decision_sha256"] = "0" * 64
        elif spec == "observation_payload":
            ch = deepcopy(payload["observation"])
            assert isinstance(ch, dict)
            ch["summary"] = {"paths": ["src/tampered.py"]}
            payload["observation"] = ch
        else:
            ev_type = "review_recorded"
    monkeypatch.setattr(
        f"{MOD}.load_task_record",
        lambda *_a: _rec(events=({"event_type": ev_type, "payload": payload},)),
    )
    writes, _ = _mock_writes(monkeypatch)
    with pytest.raises(ContractError) as err:
        apply_observation(ROOT, "TASK-0018", obs, actor="tester")
    assert err.value.code == "OBSERVATION_AUDIT_CONFLICT" and writes == []
