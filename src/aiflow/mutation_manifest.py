"""Read and validate the fixed Phase 02 mutation declaration manifest."""

from __future__ import annotations

import ast
import json
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path, PureWindowsPath
from typing import Any

from jsonschema.exceptions import SchemaError  # type: ignore[import-untyped]
from referencing.exceptions import CannotDetermineSpecification, Unresolvable

from aiflow.contracts import ContractValidationError, require_valid_contract_with_schema_directory
from aiflow.errors import ContractError
from aiflow.mutation_materials import (
    DuplicateJsonKeyError,
    has_bad_relative_parts,
    unique_json_object,
)

CANONICAL_MANIFEST_PATH = Path(".ai/mutations/phase-02-critical-manifest.json")
_SCHEMA_DIR = Path(".ai/schemas")
_SCHEMA_FILE = _SCHEMA_DIR / "mutation-manifest.schema.json"
_FIELDS = (
    "mutation_id",
    "safeguard_id",
    "target",
    "target_symbol",
    "operator",
    "expected_detector",
    "expected_outcome",
)
_EXPECTED = (
    (
        "MUT-V2-001",
        "V2_REQUIRED_CHECK_SET",
        "src/aiflow/policy.py",
        "_validate_cross_file",
        "drop_targeted_mutation_required_check",
        "tests/unit/test_policy.py::test_v2_policy_requires_ordered_semantic_prefix_and_fixed_required_extras",
        "killed",
    ),
    (
        "MUT-V2-002",
        "V2_VERIFIER_INDEPENDENCE",
        "src/aiflow/verifier_service.py",
        "validate_verifier_actor",
        "allow_same_verifier_actor",
        "tests/integration/test_verify_command.py::test_v2_actor_rejections_happen_before_plan_or_runner",
        "killed",
    ),
    (
        "MUT-V2-003",
        "V2_CODE_APPROVAL_REQUIRES_PASSING_EVIDENCE",
        "src/aiflow/approval.py",
        "_v2_evidence_current",
        "allow_nonpassing_required_check",
        "tests/integration/test_mutation_manifest_contract.py::test_v2_code_approval_rejects_nonpassing_required_check",
        "killed",
    ),
    (
        "MUT-V2-004",
        "V2_GATE_REQUIRES_KILLED_MUTATIONS",
        "src/aiflow/gate.py",
        "_v2_gate_facts",
        "accept_non_killed_mutation",
        "tests/integration/test_mutation_manifest_contract.py::test_v2_gate_rejects_non_killed_mutation",
        "killed",
    ),
    (
        "MUT-V2-005",
        "V2_SNAPSHOT_BINDS_VERIFICATION_FACTS",
        "src/aiflow/evidence.py",
        "validate_v2_snapshot",
        "ignore_snapshot_mismatch",
        "tests/unit/test_evidence.py::test_v2_snapshot_rejects_mutation_of_bound_verification_facts",
        "killed",
    ),
)


@dataclass(frozen=True)
class MutationDeclaration:
    mutation_id: str
    safeguard_id: str
    target: str
    target_symbol: str
    operator: str
    expected_detector: str
    expected_outcome: str


@dataclass(frozen=True)
class MutationManifest:
    schema_version: str
    manifest_id: str
    scope: str
    mutations: tuple[MutationDeclaration, ...]


def _resolve_path(path: Path) -> Path:
    """Canonicalize a filesystem path; retained as a deterministic test seam."""
    return path.resolve()


def _resolve_repo_path(root: Path, relative: str) -> Path:
    r = _resolve_path(root)
    cand = _resolve_path(r / relative)
    try:
        cand.relative_to(r)
    except ValueError as error:
        raise ContractError(
            "Mutation manifest path escapes repository", code="MUTATION_MANIFEST_PATH_ESCAPE"
        ) from error
    return cand


def _has_top_level_fn(path: Path, symbol: str) -> bool:
    try:
        mod = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    except (OSError, UnicodeDecodeError, SyntaxError):
        return False
    return any(
        isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == symbol
        for n in mod.body
    )


def load_mutation_manifest(repository_root: Path) -> MutationManifest:
    """Load the fixed manifest from ``repository_root`` without executing it."""
    root = Path(repository_root)
    m_path = _resolve_repo_path(root, CANONICAL_MANIFEST_PATH.as_posix())
    try:
        value = json.loads(m_path.read_text(encoding="utf-8"), object_pairs_hook=unique_json_object)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, DuplicateJsonKeyError) as error:
        raise ContractError(
            "Mutation manifest could not be read", code="MUTATION_MANIFEST_READ_FAILED"
        ) from error
    schema_dir, schema_file = (
        _resolve_repo_path(root, _SCHEMA_DIR.as_posix()),
        _resolve_repo_path(root, _SCHEMA_FILE.as_posix()),
    )
    if not schema_dir.is_dir() or not schema_file.is_file():
        raise ContractError(
            "Mutation manifest schema could not be read", code="MUTATION_MANIFEST_READ_FAILED"
        )
    try:
        require_valid_contract_with_schema_directory("mutation-manifest", value, schema_dir)
    except ContractValidationError:
        raise
    except (
        OSError,
        UnicodeDecodeError,
        json.JSONDecodeError,
        TypeError,
        SchemaError,
        CannotDetermineSpecification,
        Unresolvable,
    ) as error:
        raise ContractError(
            "Mutation manifest schema could not be read", code="MUTATION_MANIFEST_READ_FAILED"
        ) from error
    assert isinstance(value, dict)
    rows = [m for m in value["mutations"] if isinstance(m, Mapping)]
    for field in ("mutation_id", "safeguard_id", "target", "operator", "expected_detector"):
        if len({m[field] for m in rows}) != len(rows):
            raise ContractError(
                "Mutation manifest contains duplicate declarations",
                code="MUTATION_MANIFEST_DUPLICATE",
            )
    targets: list[tuple[Mapping[str, Any], Path]] = []
    detectors: list[tuple[Path, str]] = []
    for m in rows:
        t = str(m["target"])
        if (
            has_bad_relative_parts(t)
            or PureWindowsPath(t).is_absolute()
            or "::" in t
            or len(t.split("/")) != 3
            or not t.startswith("src/aiflow/")
            or not t.endswith(".py")
        ):
            raise ContractError(
                "Mutation target path is invalid", code="MUTATION_MANIFEST_PATH_INVALID"
            )
        targets.append((m, _resolve_repo_path(root, t)))
        d_rel, sep, d_fn = str(m["expected_detector"]).partition("::")
        if not sep or "::" in d_fn:
            raise ContractError(
                "Mutation detector is missing", code="MUTATION_MANIFEST_DETECTOR_MISSING"
            )
        detectors.append((_resolve_repo_path(root, d_rel), d_fn))
    for _m, t_path in targets:
        if not t_path.is_file():
            raise ContractError(
                "Mutation target does not exist", code="MUTATION_MANIFEST_TARGET_MISSING"
            )
    for m, t_path in targets:
        if not _has_top_level_fn(t_path, str(m["target_symbol"])):
            raise ContractError(
                "Mutation target symbol does not exist", code="MUTATION_MANIFEST_SYMBOL_MISSING"
            )
    for d_path, d_fn in detectors:
        if not d_path.is_file() or not _has_top_level_fn(d_path, d_fn):
            raise ContractError(
                "Mutation detector does not exist", code="MUTATION_MANIFEST_DETECTOR_MISSING"
            )
    if tuple(tuple(str(m[f]) for f in _FIELDS) for m in rows) != _EXPECTED:
        raise ContractValidationError(
            "mutation-manifest", ["/mutations: contract constraint failed (const)"]
        )
    return MutationManifest(
        str(value["schema_version"]),
        str(value["manifest_id"]),
        str(value["scope"]),
        tuple(MutationDeclaration(**{f: str(m[f]) for f in _FIELDS}) for m in rows),
    )
