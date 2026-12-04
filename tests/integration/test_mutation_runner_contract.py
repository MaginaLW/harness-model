"""Synthetic mutation-evidence contract test; it never calls the runner."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from types import ModuleType

import pytest

from aiflow import mutation_evidence
from aiflow.mutation_evidence import (
    MutationEvidenceArtifact,
    _canonical_bytes,
    _make_artifact,
    _sha256_bytes,
)
from aiflow.mutation_manifest import CANONICAL_MANIFEST_PATH, load_mutation_manifest
from aiflow.mutation_materials import _module_identity_matches, materials_sha256
from aiflow.mutation_runner import MutationProbe, MutationRun

REPOSITORY_ROOT = Path(__file__).resolve().parents[2]
RECORD_ID = "MUTRUN-20000101T000000Z-0000000000000000"


def test_recorder_module_with_contextmanager_matches_its_source() -> None:
    rel = "src/aiflow/mutation_evidence.py"
    assert _module_identity_matches(
        REPOSITORY_ROOT,
        {rel: (REPOSITORY_ROOT / rel).read_bytes()},
        mutation_evidence.__name__,
        mutation_evidence,
    )


@pytest.mark.parametrize(
    "previous",
    [
        b"from contextlib import contextmanager\n@contextmanager\ndef example():\n    yield 1\n",
        b"class Example:\n    def outcome(self):\n        return 1\n",
    ],
)
def test_loaded_code_must_match_the_current_subject(tmp_path: Path, previous: bytes) -> None:
    rel = "src/aiflow/example.py"
    path = tmp_path / rel
    path.parent.mkdir(parents=True)
    mod = ModuleType("aiflow.example")
    mod.__file__ = str(path)
    current = previous.replace(b"1\n", b"2\n")
    path.write_bytes(previous)
    exec(compile(previous, str(path), "exec", dont_inherit=True), vars(mod))
    path.write_bytes(current)
    assert not _module_identity_matches(tmp_path, {rel: current}, mod.__name__, mod)
    exec(compile(current, str(path), "exec", dont_inherit=True), vars(mod))
    assert _module_identity_matches(tmp_path, {rel: current}, mod.__name__, mod)


def _write_synthetic_artifact(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[Path, MutationEvidenceArtifact]:
    """Private mapper seam only: no task lookup, Git inspection, or runner call."""
    root = tmp_path / "r"
    record_root = root / ".ai" / "tasks" / "TASK-0014" / "logs" / RECORD_ID
    record_root.mkdir(parents=True)
    manifest = load_mutation_manifest(REPOSITORY_ROOT)
    materials = {item.target: b"synthetic fixture\n" for item in manifest.mutations}
    monkeypatch.setattr(mutation_evidence, "subject_materials", lambda *_: materials)
    run = MutationRun(
        manifest.manifest_id,
        "a" * 40,
        tuple(MutationProbe(item.mutation_id, 0, 1, False, 0, None) for item in manifest.mutations),
        True,
        None,
    )
    art = _make_artifact(
        root,
        "TASK-0014",
        "a" * 40,
        run=run,
        now=datetime(2000, 1, 1, tzinfo=timezone.utc),
        record_id=RECORD_ID,
        record_root=record_root,
        task={
            "repository_id": "b85e5a53-4935-4436-bdbc-c26a241bfae8",
            "branch": "synthetic",
            "base_commit": "b" * 40,
            "frozen_spec_sha256": "c" * 64,
        },
        classification={"classification_input_sha256": "d" * 64},
        policy_sha="e" * 64,
        manifest=manifest,
        manifest_sha=_sha256_bytes((REPOSITORY_ROOT / CANONICAL_MANIFEST_PATH).read_bytes()),
        runner_sha=_sha256_bytes((REPOSITORY_ROOT / "src/aiflow/mutation_runner.py").read_bytes()),
        subject_materials_sha256=materials_sha256(materials),
    )
    return root, art


def test_targeted_mutation_evidence_synthetic_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An exit-only synthetic run records the codes without claiming attribution."""
    root, artifact = _write_synthetic_artifact(tmp_path, monkeypatch)
    value = json.loads((root / artifact.evidence_ref).read_text(encoding="utf-8"))
    unsigned = {k: v for k, v in value.items() if k != "mutation_evidence_sha256"}
    assert value["record_id"] == artifact.record_id == RECORD_ID
    assert (
        value["mutation_evidence_sha256"]
        == artifact.mutation_evidence_sha256
        == _sha256_bytes(_canonical_bytes(unsigned))
    )
    assert value["schema_version"] == "2.0"
    assert [i["outcome"] for i in value["results"]] == ["unverified"] * 5
    assert value["uncovered_mutation_ids"] == [f"MUT-V2-{i:03d}" for i in range(1, 6)]
    assert len(artifact.log_refs) == 5
    for res, ref in zip(value["results"], artifact.log_refs, strict=True):
        log_path = root / ref
        log = json.loads(log_path.read_text(encoding="utf-8"))
        assert res["log_ref"] == ref and res["log_sha256"] == _sha256_bytes(log_path.read_bytes())
        assert log["outcome"] == res["outcome"] == "unverified"
        assert log["baseline_exit_code"] == res["baseline_exit_code"] == 0
        assert log["mutant_exit_code"] == res["mutant_exit_code"] == 1
        for k in (
            "mutation_id",
            "safeguard_id",
            "target",
            "target_symbol",
            "operator",
            "expected_detector",
            "expected_outcome",
        ):
            assert log[k] == res[k]
