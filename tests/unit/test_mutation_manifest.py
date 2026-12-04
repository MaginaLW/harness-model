"""Strict, read-only validation tests for the phase-two mutation manifest."""

from __future__ import annotations

import json
import shutil
from copy import deepcopy
from pathlib import Path
from typing import Any

import pytest

from aiflow.contracts import validate_contract
from aiflow.errors import ContractError
from aiflow.mutation_manifest import CANONICAL_MANIFEST_PATH, load_mutation_manifest

REPOSITORY_ROOT = Path(__file__).resolve().parents[2]
_DECL_ROWS = (
    (
        "MUT-V2-001",
        "V2_REQUIRED_CHECK_SET",
        "src/aiflow/policy.py",
        "_validate_cross_file",
        "drop_targeted_mutation_required_check",
        "tests/unit/test_policy.py::test_v2_policy_requires_ordered_semantic_prefix_and_fixed_required_extras",
    ),
    (
        "MUT-V2-002",
        "V2_VERIFIER_INDEPENDENCE",
        "src/aiflow/verifier_service.py",
        "validate_verifier_actor",
        "allow_same_verifier_actor",
        "tests/integration/test_verify_command.py::test_v2_actor_rejections_happen_before_plan_or_runner",
    ),
    (
        "MUT-V2-003",
        "V2_CODE_APPROVAL_REQUIRES_PASSING_EVIDENCE",
        "src/aiflow/approval.py",
        "_v2_evidence_current",
        "allow_nonpassing_required_check",
        "tests/integration/test_mutation_manifest_contract.py::test_v2_code_approval_rejects_nonpassing_required_check",
    ),
    (
        "MUT-V2-004",
        "V2_GATE_REQUIRES_KILLED_MUTATIONS",
        "src/aiflow/gate.py",
        "_v2_gate_facts",
        "accept_non_killed_mutation",
        "tests/integration/test_mutation_manifest_contract.py::test_v2_gate_rejects_non_killed_mutation",
    ),
    (
        "MUT-V2-005",
        "V2_SNAPSHOT_BINDS_VERIFICATION_FACTS",
        "src/aiflow/evidence.py",
        "validate_v2_snapshot",
        "ignore_snapshot_mismatch",
        "tests/unit/test_evidence.py::test_v2_snapshot_rejects_mutation_of_bound_verification_facts",
    ),
)


def manifest_value() -> dict[str, Any]:
    """Return a valid five-item declaration without borrowing repository state."""
    keys = (
        "mutation_id",
        "safeguard_id",
        "target",
        "target_symbol",
        "operator",
        "expected_detector",
    )
    return {
        "schema_version": "1.0",
        "manifest_id": "phase-02-critical",
        "scope": "phase-02-critical-safeguards",
        "mutations": [
            {**dict(zip(keys, row, strict=True)), "expected_outcome": "killed"}
            for row in _DECL_ROWS
        ],
    }


def write_manifest(repository: Path, value: dict[str, Any]) -> None:
    path = repository / CANONICAL_MANIFEST_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value), encoding="utf-8")


@pytest.fixture
def repository(tmp_path: Path) -> Path:
    value = manifest_value()
    schema = tmp_path / ".ai" / "schemas" / "mutation-manifest.schema.json"
    schema.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(REPOSITORY_ROOT / ".ai" / "schemas" / schema.name, schema)
    detectors: dict[Path, list[str]] = {}
    for mut in value["mutations"]:
        target = tmp_path / str(mut["target"])
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(f"def {mut['target_symbol']}():\n    return None\n", encoding="utf-8")
        d_file, d_fn = str(mut["expected_detector"]).split("::")
        detectors.setdefault(tmp_path / d_file, []).append(d_fn)
    for det, fns in detectors.items():
        det.parent.mkdir(parents=True, exist_ok=True)
        det.write_text("\n".join(f"def {fn}():\n    assert True\n" for fn in fns), encoding="utf-8")
    write_manifest(tmp_path, value)
    return tmp_path


def load_error(repository: Path) -> ContractError:
    with pytest.raises(ContractError) as caught:
        load_mutation_manifest(repository)
    return caught.value


def test_schema_accepts_closed_manifest_and_rejects_structural_faults() -> None:
    assert validate_contract("mutation-manifest", manifest_value()) == []
    for field in ("schema_version", "manifest_id", "scope", "mutations"):
        v = manifest_value()
        v.pop(field)
        assert any(
            err.startswith(f"/{field}:") for err in validate_contract("mutation-manifest", v)
        )
    extra = {**manifest_value(), "command": "not allowed"}
    assert "/command: unexpected property" in validate_contract("mutation-manifest", extra)
    for count in (0, 4, 6):
        v = manifest_value()
        v["mutations"] = (
            []
            if count == 0
            else (
                v["mutations"][:-1]
                if count == 4
                else [*v["mutations"], deepcopy(v["mutations"][-1])]
            )
        )
        assert validate_contract("mutation-manifest", v)


@pytest.mark.parametrize(
    ("field", "bad_value"),
    [
        ("operator", "run_shell_command"),
        ("mutation_id", "not a mutation id"),
        ("expected_detector", "tests/unit/test_policy.py"),
        ("expected_detector", "tests/../src/aiflow/policy.py::test_required"),
        ("expected_outcome", "survived"),
    ],
)
def test_schema_rejects_invalid_operator_id_and_pytest_nodeid(field: str, bad_value: str) -> None:
    value = manifest_value()
    value["mutations"][0][field] = bad_value
    assert validate_contract("mutation-manifest", value)


@pytest.mark.parametrize("change", ["nonobject", "order", "safeguard"])
def test_loader_rejects_noncanonical_order_or_fields(repository: Path, change: str) -> None:
    if change == "nonobject":
        (repository / CANONICAL_MANIFEST_PATH).write_text("[]", encoding="utf-8")
    else:
        value = manifest_value()
        if change == "order":
            value["mutations"].reverse()
        else:
            value["mutations"][0]["safeguard_id"] = "V2_OTHER_SAFEGUARD"
        write_manifest(repository, value)
    assert load_error(repository).code == "CONTRACT_VALIDATION_FAILED"


@pytest.mark.parametrize(
    "field", ["mutation_id", "safeguard_id", "target", "operator", "expected_detector"]
)
def test_loader_rejects_each_independent_duplicate(repository: Path, field: str) -> None:
    value = manifest_value()
    value["mutations"][1][field] = value["mutations"][0][field]
    write_manifest(repository, value)
    assert load_error(repository).code == "MUTATION_MANIFEST_DUPLICATE"


@pytest.mark.parametrize(
    "target",
    [
        "/absolute.py",
        "src\\aiflow\\policy.py",
        "src//aiflow/policy.py",
        "src/aiflow/./policy.py",
        "src/aiflow/../outside.py",
        "tests/unit/test_policy.py",
        ".ai/policy/policy.py",
        ".ai/tasks/TASK-0001/task.py",
    ],
)
def test_loader_rejects_lexically_unsafe_or_nonimplementation_targets(
    repository: Path, target: str
) -> None:
    value = manifest_value()
    value["mutations"][0]["target"] = target
    write_manifest(repository, value)
    assert load_error(repository).code == "MUTATION_MANIFEST_PATH_INVALID"


@pytest.mark.parametrize(
    ("rel", "replacement", "expected_code"),
    [
        ("src/aiflow/policy.py", None, "MUTATION_MANIFEST_TARGET_MISSING"),
        (
            "src/aiflow/policy.py",
            "def other_symbol():\n    return None\n",
            "MUTATION_MANIFEST_SYMBOL_MISSING",
        ),
        ("tests/unit/test_policy.py", None, "MUTATION_MANIFEST_DETECTOR_MISSING"),
        (
            "tests/unit/test_policy.py",
            "def test_other():\n    assert True\n",
            "MUTATION_MANIFEST_DETECTOR_MISSING",
        ),
    ],
)
def test_loader_rejects_missing_target_symbol_or_detector(
    repository: Path, rel: str, replacement: str | None, expected_code: str
) -> None:
    path = repository / rel
    if replacement is None:
        path.unlink()
    else:
        path.write_text(replacement, encoding="utf-8")
    assert load_error(repository).code == expected_code


def test_loader_returns_immutable_stable_declarations(repository: Path) -> None:
    before = (repository / CANONICAL_MANIFEST_PATH).read_bytes()
    first = load_mutation_manifest(repository)
    assert first == load_mutation_manifest(repository) and isinstance(first.mutations, tuple)
    assert first.mutations[0].target == "src/aiflow/policy.py"
    assert (repository / CANONICAL_MANIFEST_PATH).read_bytes() == before
    copy = deepcopy(manifest_value())
    copy["mutations"][0]["expected_outcome"] = "survived"
    assert load_mutation_manifest(repository).mutations[0].expected_outcome == "killed"


@pytest.mark.parametrize("escape_kind", ["target", "schemas"])
def test_loader_rejects_symlink_path_escape_deterministically(
    repository: Path, monkeypatch: pytest.MonkeyPatch, escape_kind: str
) -> None:
    """Patch the resolver boundary so Windows symlink rights are unnecessary."""
    import aiflow.mutation_manifest as mutation_manifest

    if escape_kind == "target":
        value = manifest_value()
        value["mutations"][0]["target"] = "src/aiflow/linked.py"
        write_manifest(repository, value)
        trap = repository / "src" / "aiflow" / "linked.py"
        escaped_to = repository.parent / "outside.py"
    else:
        trap = repository / ".ai" / "schemas"
        escaped_to = repository.parent / "external-schemas"
    original = mutation_manifest._resolve_path
    monkeypatch.setattr(
        mutation_manifest, "_resolve_path", lambda p: escaped_to if p == trap else original(p)
    )
    assert load_error(repository).code == "MUTATION_MANIFEST_PATH_ESCAPE"


@pytest.mark.parametrize(
    ("target_rel", "old", "new"),
    [
        (
            CANONICAL_MANIFEST_PATH.as_posix(),
            '"scope": "phase-02-critical-safeguards",',
            '"scope": "phase-02-critical-safeguards",\n  "scope": "phase-02-critical-safeguards",',
        ),
        (".ai/schemas/mutation-manifest.schema.json", None, "{not-json"),
        (".ai/schemas/mutation-manifest.schema.json", None, '{"$ref": "urn:missing"}'),
    ],
)
def test_loader_normalizes_duplicate_keys_and_unusable_schema(
    repository: Path, target_rel: str, old: str | None, new: str
) -> None:
    path = repository / target_rel
    path.write_text(
        path.read_text(encoding="utf-8").replace(old, new, 1) if old else new, encoding="utf-8"
    )
    assert load_error(repository).code == "MUTATION_MANIFEST_READ_FAILED"
