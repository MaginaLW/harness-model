"""Contract schema and validation regression tests."""

from __future__ import annotations

import json
import os
import shutil
import uuid
from copy import deepcopy
from pathlib import Path
from typing import Any

import pytest
from jsonschema.validators import Draft202012Validator

from aiflow.contracts import (
    ContractValidationError,
    contract_validation_batch,
    load_schema,
    require_valid_contract,
    schema_directory_context,
    validate_contract,
    validate_task_event_consistency,
)
from aiflow.errors import ContractError

ROOT = Path(__file__).resolve().parents[2]
FIXTURES = ROOT / "tests" / "fixtures" / "contracts"
VALID_ROOT, INVALID_ROOT = FIXTURES / "valid", FIXTURES / "invalid"
CONTRACT_NAMES = {
    "approval",
    "ask-options",
    "classification",
    "decision-unit",
    "event",
    "evidence",
    "mutation-evidence",
    "observation",
    "observation-decision",
    "task",
    "verifier-context",
}
pytestmark = pytest.mark.contract


def load_json(path: Path) -> dict[str, Any]:
    val = json.loads(path.read_text(encoding="utf-8"))
    assert isinstance(val, dict)
    return val


def valid_fixture(name: str) -> dict[str, Any]:
    return load_json(VALID_ROOT / f"{name}.json")


def contract_name_for(path: Path) -> str:
    return path.name.split(".", maxsplit=1)[0].removesuffix("-v2")


def test_fixture_matrix_is_complete() -> None:
    assert {p.stem for p in VALID_ROOT.glob("*.json")} == CONTRACT_NAMES | {
        "classification-v2",
        "evidence-v2",
    }
    for name in CONTRACT_NAMES | {"classification-v2", "evidence-v2"}:
        assert {p.name.split(".")[1] for p in INVALID_ROOT.glob(f"{name}.*.json")} == {
            "extra",
            "invalid",
            "missing",
        }


@pytest.mark.parametrize("path", sorted(VALID_ROOT.glob("*.json")))
def test_valid_fixtures_satisfy_their_contract(path: Path) -> None:
    name = contract_name_for(path)
    Draft202012Validator.check_schema(load_schema(name))
    assert validate_contract(name, load_json(path)) == []


@pytest.mark.parametrize("path", sorted(INVALID_ROOT.glob("*.json")))
def test_invalid_fixtures_have_stable_locatable_errors(path: Path) -> None:
    name, val = contract_name_for(path), load_json(path)
    first = validate_contract(name, val)
    assert first and first == validate_contract(name, val) == sorted(first)
    assert all(e.startswith("/") for e in first)


@pytest.mark.parametrize(
    "tpl",
    [
        "review-context",
        "review-record",
        "verifier-context",
        "evidence-v2",
        "mutation-evidence",
        "observation",
        "observation-decision",
    ],
)
def test_templates_satisfy_registered_contracts(tpl: str) -> None:
    name = "evidence" if tpl == "evidence-v2" else tpl
    Draft202012Validator.check_schema(load_schema(name))
    assert validate_contract(name, load_json(ROOT / ".ai" / "templates" / f"{tpl}.json")) == []


def test_domain_errors_redaction_escape_and_alternate_checkout(tmp_path: Path) -> None:
    assert "SUPER_SECRET_VALUE" not in "\n".join(
        validate_contract("task", load_json(INVALID_ROOT / "task.extra.json"))
    )
    obs_errs = validate_contract("observation", load_json(INVALID_ROOT / "observation.extra.json"))
    assert (
        "/summary/credentials: unexpected property" in obs_errs
        and "SUPER_SECRET_VALUE" not in "\n".join(obs_errs)
    )

    with pytest.raises(ContractValidationError) as caught:
        require_valid_contract("approval", load_json(INVALID_ROOT / "approval.missing.json"))
    assert caught.value.contract_name == "approval" and caught.value.errors == validate_contract(
        "approval", load_json(INVALID_ROOT / "approval.missing.json")
    )

    with pytest.raises(KeyError):
        load_schema("../task")

    copied_schemas = tmp_path / "alt" / ".ai" / "schemas"
    shutil.copytree(ROOT / ".ai" / "schemas", copied_schemas)
    assert load_schema("task", copied_schemas)["title"] == "AI Flow task"

    src = ROOT / ".ai" / "repository-id"
    val = src.read_bytes().decode("utf-8").strip()
    assert uuid.UUID(val).version == 4 and src.read_bytes().splitlines() == [val.encode("utf-8")]


@pytest.mark.parametrize(
    ("path", "repl", "prefix"),
    [
        (("record_id",), "not-a-record", "/record_id:"),
        (("manifest_sha256",), "a" * 63, "/manifest_sha256:"),
        (("results", 0, "log_ref"), "/absolute.json", "/results/0/log_ref:"),
        (("results", 0, "log_ref"), ".ai\\tasks\\TASK-0000\\logs\\bad", "/results/0/log_ref:"),
        (
            ("results", 0, "log_ref"),
            ".ai/tasks/TASK-0000/logs/MUTRUN-20000101T000000Z-0000000000000000/targeted-mutation/logs/../MUT-V2-001.json",
            "/results/0/log_ref:",
        ),
        (("results", 0, "outcome"), "passed", "/results/0/outcome:"),
        (("results", 0, "baseline_exit_code"), 1.5, "/results/0/baseline_exit_code:"),
        (("results", 0, "mutant_exit_code"), "1", "/results/0/mutant_exit_code:"),
        (("results", 0, "baseline_exit_code"), True, "/results/0/baseline_exit_code:"),
        (("results", 0, "duration_ms"), -1, "/results/0/duration_ms:"),
    ],
)
def test_mutation_evidence_schema_rejects_boundaries(
    path: tuple[str | int, ...], repl: object, prefix: str
) -> None:
    val = valid_fixture("mutation-evidence")
    tgt: Any = val
    for part in path[:-1]:
        tgt = tgt[part]
    tgt[path[-1]] = repl
    errs = validate_contract("mutation-evidence", val)
    assert errs == validate_contract("mutation-evidence", val) and any(
        e.startswith(prefix) for e in errs
    )


@pytest.mark.parametrize("count", [0, 4, 6])
def test_mutation_evidence_count_and_extra_field(count: int) -> None:
    val = valid_fixture("mutation-evidence")
    res = val["results"]
    val["results"] = res[:count] if count < len(res) else [*res, deepcopy(res[0])]
    assert any(e.startswith("/results:") for e in validate_contract("mutation-evidence", val))
    if count == 0:
        val2 = valid_fixture("mutation-evidence")
        val2["results"][0]["unexpected"] = "reject"
        assert any(
            e.startswith("/results/0/unexpected:")
            for e in validate_contract("mutation-evidence", val2)
        )


def test_contract_specific_semantic_invariants() -> None:
    app = valid_fixture("approval")
    app.pop("subject_commit")
    assert any(e.startswith("/subject_commit:") for e in validate_contract("approval", app))

    ev = valid_fixture("evidence")
    orig = deepcopy(ev)
    validate_contract("evidence", ev)
    assert ev == orig
    ev["mode"] = "ci"
    assert {
        "/attestation_head: required for CI evidence",
        "/attestation_governance_only: CI evidence requires governance-only attestation",
    } <= set(validate_contract("evidence", ev))

    ev2 = valid_fixture("evidence")
    ev2["checks"][0]["status"] = "failed"
    assert validate_contract("evidence", ev2) == [
        "/conclusion: passed evidence contains an incomplete required check"
    ]

    ao = valid_fixture("ask-options")
    ao["options"][1]["recommended"] = True
    assert validate_contract("ask-options", ao) == [
        "/options: at most one option may be recommended"
    ]
    ao2 = valid_fixture("ask-options")
    ao2["options"] = ao2["options"][:1]
    assert validate_contract("ask-options", ao2) == [
        "/options: contract constraint failed (minItems)"
    ]

    assert validate_task_event_consistency(valid_fixture("task"), [valid_fixture("event")]) == [
        "/current_state: does not match the last event to_state"
    ]

    for fname, field in [("classification-v2", "classification"), ("evidence-v2", "evidence")]:
        d = load_json(VALID_ROOT / f"{fname}.json")
        d["schema_version"] = "1.0"
        assert validate_contract(field, d)

    leg = valid_fixture("classification")
    leg["classifications"][0]["verification_level"] = "V2"
    assert validate_contract("classification", leg)
    v2 = load_json(VALID_ROOT / "classification-v2.json")
    v2["classifications"][0]["verification_level"] = "V1"
    assert validate_contract("classification", v2)

    unit = valid_fixture("decision-unit")
    unit["verification_requirements"] = {
        "acceptance_required": True,
        "integration_required": True,
        "targeted_mutation_required": True,
        "independent_verifier_required": True,
    }
    assert validate_contract("decision-unit", unit) == []
    del unit["verification_requirements"]["independent_verifier_required"]
    assert validate_contract("decision-unit", unit)


@pytest.mark.parametrize("name", ["task", "event", "evidence", "ask-options"])
def test_batch_errors_match_single_validation(name: str) -> None:
    vals = [valid_fixture(name), load_json(INVALID_ROOT / f"{name}.missing.json")]
    with contract_validation_batch(name, len(vals)) as validate:
        assert [validate(v) for v in vals] == [validate_contract(name, v) for v in vals]


@pytest.mark.parametrize("change", ["bytes", "missing", "added"])
def test_batch_rejects_resource_drift(tmp_path: Path, change: str) -> None:
    d = tmp_path / "schemas"
    shutil.copytree(ROOT / ".ai/schemas", d)
    p = d / "approval.schema.json"
    if change == "added":
        p.unlink()
    with schema_directory_context(d):
        with pytest.raises(ContractError, match="resources changed"):
            with contract_validation_batch("task", 2) as validate:
                assert validate(valid_fixture("task")) == []
                p.unlink() if change == "missing" else p.write_text("{}", encoding="utf-8")
                validate(valid_fixture("task"))


@pytest.mark.parametrize(
    ("fname", "ptr"),
    [("task.schema.json", "/task_id"), ("decision-unit.schema.json", "/decision_units/0/task_id")],
)
def test_single_validation_observes_same_stat_schema_edit(
    tmp_path: Path, fname: str, ptr: str
) -> None:
    d = tmp_path / "schemas"
    shutil.copytree(ROOT / ".ai/schemas", d)
    val, p = valid_fixture("task"), d / fname
    with schema_directory_context(d):
        assert validate_contract("task", val) == []
        st = p.stat()
        p.write_bytes(p.read_bytes().replace(b"^TASK-", b"^WORK-"))
        os.utime(p, ns=(st.st_atime_ns, st.st_mtime_ns))
        assert validate_contract("task", val) == [f"{ptr}: contract constraint failed (pattern)"]


def test_batch_context_isolation_errors_and_lifetime(tmp_path: Path) -> None:
    d = tmp_path / "schemas"
    shutil.copytree(ROOT / ".ai/schemas", d)
    p = d / "task.schema.json"
    orig = p.read_bytes()
    val = valid_fixture("task")
    with schema_directory_context(d):
        with contract_validation_batch("task", 2) as validate:
            assert validate(val) == []
            ch = json.loads(orig)
            ch["required"].append("batch_new_requirement")
            p.write_text(json.dumps(ch), encoding="utf-8")
            assert any("/batch_new_requirement:" in e for e in validate_contract("task", val))
            with schema_directory_context(ROOT / ".ai/schemas"):
                assert validate_contract("task", val) == []
            assert validate(val) == []
            p.write_bytes(orig)
        assert validate_contract("task", val) == []

        (d / "approval.schema.json").unlink()
        with contract_validation_batch("task", 2) as validate:
            assert validate(val) == []
        (d / "task.schema.json").unlink()
        with pytest.raises(FileNotFoundError):
            with contract_validation_batch("task", 2) as validate:
                validate(val)

    for idx, raw in enumerate((b"{", b"\xef\xbb\xbf{}", b"\xff")):
        d2 = tmp_path / f"bad_{idx}"
        shutil.copytree(ROOT / ".ai/schemas", d2)
        (d2 / "approval.schema.json").write_bytes(raw)
        with schema_directory_context(d2), pytest.raises((ValueError, UnicodeError)):
            with contract_validation_batch("task", 2) as validate:
                validate(val)

    d3 = tmp_path / "empty_sch"
    with schema_directory_context(d3):
        with contract_validation_batch("task", 0):
            pass
        shutil.copytree(ROOT / ".ai/schemas", d3)
        with contract_validation_batch("task", 1) as validate:
            assert validate(val) == []
            sch = json.loads((d3 / "task.schema.json").read_text(encoding="utf-8"))
            sch["required"].append("new_field")
            (d3 / "task.schema.json").write_text(json.dumps(sch), encoding="utf-8")
            assert validate(val) == ["/new_field: required property is missing"]

    d4 = tmp_path / "ref_sch"
    shutil.copytree(ROOT / ".ai/schemas", d4)
    sch2 = json.loads((d4 / "task.schema.json").read_text(encoding="utf-8"))
    sch2["$ref"] = "urn:aiflow:unavailable"
    (d4 / "task.schema.json").write_text(json.dumps(sch2), encoding="utf-8")
    with schema_directory_context(d4):
        with pytest.raises(Exception) as single:
            validate_contract("task", val)
        with pytest.raises(type(single.value)):
            with contract_validation_batch("task", 2) as validate:
                validate(val)


@pytest.mark.parametrize("count", [0, 1, 2])
@pytest.mark.parametrize("failed", [False, True])
def test_batch_callable_cannot_escape_lifetime(count: int, failed: bool) -> None:
    try:
        with contract_validation_batch("task", count) as validate:
            assert validate(valid_fixture("task")) == []
            if failed:
                raise RuntimeError("synthetic")
    except RuntimeError:
        assert failed
    with pytest.raises(ContractError) as caught:
        validate(valid_fixture("task"))
    assert caught.value.code == "CONTRACT_BATCH_CLOSED"
