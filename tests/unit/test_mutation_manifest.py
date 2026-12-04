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

ROOT = Path(__file__).resolve().parents[2]
_BASE = "tests/integration/test_mutation_manifest_contract.py"
_DUP_SCOPE = '"scope": "phase-02-critical-safeguards",'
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
        f"{_BASE}::test_v2_code_approval_rejects_nonpassing_required_check",
    ),
    (
        "MUT-V2-004",
        "V2_GATE_REQUIRES_KILLED_MUTATIONS",
        "src/aiflow/gate.py",
        "_v2_gate_facts",
        "accept_non_killed_mutation",
        f"{_BASE}::test_v2_gate_rejects_non_killed_mutation",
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
    ks = ("mutation_id", "safeguard_id", "target", "target_symbol", "operator", "expected_detector")
    return {
        "schema_version": "1.0",
        "manifest_id": "phase-02-critical",
        "scope": "phase-02-critical-safeguards",
        "mutations": [
            {**dict(zip(ks, r, strict=True)), "expected_outcome": "killed"} for r in _DECL_ROWS
        ],
    }


def write_manifest(repo: Path, value: dict[str, Any]) -> None:
    p = repo / CANONICAL_MANIFEST_PATH
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(value), encoding="utf-8")


@pytest.fixture
def repository(tmp_path: Path) -> Path:
    val = manifest_value()
    sch = tmp_path / ".ai/schemas/mutation-manifest.schema.json"
    sch.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(ROOT / ".ai/schemas" / sch.name, sch)
    dets: dict[Path, list[str]] = {}
    for mut in val["mutations"]:
        tgt = tmp_path / str(mut["target"])
        tgt.parent.mkdir(parents=True, exist_ok=True)
        tgt.write_text(f"def {mut['target_symbol']}():\n    return None\n", encoding="utf-8")
        df, dfn = str(mut["expected_detector"]).split("::")
        dets.setdefault(tmp_path / df, []).append(dfn)
    for det, fns in dets.items():
        det.parent.mkdir(parents=True, exist_ok=True)
        det.write_text("\n".join(f"def {fn}():\n    assert True\n" for fn in fns), encoding="utf-8")
    write_manifest(tmp_path, val)
    return tmp_path


def load_error(repo: Path) -> ContractError:
    with pytest.raises(ContractError) as caught:
        load_mutation_manifest(repo)
    return caught.value


def test_schema_accepts_closed_manifest_and_rejects_faults() -> None:
    assert validate_contract("mutation-manifest", manifest_value()) == []
    for f in ("schema_version", "manifest_id", "scope", "mutations"):
        v = manifest_value()
        v.pop(f)
        assert any(e.startswith(f"/{f}:") for e in validate_contract("mutation-manifest", v))
    assert "/command: unexpected property" in validate_contract(
        "mutation-manifest", {**manifest_value(), "command": "no"}
    )
    for n in (0, 4, 6):
        v = manifest_value()
        v["mutations"] = (
            []
            if n == 0
            else (
                v["mutations"][:-1] if n == 4 else [*v["mutations"], deepcopy(v["mutations"][-1])]
            )
        )
        assert validate_contract("mutation-manifest", v)
    for f, bv in (
        ("operator", "run_shell_command"),
        ("mutation_id", "not a id"),
        ("expected_detector", "tests/../src/x.py::t"),
        ("expected_outcome", "survived"),
    ):
        v = manifest_value()
        v["mutations"][0][f] = bv
        assert validate_contract("mutation-manifest", v)


def test_loader_rejections(repository: Path) -> None:
    def mut(**patch: Any) -> None:
        v = manifest_value()
        v["mutations"][0].update(patch)
        write_manifest(repository, v)

    base = {p: p.read_bytes() for p in repository.rglob("*") if p.is_file()}
    raw_dup = (
        (repository / CANONICAL_MANIFEST_PATH)
        .read_text("utf-8")
        .replace(_DUP_SCOPE, f"{_DUP_SCOPE}\n  {_DUP_SCOPE}", 1)
    )
    cases: tuple[tuple[str, Any, str], ...] = (
        ("file", (CANONICAL_MANIFEST_PATH.as_posix(), "[]"), "CONTRACT_VALIDATION_FAILED"),
        ("order", None, "CONTRACT_VALIDATION_FAILED"),
        ("mut", {"safeguard_id": "V2_OTHER_SAFEGUARD"}, "CONTRACT_VALIDATION_FAILED"),
        ("dup", "mutation_id", "MUTATION_MANIFEST_DUPLICATE"),
        ("dup", "target", "MUTATION_MANIFEST_DUPLICATE"),
        *(
            ("mut", {"target": t}, "MUTATION_MANIFEST_PATH_INVALID")
            for t in (
                "/abs.py",
                "src\\aiflow\\policy.py",
                "src/../outside.py",
                "tests/unit/test_policy.py",
                ".ai/policy/policy.py",
            )
        ),
        ("file", ("src/aiflow/policy.py", None), "MUTATION_MANIFEST_TARGET_MISSING"),
        (
            "file",
            ("src/aiflow/policy.py", "def other():\n    return None\n"),
            "MUTATION_MANIFEST_SYMBOL_MISSING",
        ),
        ("file", ("tests/unit/test_policy.py", None), "MUTATION_MANIFEST_DETECTOR_MISSING"),
        (
            "file",
            ("tests/unit/test_policy.py", "def test_other():\n    assert True\n"),
            "MUTATION_MANIFEST_DETECTOR_MISSING",
        ),
        ("file", (CANONICAL_MANIFEST_PATH.as_posix(), raw_dup), "MUTATION_MANIFEST_READ_FAILED"),
        (
            "file",
            (".ai/schemas/mutation-manifest.schema.json", "{not-json"),
            "MUTATION_MANIFEST_READ_FAILED",
        ),
        (
            "file",
            (".ai/schemas/mutation-manifest.schema.json", '{"$ref": "urn:missing"}'),
            "MUTATION_MANIFEST_READ_FAILED",
        ),
    )
    for kind, arg, expected in cases:
        for p, b in base.items():
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(b)
        if kind == "order":
            v = manifest_value()
            v["mutations"].reverse()
            write_manifest(repository, v)
        elif kind == "mut":
            mut(**arg)
        elif kind == "dup":
            mut(**{arg: manifest_value()["mutations"][1][arg]})
        else:
            p = repository / arg[0]
            p.unlink() if arg[1] is None else p.write_text(arg[1], encoding="utf-8")
        assert load_error(repository).code == expected


def test_loader_returns_immutable_stable_declarations(repository: Path) -> None:
    before = (repository / CANONICAL_MANIFEST_PATH).read_bytes()
    first = load_mutation_manifest(repository)
    assert first == load_mutation_manifest(repository) and isinstance(first.mutations, tuple)
    assert first.mutations[0].target == "src/aiflow/policy.py"
    assert (repository / CANONICAL_MANIFEST_PATH).read_bytes() == before


def test_loader_rejects_symlink_path_escape_deterministically(
    repository: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Patch the resolver boundary so Windows symlink rights are unnecessary."""
    import aiflow.mutation_manifest as mm

    orig = mm._resolve_path
    for trap, escaped in (
        (repository / ".ai/schemas", repository.parent / "external-schemas"),
        (repository / "src/aiflow/linked.py", repository.parent / "outside.py"),
    ):
        v = manifest_value()
        if trap.suffix == ".py":
            v["mutations"][0]["target"] = "src/aiflow/linked.py"
        write_manifest(repository, v)
        with monkeypatch.context() as mp:
            mp.setattr(mm, "_resolve_path", lambda p, t=trap, e=escaped: e if p == t else orig(p))
            assert load_error(repository).code == "MUTATION_MANIFEST_PATH_ESCAPE"
