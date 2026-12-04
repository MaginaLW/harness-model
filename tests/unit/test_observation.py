"""Focused tests for the pure immutable observation type layer."""

from __future__ import annotations

from copy import deepcopy
from dataclasses import FrozenInstanceError

import pytest

import aiflow.observation as observation_module
from aiflow.contracts import ContractValidationError, validate_contract
from aiflow.errors import ContractError
from aiflow.observation import (
    CommandSummary,
    EvidenceArtifact,
    EvidenceReason,
    EvidenceSummary,
    HighRiskAction,
    Observation,
    ObservationKind,
    ObservationSource,
    PathsSummary,
    parse_observation,
    serialize_observation,
)


def _payload(kind: str, summary: dict[str, object], source: str = "cli") -> dict[str, object]:
    return {
        "schema_version": "1.0",
        "task_id": "TASK-0001",
        "base_commit": "1" * 40,
        "subject_commit": "2" * 40,
        "policy_sha256": "a" * 64,
        "source": source,
        "kind": kind,
        "summary": summary,
    }


@pytest.mark.parametrize(
    ("kind", "summary", "summary_type"),
    [
        ("scope_out_of_bounds", {"paths": ["src/a.py"]}, PathsSummary),
        ("policy_changed", {"paths": [".ai/policy/routing.yaml"]}, PathsSummary),
        ("controlled_file_changed", {"paths": [".github/workflows/gate.yml"]}, PathsSummary),
        ("high_risk_command", {"action": "push", "target_ref": "origin/main"}, CommandSummary),
        ("evidence_missing", {"artifact": "evidence", "reason_code": "stale"}, EvidenceSummary),
    ],
)
def test_parse_serialize_round_trip_for_each_kind(
    kind: str, summary: dict[str, object], summary_type: type[object]
) -> None:
    p = _payload(kind, summary)
    parsed = parse_observation(p)
    assert (
        isinstance(parsed.summary, summary_type)
        and serialize_observation(parsed) == p
        and parse_observation(serialize_observation(parsed)) == parsed
    )


@pytest.mark.parametrize("source", [s.value for s in ObservationSource])
def test_parse_accepts_each_declared_source(source: str) -> None:
    assert (
        parse_observation(
            _payload("scope_out_of_bounds", {"paths": ["src/a.py"]}, source)
        ).source.value
        == source
    )


def test_immutability_enums_and_serialization_failures(monkeypatch: pytest.MonkeyPatch) -> None:
    p = _payload("scope_out_of_bounds", {"paths": ["src/a.py"]})
    orig = deepcopy(p)
    parsed = parse_observation(p)
    assert (
        isinstance(parsed.summary, PathsSummary)
        and parsed.summary.paths == ("src/a.py",)
        and p == orig
    )
    with pytest.raises(FrozenInstanceError):
        parsed.task_id = "TASK-0002"  # type: ignore[misc]

    ser = serialize_observation(parsed)
    ser["task_id"] = "TASK-9999"
    assert parsed.task_id == serialize_observation(parsed)["task_id"] == "TASK-0001"

    cmd = parse_observation(
        _payload("high_risk_command", {"action": "merge", "target_ref": "main"})
    )
    ev = parse_observation(
        _payload("evidence_missing", {"artifact": "code_approval", "reason_code": "not_passed"})
    )
    assert cmd.kind is ObservationKind.HIGH_RISK_COMMAND and cmd.summary == CommandSummary(
        HighRiskAction.MERGE, "main"
    )
    assert ev.summary == EvidenceSummary(EvidenceArtifact.CODE_APPROVAL, EvidenceReason.NOT_PASSED)

    with pytest.raises(ContractValidationError) as c1:
        parse_observation(
            _payload("scope_out_of_bounds", {"paths": ["src/a.py"], "stdout": "SUPER_SECRET_VALUE"})
        )
    assert "SUPER_SECRET_VALUE" not in str(c1.value)

    for fn in (
        lambda: parse_observation(_payload("SUPER_SECRET_VALUE", {"paths": ["src/a.py"]})),
        lambda: serialize_observation({"credentials": "SUPER_SECRET_VALUE"}),
    ):  # type: ignore[arg-type]
        with monkeypatch.context() as mp:
            mp.setattr(observation_module, "require_valid_contract", lambda *_a: None)
            with pytest.raises(ContractError) as cerr:
                fn()
            assert cerr.value.code == "OBSERVATION_INVALID" and "SUPER_SECRET_VALUE" not in str(
                cerr.value
            )

    with pytest.raises(ContractError) as uerr:
        serialize_observation(
            Observation(
                "1.0",
                "TASK-0001",
                "1" * 40,
                "2" * 40,
                "a" * 64,
                ObservationSource.CLI,
                ObservationKind.SCOPE_OUT_OF_BOUNDS,
                object(),
            )
        )  # type: ignore[arg-type]
    assert uerr.value.code == "OBSERVATION_INVALID"


@pytest.mark.parametrize(
    ("kind", "summary"),
    [
        ("scope_out_of_bounds", {"paths": []}),
        ("scope_out_of_bounds", {"paths": ["src/a.py", "src/a.py"]}),
        ("scope_out_of_bounds", {"paths": ["../escape.py"]}),
        ("scope_out_of_bounds", {"paths": ["C:\\\\escape.py"]}),
        ("scope_out_of_bounds", {"paths": ["src\\\\escape.py"]}),
        ("high_risk_command", {"action": "unknown", "target_ref": "main"}),
        ("high_risk_command", {"action": "push", "target_ref": "origin/main;rm"}),
        ("high_risk_command", {"action": "push", "target_ref": "$(whoami)"}),
        ("high_risk_command", {"action": "push", "target_ref": "%USERPROFILE%"}),
        ("evidence_missing", {"artifact": "evidence", "reason_code": "free text"}),
        ("evidence_missing", {"paths": ["src/a.py"]}),
    ],
)
def test_contract_rejects_unsafe_or_kind_mismatched_summaries(
    kind: str, summary: dict[str, object]
) -> None:
    errs = validate_contract("observation", _payload(kind, summary))
    assert errs and all(e.startswith("/") for e in errs)


@pytest.mark.parametrize("field", ["task_id", "base_commit", "subject_commit", "policy_sha256"])
def test_contract_rejects_missing_required_bindings(field: str) -> None:
    p = _payload("scope_out_of_bounds", {"paths": ["src/a.py"]})
    p.pop(field)
    with pytest.raises(ContractValidationError):
        parse_observation(p)
    assert any(e.startswith(f"/{field}:") for e in validate_contract("observation", p))


@pytest.mark.parametrize(
    ("field", "val"),
    [
        ("task_id", "task-0001"),
        ("base_commit", "A" * 40),
        ("subject_commit", "a" * 39),
        ("policy_sha256", "A" * 64),
        ("source", "remote"),
        ("kind", "other"),
    ],
)
def test_contract_rejects_invalid_bindings_and_enums(field: str, val: str) -> None:
    p = _payload("scope_out_of_bounds", {"paths": ["src/a.py"]})
    p[field] = val
    assert validate_contract("observation", p)
