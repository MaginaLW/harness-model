"""Synthetic, zero-worktree tests for Chapter 11.4 mutation evidence."""

from __future__ import annotations

import json
import shutil
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import FrozenInstanceError, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest

import aiflow.mutation_evidence as evidence
from aiflow import mutation_materials, mutation_protocol
from aiflow.errors import AiflowError, ContractError, StorageError
from aiflow.mutation_manifest import MutationManifest, load_mutation_manifest
from aiflow.mutation_process import ProcessLifecycle
from aiflow.mutation_runner import MutationProbe, MutationRun
from tests._support import seed_tree_sha256
from tests.integration.test_begin_close_commands import commit_all, run_git

PROJECT_ROOT = Path(__file__).resolve().parents[2]
_PRODUCTION_PREFLIGHT = evidence._preflight_targeted_mutation
_CACHED_MANIFEST: MutationManifest | None = None
_CACHED_MATERIALS: dict[str, bytes] | None = None
_MATERIAL_SEED_BASE_DIR: Path | None = None
_MATERIAL_SEED_ENTRY: tuple[Path, str] | None = None


def _lifecycle(report: bytes, code: int | None) -> ProcessLifecycle | None:
    if code is None:
        return None
    return ProcessLifecycle(
        created_suspended=True,
        assigned=True,
        initial_membership=True,
        resumed=True,
        job_empty=True,
        stdout_eof=True,
        stderr_eof=True,
        closed=True,
        terminate_requested=False,
        returncode=code,
        report_sha256=evidence._sha256_bytes(report),
    )


def _run(
    manifest: MutationManifest,
    *,
    reason=None,
    unchanged=True,
    baseline=0,
    mutant=1,
    timed_out=False,
    probe_reason=None,
) -> MutationRun:
    def report(mid: str, dig: str, fail: bool) -> bytes:
        ecase, exc, anc, sem = mutation_protocol.SIGNATURES[mid]
        cases = [
            {
                "case": c,
                "setup": "passed",
                "call": "failed" if (fail and c == ecase) else "passed",
                "teardown": "passed",
                "failure": {"exception": exc, "anchor": anc, "semantic": sem}
                if (fail and c == ecase)
                else None,
            }
            for c in mutation_protocol.CASES[mid]
        ]
        return mutation_protocol.encode_report(
            {
                "protocol": "1.0",
                "mutation_id": mid,
                "python": "3.11",
                "pytest": "9.1.1",
                "platform": "windows",
                "cases": cases,
                "imports": {"target_sha256": dig, "reference_ok": True},
                "complete": True,
            }
        )

    probes = []
    for item in manifest.mutations:
        orig = f"synthetic {item.target}\n".encode()
        b_hash, m_hash = (
            evidence._sha256_bytes(orig),
            evidence._sha256_bytes(orig + b"synthetic mutant\n"),
        )
        b_rep, m_rep = (
            report(item.mutation_id, b_hash, False),
            report(item.mutation_id, m_hash, mutant == 1),
        )
        probes.append(
            MutationProbe(
                item.mutation_id,
                baseline,
                mutant,
                timed_out,
                5,
                probe_reason,
                b_rep,
                m_rep,
                b_hash,
                m_hash,
                _lifecycle(b_rep, baseline),
                _lifecycle(m_rep, mutant),
            )
        )
    return MutationRun(manifest.manifest_id, "a" * 40, tuple(probes), unchanged, reason)


def _synthetic_materials(
    manifest: MutationManifest, source_root: Path = PROJECT_ROOT
) -> dict[str, bytes]:
    paths = {
        *(
            f"src/aiflow/{n}.py"
            for n in (
                "__init__",
                "mutation_evidence",
                "mutation_manifest",
                "mutation_materials",
                "mutation_process",
                "mutation_protocol",
                "mutation_runner",
                "mutation_reporter",
            )
        ),
        "src/aiflow/process_runner.py",
        ".ai/mutations/phase-02-critical-manifest.json",
        "tests/conftest.py",
        "tests/integration/test_begin_close_commands.py",
        "tests/fixtures/contracts/valid/evidence-v2.json",
        "pyproject.toml",
        "uv.lock",
        *(item.target for item in manifest.mutations),
        *(item.expected_detector.split("::")[0] for item in manifest.mutations),
    }
    mats = {n: (source_root / n).read_bytes().replace(b"\r\n", b"\n") for n in paths}
    for item in manifest.mutations:
        mats[item.target] = f"synthetic {item.target}\n".encode()
    return mats


def _cached_manifest() -> MutationManifest:
    global _CACHED_MANIFEST
    if _CACHED_MANIFEST is None:
        _CACHED_MANIFEST = load_mutation_manifest(PROJECT_ROOT)
    return _CACHED_MANIFEST


def _cached_materials() -> dict[str, bytes]:
    global _CACHED_MATERIALS
    if _CACHED_MATERIALS is None:
        _CACHED_MATERIALS = _synthetic_materials(_cached_manifest())
    return _CACHED_MATERIALS


@pytest.fixture(scope="module", autouse=True)
def _material_seed_guard(tmp_path_factory: pytest.TempPathFactory) -> Iterator[None]:
    global _MATERIAL_SEED_BASE_DIR, _MATERIAL_SEED_ENTRY
    _MATERIAL_SEED_BASE_DIR = tmp_path_factory.mktemp("mutation-evidence-seeds")
    _MATERIAL_SEED_ENTRY = None
    try:
        yield
        if _MATERIAL_SEED_ENTRY is not None:
            seed_path, expected = _MATERIAL_SEED_ENTRY
            assert seed_tree_sha256(seed_path) == expected, "Module material seed mutated"
    finally:
        _MATERIAL_SEED_ENTRY, _MATERIAL_SEED_BASE_DIR = None, None


def _ensure_material_seed() -> Path:
    global _MATERIAL_SEED_ENTRY
    if _MATERIAL_SEED_ENTRY is None:
        assert _MATERIAL_SEED_BASE_DIR is not None
        sd = _MATERIAL_SEED_BASE_DIR / "materials"
        sd.mkdir(parents=True, exist_ok=True)
        for name, content in _cached_materials().items():
            dst = sd / name
            dst.parent.mkdir(parents=True, exist_ok=True)
            dst.write_bytes(content)
        _MATERIAL_SEED_ENTRY = (sd, seed_tree_sha256(sd))
    return _MATERIAL_SEED_ENTRY[0]


def _prepare(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, run: MutationRun, *, authorized: bool = True
):
    root = tmp_path
    shutil.copytree(
        _ensure_material_seed(), root, dirs_exist_ok=True, copy_function=shutil.copyfile
    )
    tdir = root / ".ai/tasks/TASK-0014"
    tdir.mkdir(parents=True, exist_ok=True)
    manifest, mats, calls = _cached_manifest(), dict(_cached_materials()), {"runner": 0}
    task = {
        "task_id": "TASK-0014",
        "current_state": "IMPLEMENTING",
        "repository_id": "b85e5a53-4935-4436-bdbc-c26a241bfae8",
        "branch": "main",
        "base_commit": "b" * 40,
        "subject_commit": "a" * 40,
        "frozen_spec_sha256": "c" * 64,
    }
    cls = {"classification_input_sha256": "d" * 64}
    for attr, fn in (
        ("subject_materials", lambda *_: mats),
        ("mutation_bytes", lambda _i, d: d + b"synthetic mutant\n"),
        ("_validate_bindings", lambda *_: (task, cls, "e" * 64)),
        ("_load_manifest", lambda _: manifest),
        ("loaded_engine_matches", lambda *_: True),
        ("_preflight_targeted_mutation", lambda *_: None),
        ("_verify_recorded_action", lambda *_: None),
        ("_utc_now", lambda: datetime(2000, 1, 1, tzinfo=timezone.utc)),
        ("_nonce_hex", lambda: "0" * 16),
    ):
        monkeypatch.setattr(evidence, attr, fn)
    if authorized:
        rec, act = (
            tdir / f"action-use-{'a' * 64}.md",
            tdir / "action-v2-targeted-mutation-test.json",
        )
        rec.write_text("authorized\n", encoding="utf-8")
        act.write_text("{}\n", encoding="utf-8")
        st = rec.stat()
        use = evidence.MutationActionUse(
            "a" * 64,
            rec,
            act,
            "DU-001",
            "c" * 64,
            "e" * 64,
            "b" * 40,
            "d" * 64,
            st.st_dev,
            st.st_ino,
        )
        monkeypatch.setattr(
            evidence,
            "_consume_targeted_mutation_action",
            lambda *_a, check_inputs: (check_inputs(), use)[1],
        )
        monkeypatch.setattr(
            evidence, "_revalidate_targeted_mutation_action", lambda *_a: (task, cls, "e" * 64)
        )
        monkeypatch.setattr(evidence, "_complete_targeted_mutation_action", lambda *_a: None)
        monkeypatch.setattr(evidence, "_issue_runner_authorization", lambda *_a, **_kw: object())

    def runner(_r: Path, _s: Path, **_kw) -> MutationRun:
        calls["runner"] += 1
        return run

    monkeypatch.setattr(evidence, "run_targeted_mutations", runner)
    return root, manifest, calls


def _resign(value: dict) -> None:
    unsigned = {k: v for k, v in value.items() if k != "mutation_evidence_sha256"}
    value["mutation_evidence_sha256"] = evidence._sha256_bytes(evidence._canonical_bytes(unsigned))


def _v2_projection(artifact: dict, artifact_ref: str) -> dict[str, object]:
    return {
        "targeted_mutation": {
            "evidence_ref": artifact_ref,
            "mutation_evidence_sha256": artifact["mutation_evidence_sha256"],
            "manifest_ref": artifact["manifest_ref"],
            "results": [
                {"mutation_id": i["mutation_id"], "outcome": i["outcome"], "log_ref": i["log_ref"]}
                for i in artifact["results"]
            ],
        }
    }


def test_public_recorder_rejects_missing_action_before_runner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, _, calls = _prepare(tmp_path, monkeypatch, _run(_cached_manifest()), authorized=False)
    with pytest.raises(ContractError) as caught:
        evidence.record_targeted_mutation_evidence(root, "TASK-0014", "a" * 40)
    assert caught.value.code == "ACTION_STATE_INVALID" and calls == {"runner": 0}


@pytest.mark.parametrize("case", "not-list not-object invalid-contract".split())
def test_action_approval_inventory_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    val: object = {} if case == "not-list" else ([{}] if case == "invalid-contract" else [None])
    if case == "invalid-contract":
        monkeypatch.setattr(
            evidence,
            "require_valid_contract",
            lambda *_a: (_ for _ in ()).throw(ContractError("i", code="CONTRACT_INVALID")),
        )
    monkeypatch.setattr(evidence, "read_task_json", lambda *_a, **_kw: val)
    with pytest.raises(ContractError) as caught:
        evidence._action_approvals(tmp_path, "TASK-0014")
    assert caught.value.code == "ACTION_APPROVAL_INVALID"


def test_action_consumption_history_and_ledger_identity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        evidence,
        "read_task_record_strict",
        lambda *_a: (_ for _ in ()).throw(StorageError("u", code="STATE_EVENT_LOG_READ_FAILED")),
    )
    with pytest.raises(ContractError) as c1:
        evidence._used_action_digests(tmp_path, "TASK-0014")
    assert c1.value.code == "ACTION_APPROVAL_INVALID"
    dig = "a" * 64
    valid = {
        "approval_type": "action",
        "action_status": "consumed",
        "action_sha256": dig,
        "receipt_ref": f".ai/tasks/TASK-0014/action-use-{dig}.md",
        "receipt_device": 1,
        "receipt_inode": 2,
    }
    bad_cases: list[tuple[dict[str, object], bool]] = [
        ({"action_sha256": "invalid"}, False),
        ({"receipt_ref": None}, False),
        ({"receipt_ref": 1}, False),
        ({"receipt_device": None}, False),
        ({"receipt_device": -1}, False),
        ({"receipt_device": True}, False),
        ({"receipt_inode": None}, False),
        ({"receipt_inode": -1}, False),
        ({"receipt_inode": True}, False),
        ({}, True),
    ]
    for patch_p, dup in bad_cases:
        evs = [{"event_type": "approval_recorded", "payload": {**valid, **patch_p}}] + (
            [{"event_type": "approval_recorded", "payload": valid}] if dup else []
        )
        monkeypatch.setattr(
            evidence, "read_task_record_strict", lambda *_a, e=evs: SimpleNamespace(events=e)
        )
        with pytest.raises(ContractError) as caught:
            evidence._used_action_digests(tmp_path, "TASK-0014")
        assert caught.value.code == "ACTION_APPROVAL_INVALID"


@pytest.mark.parametrize("part", "receipt_ref receipt_device receipt_inode".split())
def test_action_revalidation_rejects_ledger_receipt_identity_mismatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, part: str
) -> None:
    dig = "a" * 64
    rec, act = tmp_path / f"action-use-{dig}.md", tmp_path / "action-v2-targeted-mutation-test.json"
    rec.write_text("authorized\n", encoding="utf-8")
    act.write_text("{}\n", encoding="utf-8")
    st = rec.stat()
    use = evidence.MutationActionUse(
        dig, rec, act, "DU-001", "b" * 64, "c" * 64, "d" * 40, "e" * 64, st.st_dev, st.st_ino
    )
    task = {
        "current_state": "VERIFYING",
        "frozen_spec_sha256": use.spec_sha256,
        "base_commit": use.base_commit,
    }
    cls = {"classification_input_sha256": use.classification_input_sha256}
    mismatched: list[str | int] = [rec.relative_to(tmp_path).as_posix(), st.st_dev, st.st_ino]
    idx = {"receipt_ref": 0, "receipt_device": 1, "receipt_inode": 2}[part]
    mismatched[idx] = "other-receipt.md" if idx == 0 else int(mismatched[idx]) + 1
    monkeypatch.setattr(evidence, "_validate_bindings", lambda *_a: (task, cls, use.policy_sha256))
    monkeypatch.setattr(evidence, "_require_no_pending_approval", lambda *_a: None)
    monkeypatch.setattr(evidence, "_require_action_task_facts", lambda *_a: {})
    monkeypatch.setattr(evidence, "_used_action_digests", lambda *_a: {dig: tuple(mismatched)})
    monkeypatch.setattr(
        evidence, "_normalized_current_action", lambda *_a, **_kw: ({"value": "bound"}, "DU-001")
    )
    with pytest.raises(ContractError) as caught:
        evidence._revalidate_targeted_mutation_action(tmp_path, "TASK-0014", "f" * 40, use)
    assert caught.value.code == "ACTION_BINDING_STALE"


def test_pending_approval_and_lock_adapters_fail_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tdir = tmp_path / "TASK-0014"
    tdir.mkdir()
    monkeypatch.setattr(evidence, "resolve_task_path", lambda *_a: tdir)
    orig_lstat = Path.lstat
    monkeypatch.setattr(
        Path,
        "lstat",
        lambda s: (
            (_ for _ in ()).throw(OSError("no"))
            if s.name == evidence.APPROVAL_MARKER
            else orig_lstat(s)
        ),
    )
    with pytest.raises(ContractError) as c_pend:
        evidence._require_no_pending_approval(tmp_path, "TASK-0014")
    assert c_pend.value.code == "ACTION_APPROVAL_PENDING"
    posix_calls: list[int] = []
    monkeypatch.setattr(evidence.os, "name", "posix")
    monkeypatch.setattr(
        evidence.importlib,
        "import_module",
        lambda _n: SimpleNamespace(
            LOCK_EX=1, LOCK_UN=2, flock=lambda _d, op: posix_calls.append(op)
        ),
    )
    fd = evidence.os.open(tmp_path / "lock1", evidence.os.O_CREAT | evidence.os.O_RDWR)
    try:
        evidence._lock_descriptor(fd)
        evidence._unlock_descriptor(fd)
    finally:
        evidence.os.close(fd)
    assert posix_calls == [1, 2]
    nt_calls: list[tuple[int, int, int]] = []
    monkeypatch.setattr(evidence.os, "name", "nt")
    monkeypatch.setattr(
        evidence.importlib,
        "import_module",
        lambda _n: SimpleNamespace(
            LK_LOCK=1, LK_UNLCK=2, locking=lambda d, op, ln: nt_calls.append((d, op, ln))
        ),
    )
    fd2 = evidence.os.open(tmp_path / "lock2", evidence.os.O_CREAT | evidence.os.O_RDWR)
    try:
        evidence._lock_descriptor(fd2)
        evidence._unlock_descriptor(fd2)
    finally:
        evidence.os.close(fd2)
    assert nt_calls == [(fd2, 1, 1), (fd2, 2, 1)]
    monkeypatch.setattr(evidence, "resolve_task_path", lambda *_a: tmp_path / "logs")
    monkeypatch.setattr(
        evidence.os, "open", lambda *_a, **_kw: (_ for _ in ()).throw(OSError("lock"))
    )
    with pytest.raises(ContractError) as c_lock:
        with evidence._locked_action_consumption(tmp_path, "TASK-0014"):
            pass
    assert c_lock.value.code == "ACTION_RECEIPT_WRITE_FAILED"


@pytest.mark.parametrize(
    ("proj", "rec", "exp"),
    [
        (
            {"unexpected": True},
            evidence.MutationEvidenceArtifact("r", "ref", "a" * 64, ()),
            "MUTATION_EVIDENCE_PROJECTION_INVALID",
        ),
        ({}, None, "MUTATION_EVIDENCE_MISSING"),
        (
            {"targeted_mutation": {"evidence_ref": "ref", "mutation_evidence_sha256": "a" * 64}},
            None,
            "MUTATION_EVIDENCE_PROJECTION_INVALID",
        ),
    ],
)
def test_v2_consumer_rejects_incomplete_projection_before_loader(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    proj: dict[str, object],
    rec: evidence.MutationEvidenceArtifact | None,
    exp: str,
) -> None:
    monkeypatch.setattr(
        evidence,
        "load_targeted_mutation_evidence",
        lambda *_a: (_ for _ in ()).throw(AssertionError("no loader")),
    )
    facts = evidence.consume_targeted_mutation_evidence(
        tmp_path, "TASK-0014", proj, recorded_artifact=rec
    )
    assert facts.passed is False and facts.reason_code == exp


def test_v2_consumer_and_round_trip_and_noncanonical_probes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manifest = _cached_manifest()
    root, _, calls = _prepare(tmp_path, monkeypatch, _run(manifest))
    rec = evidence.record_targeted_mutation_evidence(root, "TASK-0014", "a" * 40)
    art = evidence.load_targeted_mutation_evidence(root, "TASK-0014", rec.evidence_ref)
    facts = evidence.consume_targeted_mutation_evidence(
        root, "TASK-0014", _v2_projection(art, rec.evidence_ref)
    )
    assert calls == {"runner": 1} and rec.record_id == "MUTRUN-20000101T000000Z-0000000000000000"
    assert (
        rec.log_refs == tuple(i["log_ref"] for i in art["results"])
        and art["uncovered_mutation_ids"] == []
    )
    assert (
        art["schema_version"] == "2.0"
        and json.loads((root / rec.log_refs[0]).read_bytes())["baseline_report"]
    )
    assert (
        facts.passed
        and facts.reason_code is None
        and facts.results
        == tuple(_v2_projection(art, rec.evidence_ref)["targeted_mutation"]["results"])
    )
    with pytest.raises(FrozenInstanceError):
        rec.record_id = "changed"  # type: ignore[misc]


@pytest.mark.parametrize(
    "tamper", "missing digest projection survived nonobject_0 nonobject_3 nonobject_5".split()
)
def test_v2_consumer_fails_closed_on_tampered_projection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tamper: str
) -> None:
    manifest = _cached_manifest()
    root, _, _ = _prepare(
        tmp_path, monkeypatch, _run(manifest, mutant=0 if tamper == "survived" else 1)
    )
    rec = evidence.record_targeted_mutation_evidence(root, "TASK-0014", "a" * 40)
    art = evidence.load_targeted_mutation_evidence(root, "TASK-0014", rec.evidence_ref)
    proj = _v2_projection(art, rec.evidence_ref)
    mut = proj["targeted_mutation"]
    assert isinstance(mut, dict)
    if tamper == "missing":
        mut.pop("evidence_ref")
    elif tamper == "digest":
        mut["mutation_evidence_sha256"] = "0" * 64
    elif tamper == "projection":
        mut["results"] = []
    elif tamper.startswith("nonobject_"):
        mut["results"].insert(int(tamper.split("_")[1]), None)
    facts = evidence.consume_targeted_mutation_evidence(root, "TASK-0014", proj)
    assert facts.passed is False and facts.reason_code in {
        "MUTATION_EVIDENCE_MISSING",
        "MUTATION_EVIDENCE_PROJECTION_INVALID",
        "MUTATION_EVIDENCE_NOT_KILLED",
    }


@pytest.mark.parametrize(
    ("b", "m", "r", "u", "to", "pr", "exp"),
    [
        (0, 1, None, True, False, None, "killed"),
        (0, 0, None, True, False, None, "survived"),
        (0, -9, None, True, False, None, "unverified"),
        (0, 3221225781, None, True, False, None, "unverified"),
        (1, 1, None, True, False, None, "unverified"),
        (None, None, None, True, False, None, "unverified"),
        (0, 1, "CLEANUP", True, False, None, "unverified"),
        (0, 1, None, False, False, None, "unverified"),
        (0, 1, None, True, True, None, "unverified"),
        (0, 1, None, True, False, "INFRA", "unverified"),
    ],
)
def test_record_derives_closed_outcomes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, b, m, r, u, to, pr, exp
) -> None:
    manifest = _cached_manifest()
    root, _, _ = _prepare(
        tmp_path,
        monkeypatch,
        _run(manifest, baseline=b, mutant=m, reason=r, unchanged=u, timed_out=to, probe_reason=pr),
    )
    art = evidence.record_targeted_mutation_evidence(root, "TASK-0014", "a" * 40)
    loaded = evidence.load_targeted_mutation_evidence(root, "TASK-0014", art.evidence_ref)
    assert {i["outcome"] for i in loaded["results"]} == {exp}
    assert loaded["uncovered_mutation_ids"] == (
        [] if exp == "killed" else [i.mutation_id for i in manifest.mutations]
    )


@pytest.mark.parametrize("kind", "missing duplicate reorder".split())
def test_record_rejects_noncanonical_runner_probes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    run = _run(_cached_manifest())
    probes = list(run.probes)
    if kind == "missing":
        probes.pop()
    elif kind == "duplicate":
        probes[-1] = probes[0]
    else:
        probes.reverse()
    root, _, _ = _prepare(
        tmp_path,
        monkeypatch,
        MutationRun(run.manifest_id, run.subject_commit, tuple(probes), True, None),
    )
    with pytest.raises(ContractError) as caught:
        evidence.record_targeted_mutation_evidence(root, "TASK-0014", "a" * 40)
    assert caught.value.code == "MUTATION_EVIDENCE_INPUT_MISMATCH"


@pytest.mark.parametrize(
    "tamper",
    (
        "digest outcome uncovered manifest runner log_missing log_content log_hash "
        "evidence_duplicate_key log_duplicate_key record_time result_order "
        "result_declaration log_ref record_id process_drift"
    ).split(),
)
def test_loader_fails_closed_for_tampering(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tamper: str
) -> None:
    root, _, _ = _prepare(tmp_path, monkeypatch, _run(_cached_manifest()))
    art = evidence.record_targeted_mutation_evidence(root, "TASK-0014", "a" * 40)
    path = root / art.evidence_ref
    if tamper == "process_drift":
        (root / "src/aiflow/mutation_process.py").write_text("changed", encoding="utf-8")
        with pytest.raises(ContractError):
            evidence.load_targeted_mutation_evidence(root, "TASK-0014", art.evidence_ref)
        return
    val = json.loads(path.read_text(encoding="utf-8"))
    exp_code: str | None = None
    if tamper == "evidence_duplicate_key":
        path.write_text(
            path.read_text(encoding="utf-8").replace(
                '"schema_version": "2.0",',
                '"schema_version": "2.0",\n  "schema_version": "2.0",',
                1,
            ),
            encoding="utf-8",
        )
    elif tamper == "digest":
        val["branch"] = "other"
    elif tamper == "outcome":
        val["results"][0]["outcome"] = "survived"
        _resign(val)
    elif tamper == "uncovered":
        val["uncovered_mutation_ids"] = ["MUT-V2-001"]
        _resign(val)
    elif tamper == "manifest":
        val["manifest_sha256"] = "0" * 64
        _resign(val)
    elif tamper == "runner":
        val["runner_source_sha256"] = "0" * 64
        _resign(val)
    elif tamper == "record_time":
        val["generated_at"] = "2000-01-02T00:00:00Z"
        _resign(val)
    elif tamper in {"result_order", "result_declaration", "log_ref", "record_id"}:
        if tamper == "result_order":
            val["results"].reverse()
            exp_code = "MUTATION_EVIDENCE_INPUT_MISMATCH"
        elif tamper == "result_declaration":
            val["results"][0]["operator"] = "wrong"
            exp_code = "CONTRACT_VALIDATION_FAILED"
        elif tamper == "log_ref":
            val["results"][0]["log_ref"] = "elsewhere.json"
            exp_code = "CONTRACT_VALIDATION_FAILED"
        else:
            val["record_id"] = "MUTRUN-20000101T000001Z-0000000000000000"
            exp_code = "MUTATION_EVIDENCE_PATH_INVALID"
        _resign(val)
    else:
        log = root / val["results"][0]["log_ref"]
        if tamper == "log_missing":
            log.unlink()
        elif tamper == "log_content":
            log.write_text('{"x":1}', encoding="utf-8")
        elif tamper == "log_duplicate_key":
            log.write_text(
                log.read_text(encoding="utf-8").replace(
                    '"mutation_id": "MUT-V2-001",',
                    '"mutation_id": "MUT-V2-001",\n  "mutation_id": "MUT-V2-001",',
                    1,
                ),
                encoding="utf-8",
            )
            val["results"][0]["log_sha256"] = evidence._source_sha256(log)
            _resign(val)
        else:
            val["results"][0]["log_sha256"] = "0" * 64
            _resign(val)
    if tamper != "evidence_duplicate_key":
        path.write_text(json.dumps(val), encoding="utf-8")
    with pytest.raises(ContractError) as caught:
        evidence.load_targeted_mutation_evidence(root, "TASK-0014", art.evidence_ref)
    if exp_code:
        assert caught.value.code == exp_code


def test_collision_symlink_partial_write_clock_and_nonce_failures(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, _, calls = _prepare(tmp_path, monkeypatch, _run(_cached_manifest()))
    logs = root / ".ai/tasks/TASK-0014/logs"
    logs.mkdir(parents=True)
    for n in range(3):
        (logs / f"MUTRUN-20000101T000000Z-{n:016x}").mkdir()
    vals = iter(f"{n:016x}" for n in range(3))
    monkeypatch.setattr(evidence, "_nonce_hex", lambda: next(vals))
    with pytest.raises(ContractError):
        evidence.record_targeted_mutation_evidence(root, "TASK-0014", "a" * 40)
    assert calls == {"runner": 0}
    with pytest.raises(ContractError):
        evidence._relative_path("../escape", root=root)
    orig_is_sym = Path.is_symlink
    monkeypatch.setattr(Path, "is_symlink", lambda p: p.name == "logs" or orig_is_sym(p))
    rel_ev = (
        ".ai/tasks/TASK-0014/logs/MUTRUN-20000101T000000Z-0000000000000000/"
        "targeted-mutation/evidence.json"
    )
    with pytest.raises(ContractError) as c_sym:
        evidence._relative_path(rel_ev, root=root)
    assert c_sym.value.code == "MUTATION_EVIDENCE_PATH_ESCAPE"
    monkeypatch.setattr(Path, "is_symlink", orig_is_sym)
    tgt = root / "record.json"
    evidence._write_new_json(tgt, {"version": 1})
    with pytest.raises(ContractError) as c_imm:
        evidence._write_new_json(tgt, {"version": 2})
    assert c_imm.value.code == "MUTATION_EVIDENCE_IMMUTABLE_CONFLICT"


def test_log_root_symlink_partial_write_and_clock_nonce(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, _, calls = _prepare(tmp_path / "r1", monkeypatch, _run(_cached_manifest()))
    orig_w, writes = evidence._write_new_json, {"n": 0}

    def fail_w(p, v):
        writes["n"] += 1
        orig_w(p, v)
        if writes["n"] == 1:
            raise ContractError("write", code="MUTATION_EVIDENCE_WRITE_FAILED")

    monkeypatch.setattr(evidence, "_write_new_json", fail_w)
    with pytest.raises(ContractError) as c_pw:
        evidence.record_targeted_mutation_evidence(root, "TASK-0014", "a" * 40)
    assert c_pw.value.code == "MUTATION_EVIDENCE_WRITE_FAILED" and calls == {"runner": 1}
    monkeypatch.undo()
    root2, _, calls2 = _prepare(tmp_path / "r2", monkeypatch, _run(_cached_manifest()))
    for clk, nonce in (
        (datetime(2000, 1, 1), "0" * 16),
        (datetime(2000, 1, 1, tzinfo=timezone.utc), "not-a-nonce"),
    ):
        monkeypatch.setattr(evidence, "_utc_now", lambda c=clk: c)
        monkeypatch.setattr(evidence, "_nonce_hex", lambda n=nonce: n)
        with pytest.raises(ContractError) as c_id:
            evidence.record_targeted_mutation_evidence(root2, "TASK-0014", "a" * 40)
        assert c_id.value.code == "MUTATION_EVIDENCE_ID_FAILED" and calls2 == {"runner": 0}
    out = root2 / "outside"
    out.mkdir()
    try:
        (root2 / ".ai/tasks/TASK-0014/logs").symlink_to(out, target_is_directory=True)
    except OSError:
        return
    with pytest.raises(ContractError) as c_lnk:
        evidence.record_targeted_mutation_evidence(root2, "TASK-0014", "a" * 40)
    assert c_lnk.value.code == "MUTATION_EVIDENCE_PATH_INVALID"


def test_bindings_introspection_sync_and_context(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        evidence, "read_task_record_strict", lambda *_: (_ for _ in ()).throw(AiflowError("bad"))
    )
    with pytest.raises(ContractError) as c0:
        evidence._validate_bindings(tmp_path, "TASK-0014", "a" * 40)
    assert c0.value.code == "MUTATION_EVIDENCE_BINDING_STALE"
    spec = tmp_path / "spec.md"
    spec.write_text("# current spec\n", encoding="utf-8")
    task = {
        "repository_id": "b85e5a53-4935-4436-bdbc-c26a241bfae8",
        "branch": "main",
        "base_commit": "b" * 40,
        "subject_commit": "a" * 40,
        "frozen_spec_sha256": evidence.specification_digest("# current spec\n"),
        "allowed_scope": ["src/**"],
        "decision_units": [],
    }
    cls = {
        "base_commit": "b" * 40,
        "subject_commit": "9" * 40,
        "policy_sha256": "e" * 64,
        "classification_input_sha256": "d" * 64,
    }
    monkeypatch.setattr(
        evidence,
        "read_task_record_strict",
        lambda *_: SimpleNamespace(
            task=task, events=({"event_type": "subject_commit_synchronized"},)
        ),
    )
    monkeypatch.setattr(
        evidence,
        "evaluate_verification_git_context",
        lambda *_a, **_kw: SimpleNamespace(
            gate_eligible=True,
            subject_commit="a" * 40,
            attestation_head="a" * 40,
            committed_scope=SimpleNamespace(passed=True),
            attestation_scope=SimpleNamespace(passed=True),
            worktree_scope=SimpleNamespace(passed=True),
        ),
    )
    monkeypatch.setattr(evidence, "commits_are_ancestral", lambda *_a, **_kw: True, raising=False)
    monkeypatch.setattr(evidence, "resolve_task_path", lambda *_: spec)
    monkeypatch.setattr(evidence, "read_task_json", lambda *_a, **_kw: cls)
    monkeypatch.setattr(evidence, "load_policy_bundle", lambda *_: SimpleNamespace(sha256="e" * 64))
    sync = {"v": True}
    monkeypatch.setattr(
        evidence, "current_classification_input_digest", lambda *_: ("d" * 64, sync["v"])
    )
    assert evidence._validate_bindings(tmp_path, "TASK-0014", "a" * 40) == (task, cls, "e" * 64)
    sync["v"] = False
    with pytest.raises(ContractError) as c1:
        evidence._validate_bindings(tmp_path, "TASK-0014", "a" * 40)
    assert c1.value.code == "MUTATION_EVIDENCE_BINDING_STALE"
    monkeypatch.setattr(
        evidence, "resolve_task_path", lambda *_: (_ for _ in ()).throw(AiflowError("bad"))
    )
    with pytest.raises(ContractError) as c2:
        evidence._validate_bindings(tmp_path, "TASK-0014", "a" * 40)
    assert c2.value.code == "MUTATION_EVIDENCE_BINDING_STALE"


@pytest.mark.parametrize(
    "failure", [None, *"gate subject committed attestation worktree ancestry".split()]
)
def test_bindings_require_a_current_final_git_assessment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str | None
) -> None:
    sub, head = "a" * 40, "f" * 40
    task = {
        "repository_id": "repo",
        "branch": "main",
        "base_commit": "b" * 40,
        "subject_commit": sub,
        "frozen_spec_sha256": "c" * 64,
        "allowed_scope": ["src/**"],
        "decision_units": [],
    }
    cls = {
        "base_commit": task["base_commit"],
        "subject_commit": sub,
        "policy_sha256": "d" * 64,
        "classification_input_sha256": "e" * 64,
    }
    scopes = {
        n: SimpleNamespace(passed=failure != n) for n in ("committed", "attestation", "worktree")
    }
    assess = SimpleNamespace(
        gate_eligible=failure != "gate",
        subject_commit=head if failure == "subject" else sub,
        attestation_head=head,
        committed_scope=scopes["committed"],
        attestation_scope=scopes["attestation"],
        worktree_scope=scopes["worktree"],
    )
    calls, anc_calls = [], []
    spec = tmp_path / "spec.md"
    spec.write_text("# current spec\n", encoding="utf-8")
    monkeypatch.setattr(
        evidence, "read_task_record_strict", lambda *_a: SimpleNamespace(task=task, events=())
    )
    monkeypatch.setattr(
        evidence,
        "collect_git_context",
        lambda *_a: SimpleNamespace(repository_id="repo", branch="main", head=head),
    )
    monkeypatch.setattr(evidence, "resolve_task_path", lambda *_a: spec)
    monkeypatch.setattr(evidence, "read_task_json", lambda *_a, **_kw: cls)
    monkeypatch.setattr(
        evidence, "load_policy_bundle", lambda *_a: SimpleNamespace(sha256="d" * 64)
    )
    monkeypatch.setattr(evidence, "specification_digest", lambda *_a: "c" * 64)
    monkeypatch.setattr(
        evidence, "current_classification_input_digest", lambda *_a: ("e" * 64, False)
    )
    monkeypatch.setattr(
        evidence,
        "evaluate_verification_git_context",
        lambda *a, **kw: (calls.append((a, kw)), assess)[1],
        raising=False,
    )
    monkeypatch.setattr(
        evidence,
        "commits_are_ancestral",
        lambda *a, **kw: (anc_calls.append((a, kw)), failure != "ancestry")[1],
        raising=False,
    )
    if failure is None:
        assert evidence._validate_bindings(tmp_path, "TASK-0015", sub) == (task, cls, "d" * 64)
    else:
        with pytest.raises(ContractError) as caught:
            evidence._validate_bindings(tmp_path, "TASK-0015", sub)
        assert caught.value.code == "MUTATION_EVIDENCE_BINDING_STALE"
    assert (
        len(calls) == 1
        and calls[0][1]["mode"] == "final"
        and calls[0][1]["binding"].subject_commit == sub
    )
    assert len(anc_calls) == (1 if failure in {None, "ancestry"} else 0)


@pytest.mark.parametrize(
    ("sub", "assess", "exp"),
    [
        ("not-a-commit", None, "MUTATION_EVIDENCE_SUBJECT_INVALID"),
        ("a" * 40, AiflowError("git"), "MUTATION_EVIDENCE_SUBJECT_INVALID"),
        (
            "a" * 40,
            SimpleNamespace(
                gate_eligible=False,
                subject_commit="a" * 40,
                committed_scope=SimpleNamespace(passed=True),
                attestation_scope=SimpleNamespace(passed=True),
                worktree_scope=SimpleNamespace(passed=True),
            ),
            "MUTATION_EVIDENCE_BINDING_STALE",
        ),
    ],
)
def test_binding_subject_and_context_fail_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, sub: str, assess: object, exp: str
) -> None:
    monkeypatch.setattr(
        evidence,
        "read_task_record_strict",
        lambda *_: SimpleNamespace(
            task={
                "subject_commit": sub,
                "repository_id": "r",
                "branch": "m",
                "base_commit": "b" * 40,
                "allowed_scope": ["src/**"],
            },
            events=(),
        ),
    )
    if isinstance(assess, Exception):
        monkeypatch.setattr(
            evidence,
            "evaluate_verification_git_context",
            lambda *_a, **_kw: (_ for _ in ()).throw(assess),
        )
    elif assess is not None:
        monkeypatch.setattr(
            evidence, "evaluate_verification_git_context", lambda *_a, **_kw: assess
        )
    with pytest.raises(ContractError) as caught:
        evidence._validate_bindings(tmp_path, "TASK-0014", sub)
    assert caught.value.code == exp


def test_small_helpers_reserve_manifest_and_loader_internal_semantics(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert evidence._utc_now().tzinfo is timezone.utc and len(evidence._nonce_hex()) == 16
    assert evidence._load_manifest(PROJECT_ROOT).mutations and not evidence._record_time_matches(
        "bad", "2000-01-01T00:00:00Z"
    )
    arr = tmp_path / "array.json"
    arr.write_text("[]", encoding="utf-8")
    for fn, code in (
        (lambda: evidence._read_json(arr), "MUTATION_EVIDENCE_LOG_INVALID"),
        (lambda: evidence._source_sha256(tmp_path / "m"), "MUTATION_EVIDENCE_INPUT_MISMATCH"),
        (
            lambda: evidence._write_new_json(tmp_path / "i.json", {"i": {1, 2}}),
            "MUTATION_EVIDENCE_WRITE_FAILED",
        ),
        (
            lambda: evidence._validate_run(_cached_manifest(), None, "a" * 40),
            "MUTATION_EVIDENCE_INPUT_MISMATCH",
        ),
    ):  # type: ignore[arg-type]
        with pytest.raises(ContractError) as caught:
            fn()
        assert caught.value.code == code
    for bad_ref in ("", "bad", ".ai/tasks/TASK-0015/logs/x/targeted-mutation/evidence.json"):
        with pytest.raises(ContractError) as c_ref:
            evidence.load_targeted_mutation_evidence(tmp_path, "TASK-0014", bad_ref)
        assert c_ref.value.code == "MUTATION_EVIDENCE_PATH_INVALID"
    monkeypatch.setattr(
        evidence, "load_mutation_manifest", lambda *_: (_ for _ in ()).throw(ValueError("bad"))
    )
    with pytest.raises(ContractError) as c_man:
        evidence._load_manifest(tmp_path)
    assert c_man.value.code == "MUTATION_EVIDENCE_INPUT_MISMATCH"
    monkeypatch.undo()
    root, _, _ = _prepare(tmp_path / "sem", monkeypatch, _run(_cached_manifest(), mutant=0))
    art = evidence.record_targeted_mutation_evidence(root, "TASK-0014", "a" * 40)
    p = root / art.evidence_ref
    val = json.loads(p.read_text(encoding="utf-8"))
    val["results"][0]["operator"] = "different-but-well-formed"
    _resign(val)
    p.write_text(json.dumps(val), encoding="utf-8")
    monkeypatch.setattr(evidence, "require_valid_contract", lambda *_: None)
    with pytest.raises(ContractError) as c_op:
        evidence.load_targeted_mutation_evidence(root, "TASK-0014", art.evidence_ref)
    assert c_op.value.code == "MUTATION_EVIDENCE_INPUT_MISMATCH"
    val["results"][0]["operator"] = _cached_manifest().mutations[0].operator
    val["results"].reverse()
    _resign(val)
    p.write_text(json.dumps(val), encoding="utf-8")
    with pytest.raises(ContractError) as c_rev:
        evidence.load_targeted_mutation_evidence(root, "TASK-0014", art.evidence_ref)
    assert c_rev.value.code == "MUTATION_EVIDENCE_INPUT_MISMATCH"
    val["results"].reverse()
    val["uncovered_mutation_ids"] = []
    _resign(val)
    p.write_text(json.dumps(val), encoding="utf-8")
    with pytest.raises(ContractError) as c_unc:
        evidence.load_targeted_mutation_evidence(root, "TASK-0014", art.evidence_ref)
    assert c_unc.value.code == "MUTATION_EVIDENCE_SEMANTICS_INVALID"


def test_reserve_and_contract_key_error_branches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    logs = tmp_path / ".ai/tasks/TASK-0014/logs"
    monkeypatch.setattr(
        evidence, "task_root", lambda *_: (_ for _ in ()).throw(AiflowError("task root"))
    )
    with pytest.raises(ContractError) as c1:
        evidence._reserve_record_root(
            tmp_path, "TASK-0014", datetime(2000, 1, 1, tzinfo=timezone.utc)
        )
    assert c1.value.code == "MUTATION_EVIDENCE_PATH_ESCAPE"
    monkeypatch.setattr(evidence, "task_root", lambda *_: tmp_path / ".ai/tasks")
    monkeypatch.setattr(
        evidence, "resolve_task_path", lambda *_: (_ for _ in ()).throw(AiflowError("resolved"))
    )
    with pytest.raises(ContractError) as c2:
        evidence._reserve_record_root(
            tmp_path, "TASK-0014", datetime(2000, 1, 1, tzinfo=timezone.utc)
        )
    assert c2.value.code == "MUTATION_EVIDENCE_PATH_ESCAPE"
    monkeypatch.setattr(evidence, "resolve_task_path", lambda *_: logs)
    orig_mkdir = Path.mkdir
    monkeypatch.setattr(
        Path,
        "mkdir",
        lambda p, *a, **kw: (
            (_ for _ in ()).throw(OSError("ro")) if p == logs else orig_mkdir(p, *a, **kw)
        ),
    )
    with pytest.raises(ContractError) as c3:
        evidence._reserve_record_root(
            tmp_path, "TASK-0014", datetime(2000, 1, 1, tzinfo=timezone.utc)
        )
    assert c3.value.code == "MUTATION_EVIDENCE_ID_FAILED"
    monkeypatch.setattr(Path, "mkdir", orig_mkdir)
    logs.mkdir(parents=True)
    monkeypatch.setattr(evidence, "_nonce_hex", lambda: "bad")
    with pytest.raises(ContractError) as c4:
        evidence._reserve_record_root(
            tmp_path, "TASK-0014", datetime(2000, 1, 1, tzinfo=timezone.utc)
        )
    assert c4.value.code == "MUTATION_EVIDENCE_ID_FAILED"
    monkeypatch.setattr(evidence, "_nonce_hex", lambda: "0" * 16)
    monkeypatch.setattr(Path, "is_symlink", lambda p: p.name.startswith("MUTRUN-"))
    with pytest.raises(ContractError) as c5:
        evidence._reserve_record_root(
            tmp_path, "TASK-0014", datetime(2000, 1, 1, tzinfo=timezone.utc)
        )
    assert c5.value.code == "MUTATION_EVIDENCE_PATH_ESCAPE"
    monkeypatch.setattr(Path, "is_symlink", lambda p: p == logs)
    with pytest.raises(ContractError) as c6:
        evidence._reserve_record_root(
            tmp_path, "TASK-0014", datetime(2000, 1, 1, tzinfo=timezone.utc)
        )
    assert c6.value.code == "MUTATION_EVIDENCE_PATH_INVALID"

    class BadClock:
        tzinfo = timezone.utc
        utcoffset = staticmethod(lambda: timezone.utc.utcoffset(None))
        astimezone = staticmethod(lambda _z: (_ for _ in ()).throw(ValueError("clock")))

    monkeypatch.setattr(Path, "is_symlink", lambda _: False)
    with pytest.raises(ContractError) as c7:
        evidence._reserve_record_root(tmp_path, "TASK-0014", BadClock())  # type: ignore[arg-type]
    assert c7.value.code == "MUTATION_EVIDENCE_ID_FAILED"


def test_manifest_and_contract_key_errors_before_runner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, _, calls = _prepare(tmp_path / "m1", monkeypatch, _run(_cached_manifest()))
    monkeypatch.setattr(
        evidence,
        "_load_manifest",
        lambda *_: (_ for _ in ()).throw(
            ContractError("bad", code="MUTATION_EVIDENCE_INPUT_MISMATCH")
        ),
    )
    with pytest.raises(ContractError) as c1:
        evidence.record_targeted_mutation_evidence(root, "TASK-0014", "a" * 40)
    assert c1.value.code == "MUTATION_EVIDENCE_INPUT_MISMATCH" and calls == {"runner": 0}
    monkeypatch.undo()
    root2, _, _ = _prepare(tmp_path / "m2", monkeypatch, _run(_cached_manifest()))
    monkeypatch.setattr(
        evidence, "require_valid_contract", lambda *_: (_ for _ in ()).throw(KeyError("x"))
    )
    with pytest.raises(ContractError) as c2:
        evidence.record_targeted_mutation_evidence(root2, "TASK-0014", "a" * 40)
    assert c2.value.code == "MUTATION_EVIDENCE_SEMANTICS_INVALID"


def test_material_closure_and_loaded_identity_and_hashed_log(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths = (
        "src/aiflow/__init__.py",
        "tests/conftest.py",
        ".ai/policy/r.yml",
        ".ai/schemas/s.json",
        ".ai/mutations/m.json",
        ".ai/templates/t.yaml",
        "pyproject.toml",
        "uv.lock",
        ".gitattributes",
    )
    mats = {n: b"sample\n" for n in paths}
    for n, d in mats.items():
        p = tmp_path / n
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(d)
    assert mutation_materials.checkout_matches_materials(tmp_path, mats)
    (tmp_path / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    assert not mutation_materials.checkout_matches_materials(tmp_path, mats)
    mats["pytest.ini"] = b"[pytest]\n"
    assert mutation_materials.checkout_matches_materials(tmp_path, mats)
    (tmp_path / "src/sitecustomize.py").write_text("pass\n", encoding="utf-8")
    assert not mutation_materials.checkout_matches_materials(tmp_path, mats)
    for miss in ("src", "uv.lock"):
        with monkeypatch.context() as m:
            (tmp_path / miss).rename(tmp_path / "omitted")
            assert not mutation_materials.checkout_matches_materials(tmp_path, mats)
            (tmp_path / "omitted").rename(tmp_path / miss)
            m.setattr(Path, "iterdir", lambda _p: (_ for _ in ()).throw(PermissionError("deny")))
            assert not mutation_materials.checkout_matches_materials(tmp_path, mats)
    # _module_identity_matches and loaded_engine_matches
    mp = tmp_path / "modtest/src/aiflow/example.py"
    mp.parent.mkdir(parents=True)
    mp.write_bytes(b"def example():\n    return 1\n")
    mod = ModuleType("aiflow.example")
    mod.__file__ = str(mp)
    exec(
        compile(b"def example():\n    return 1\n", str(mp), "exec", dont_inherit=True), mod.__dict__
    )
    assert mutation_materials._module_identity_matches(
        tmp_path / "modtest",
        {"src/aiflow/example.py": b"def example():\n    return 1\n"},
        "aiflow.example",
        mod,
    )
    mod.example = lambda: None
    mod.example.__module__ = "aiflow.example"
    assert not mutation_materials._module_identity_matches(
        tmp_path / "modtest",
        {"src/aiflow/example.py": b"def example():\n    return 1\n"},
        "aiflow.example",
        mod,
    )
    # _read_hashed_log & oversized
    lp = tmp_path / "log.json"
    lp.write_bytes(b'{"value":1}')
    reads, orig_b = [], evidence._bounded_bytes
    monkeypatch.setattr(
        evidence,
        "_bounded_bytes",
        lambda p, lim: (reads.append(p), orig_b(p, lim), p.write_bytes(b'{"value":2}'))[1],
    )
    assert evidence._read_hashed_log(lp, evidence._sha256_bytes(b'{"value":1}')) == {
        "value": 1
    } and reads == [lp]
    monkeypatch.undo()
    huge = tmp_path / "huge.json"
    huge.write_bytes(b"x" * (evidence._MAX_ARTIFACT_BYTES + 1))
    for fn in (
        lambda: evidence._read_json(huge),
        lambda: evidence._read_hashed_log(huge, "a" * 64),
    ):
        with pytest.raises(ContractError):
            fn()


def _record_synthetic_launch(
    root: Path,
    task_id: str,
    artifact: evidence.MutationEvidenceArtifact,
    now: datetime,
    monkeypatch: pytest.MonkeyPatch,
):
    """Write the consumed and completed action receipts and the exclusive launch claim."""
    tdir = root / ".ai/tasks" / task_id
    sub, base, spec, policy, c_sha = "a" * 40, "b" * 40, "c" * 64, "e" * 64, "d" * 64
    ev_t = now.isoformat(timespec="seconds").replace("+00:00", "Z")
    exp = (now + timedelta(days=1)).isoformat(timespec="seconds").replace("+00:00", "Z")
    action = {
        "decision_unit_id": "DU-001",
        "classification_input_sha256": c_sha,
        "action_type": "targeted_mutation_v2",
        "target": task_id,
        "parameter_summary": "fixed tests",
        "subject_commit": sub,
        "conditions": [],
        "expires_at": exp,
        "single_use": True,
    }
    afile = tdir / "action-v2-targeted-mutation-test.json"
    afile.write_text(json.dumps(action), encoding="utf-8")
    dig = evidence.canonical_action_sha256(
        evidence.validate_action_file(action, subject_commit=sub)
    )
    app = {
        "schema_version": "1.0",
        "task_id": task_id,
        "decision_unit_id": "DU-001",
        "approval_type": "action",
        "actor": "project-owner",
        "reason": "approved",
        "spec_sha256": spec,
        "policy_sha256": policy,
        "base_commit": base,
        "subject_commit": sub,
        "approved_at": ev_t,
        "action_sha256": dig,
        "expires_at": exp,
        "single_use": True,
    }
    approvals, events = (
        [app],
        [
            {
                "event_type": "approval_recorded",
                "occurred_at": ev_t,
                "payload": {"approval_type": "action", "approvals": [app]},
            }
        ],
    )
    task = {"current_state": "IMPLEMENTING", "frozen_spec_sha256": spec, "base_commit": base}
    unit = {
        "decision_unit_id": "DU-001",
        "permission_requirements": ["action_approval"],
        "verification_requirements": {"targeted_mutation_required": True},
    }
    monkeypatch.setattr(
        evidence, "read_task_record_strict", lambda *_: SimpleNamespace(events=events)
    )
    monkeypatch.setattr(evidence, "_action_approvals", lambda *_: tuple(approvals))
    monkeypatch.setattr(evidence, "parse_decision_units", lambda *_: [unit])
    with monkeypatch.context() as w:
        w.setattr(
            evidence,
            "record_task_event",
            lambda _r, _t, *, event_type, actor, payload: events.append(
                {"event_type": event_type, "occurred_at": ev_t, "payload": payload}
            ),
        )
        w.setattr(evidence, "_utc_text", lambda: ev_t)
        w.setattr(
            evidence, "_current_targeted_mutation_action", lambda *_: (dig, action, afile, "DU-001")
        )
        use = evidence._consume_targeted_mutation_action(
            root,
            task_id,
            sub,
            task,
            {"classification_input_sha256": c_sha},
            policy,
            check_inputs=lambda: None,
        )
        w.setattr(
            evidence,
            "_revalidate_targeted_mutation_action",
            lambda *_: (task, {"classification_input_sha256": c_sha}, policy),
        )
        evidence._authorize_targeted_mutation_runner_launch(
            root,
            task_id,
            sub,
            action_sha256=use.action_sha256,
            receipt_path=use.receipt_path,
            action_path=use.action_path,
            decision_unit_id=use.decision_unit_id,
            spec_sha256=spec,
            policy_sha256=policy,
            base_commit=base,
            classification_input_sha256=c_sha,
            receipt_device=use.receipt_device,
            receipt_inode=use.receipt_inode,
        )
        evidence._complete_targeted_mutation_action(use, artifact)
    return use, events, approvals


@pytest.mark.parametrize(
    "tamper",
    [
        None,
        *(
            "expiry missing_approval late_approval amended_receipt wrong_material "
            "missing_consumption missing_launch wrong_subject false_single_use "
            "wrong_inode_type late_launch"
        ).split(),
    ],
)
def test_current_action_receipt_is_replayed_at_consumption_time(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tamper: str | None
) -> None:
    tid, manifest = "TASK-0014", _cached_manifest()
    orig_fns = (
        evidence._consume_targeted_mutation_action,
        evidence._complete_targeted_mutation_action,
        evidence._verify_recorded_action,
    )
    root, _, _ = _prepare(tmp_path, monkeypatch, _run(manifest))
    rec = evidence.record_targeted_mutation_evidence(root, tid, "a" * 40)
    art = json.loads((root / rec.evidence_ref).read_bytes())
    for fn in orig_fns:
        monkeypatch.setattr(evidence, fn.__name__, fn)
    use, events, approvals = _record_synthetic_launch(
        root, tid, rec, datetime(2000, 1, 1, tzinfo=timezone.utc), monkeypatch
    )
    claim = use.receipt_path.parent / "logs" / f"action-launch-{use.action_sha256}.json"
    if tamper == "expiry":
        events[-1]["occurred_at"] = "2002-01-01T00:00:00Z"
    elif tamper == "missing_approval":
        approvals.clear()
    elif tamper == "late_approval":
        events.reverse()
    elif tamper in {"amended_receipt", "wrong_material"}:
        with use.receipt_path.open("a", encoding="utf-8") as s:
            s.write(
                "- Approval consumed: `false`\n"
                if tamper == "amended_receipt"
                else "- Canonical mutation-evidence SHA-256: changed\n"
            )
    elif tamper == "missing_consumption":
        events.pop()
    elif tamper == "missing_launch":
        claim.unlink()
    elif tamper is not None:
        fields = json.loads(claim.read_bytes())
        k, v = {
            "wrong_subject": ("subject_commit", "0" * 40),
            "false_single_use": ("single_use", False),
            "wrong_inode_type": ("receipt_inode", str(use.receipt_inode)),
            "late_launch": ("claimed_at", "2003-01-01T00:00:00Z"),
        }[tamper]
        fields[k] = v
        claim.write_text(json.dumps(fields), encoding="utf-8")
    facts = evidence.consume_targeted_mutation_evidence(
        root, tid, _v2_projection(art, rec.evidence_ref)
    )
    assert facts.passed is (tamper is None) and facts.reason_code == (
        None if tamper is None else "MUTATION_EVIDENCE_INVALID"
    )


@pytest.mark.parametrize(
    "failure",
    (
        "runtime missing_pytest identity subject_bytes unreviewed_detector job "
        "unsupported_platform python lock_drift"
    ).split(),
)
def test_preflight_and_reservation_drift_reject_before_consuming_action(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    root, _, calls = _prepare(tmp_path, monkeypatch, _run(_cached_manifest()), authorized=False)
    tdir = root / ".ai/tasks/TASK-0014"
    monkeypatch.setattr(
        evidence,
        "_current_targeted_mutation_action",
        lambda *_: (
            "1" * 64,
            {"expires_at": "2099-01-01T00:00:00Z"},
            tdir / "action.json",
            "DU-001",
        ),
    )
    if failure == "lock_drift":
        mats = dict(evidence.subject_materials(root, "a" * 40))
        real_lock = evidence._locked_action_consumption
        monkeypatch.setattr(evidence, "subject_materials", lambda *_: dict(mats))

        @contextmanager
        def drift(*a):
            with real_lock(*a):
                mats["tests/conftest.py"] = b"# changed\n"
                yield

        monkeypatch.setattr(evidence, "_locked_action_consumption", drift)
    else:
        monkeypatch.setattr(evidence, "_preflight_targeted_mutation", _PRODUCTION_PREFLIGHT)
        monkeypatch.setattr(
            evidence, "sys", SimpleNamespace(platform="win32", version_info=(3, 11))
        )
        monkeypatch.setattr(evidence.metadata, "version", lambda _: "9.1.1")
        monkeypatch.setattr(evidence, "preflight_mutation_runtime", lambda *_: None)
        monkeypatch.setattr(evidence, "assert_no_checkout_filters", lambda *_: None)
        _PRODUCTION_PREFLIGHT(root, "a" * 40, evidence.subject_materials(root, "a" * 40), True)
        if failure == "unsupported_platform":
            evidence.sys.platform = "linux"
        elif failure == "python":
            evidence.sys.version_info = (3, 12)
        elif failure == "runtime":
            monkeypatch.setattr(evidence.metadata, "version", lambda _: "0.0")
        elif failure == "missing_pytest":
            monkeypatch.setattr(
                evidence.metadata,
                "version",
                lambda _n: (_ for _ in ()).throw(evidence.metadata.PackageNotFoundError("pytest")),
            )
        elif failure == "identity":
            monkeypatch.setattr(evidence, "loaded_engine_matches", lambda *_: False)
        elif failure == "unreviewed_detector":
            mats = dict(evidence.subject_materials(root, "a" * 40))
            mats["tests/unit/test_policy.py"] += b"# changed\n"
            (root / "tests/unit/test_policy.py").write_bytes(mats["tests/unit/test_policy.py"])
            monkeypatch.setattr(evidence, "subject_materials", lambda *_: mats)
        elif failure == "job":
            monkeypatch.setattr(
                evidence,
                "preflight_mutation_runtime",
                lambda *_: (_ for _ in ()).throw(
                    ContractError("Job", code="MUTATION_EVIDENCE_INPUT_MISMATCH")
                ),
            )
        else:
            (root / "src/aiflow/mutation_process.py").write_text("drift", encoding="utf-8")
    with pytest.raises(ContractError) as caught:
        evidence.record_targeted_mutation_evidence(root, "TASK-0014", "a" * 40)
    assert (
        caught.value.code == "MUTATION_EVIDENCE_INPUT_MISMATCH"
        and not list(tdir.glob("action-use-*.md"))
        and not (tdir / "events.jsonl").exists()
        and calls["runner"] == 0
    )


@pytest.mark.parametrize("moment", "initial locked".split())
def test_tracked_checkout_filter_rejects_before_action_receipt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, moment: str
) -> None:
    root, _, calls = _prepare(tmp_path, monkeypatch, _run(_cached_manifest()), authorized=False)
    doc = root / "docs/fixture.txt"
    doc.parent.mkdir()
    doc.write_bytes(b"outside\n")
    run_git(root, "init", "-b", "main")
    commit_all(root, "Synthetic checkout")
    sub = run_git(root, "rev-parse", "HEAD")
    attrs, tdir = root / ".git/info/attributes", root / ".ai/tasks/TASK-0014"
    monkeypatch.setattr(
        evidence,
        "_current_targeted_mutation_action",
        lambda *_: (
            "1" * 64,
            {"expires_at": "2099-01-01T00:00:00Z"},
            tdir / "action.json",
            "DU-001",
        ),
    )
    monkeypatch.setattr(evidence, "_preflight_targeted_mutation", _PRODUCTION_PREFLIGHT)
    monkeypatch.setattr(evidence, "sys", SimpleNamespace(platform="win32", version_info=(3, 11)))
    monkeypatch.setattr(evidence.metadata, "version", lambda _: "9.1.1")
    monkeypatch.setattr(evidence, "preflight_mutation_runtime", lambda *_: None)
    real_lock, entered = evidence._locked_action_consumption, []

    @contextmanager
    def reserve(*a):
        with real_lock(*a):
            entered.append(True)
            if moment == "locked":
                attrs.write_bytes(b"docs/fixture.txt filter=unconfigured-fixture\n")
            yield

    if moment == "initial":
        attrs.write_bytes(b"docs/fixture.txt filter=unconfigured-fixture\n")
    monkeypatch.setattr(evidence, "_locked_action_consumption", reserve)
    with pytest.raises(ContractError) as caught:
        evidence.record_targeted_mutation_evidence(root, "TASK-0014", sub)
    assert (
        caught.value.code == "MUTATION_WORKSPACE_INVALID"
        and entered == ([True] if moment == "locked" else [])
        and not list(tdir.glob("action-use-*.md"))
        and calls["runner"] == 0
    )


def _record_historical_exits(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    manifest = _cached_manifest()
    root, _, _ = _prepare(tmp_path, monkeypatch, _run(manifest))
    art = evidence.record_targeted_mutation_evidence(root, "TASK-0014", "a" * 40)
    ap = root / art.evidence_ref
    data = json.loads(ap.read_text(encoding="utf-8"))
    data["schema_version"] = "1.0"
    data.pop("subject_materials_sha256")
    for r in data["results"]:
        lp = root / r["log_ref"]
        log = json.loads(lp.read_text(encoding="utf-8"))
        for k in (
            "baseline_report",
            "mutant_report",
            "baseline_target_sha256",
            "mutant_target_sha256",
            "baseline_lifecycle",
            "mutant_lifecycle",
        ):
            del log[k]
        lp.write_bytes(json.dumps(log, indent=2).encode("utf-8") + b"\n")
        r["log_sha256"] = evidence._source_sha256(lp)
    _resign(data)
    ap.write_text(json.dumps(data), encoding="utf-8")
    return root, manifest, art, data


def test_historical_v1_and_missing_and_unrelated_task(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    missing_rel = (
        ".ai/tasks/TASK-0014/logs/MUTRUN-20000101T000000Z-0000000000000000/"
        "targeted-mutation/evidence.json"
    )
    missing = evidence.read_historical_mutation_evidence(tmp_path, "TASK-0014", missing_rel)
    assert missing.integrity == "unknown" and missing.exit_outcomes == ()
    root, manifest, art, data = _record_historical_exits(tmp_path / "h", monkeypatch)
    hist = evidence.read_historical_mutation_evidence(root, "TASK-0014", art.evidence_ref)
    assert (
        hist.integrity == "unknown"
        and hist.exit_outcomes == tuple((m.mutation_id, "killed") for m in manifest.mutations)
        and hist.exit_codes == tuple((m.mutation_id, 0, 1) for m in manifest.mutations)
    )
    assert not evidence.consume_targeted_mutation_evidence(
        root, "TASK-0014", _v2_projection(data, art.evidence_ref)
    ).passed
    with pytest.raises(ContractError):
        evidence.load_targeted_mutation_evidence(root, "TASK-0014", art.evidence_ref)
    with pytest.raises(ContractError) as w_task:
        evidence.read_historical_mutation_evidence(root, "TASK-0015", art.evidence_ref)
    assert w_task.value.code == "MUTATION_EVIDENCE_PATH_INVALID"
    other_ref = art.evidence_ref.replace(art.record_id, "MUTRUN-20000102T000000Z-" + "1" * 16)
    (root / other_ref).parent.mkdir(parents=True)
    (root / other_ref).write_bytes((root / art.evidence_ref).read_bytes())
    with pytest.raises(ContractError) as w_rec:
        evidence.read_historical_mutation_evidence(root, "TASK-0014", other_ref)
    assert w_rec.value.code == "MUTATION_EVIDENCE_PATH_INVALID"
    (root / data["results"][0]["log_ref"]).unlink()
    m2 = evidence.read_historical_mutation_evidence(root, "TASK-0014", art.evidence_ref)
    assert m2.integrity == "unknown" and m2.exit_outcomes == () and m2.exit_codes == ()


@pytest.mark.parametrize(
    "case", "consistent mixed edited missing_blob other_blob symlink_blob unborn".split()
)
def test_historical_crlf_requires_exact_regular_git_blob(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    root, manifest, art, data = _record_historical_exits(tmp_path, monkeypatch)
    ref = data["results"][0]["log_ref"]
    log = root / ref
    orig = log.read_bytes()
    run_git(root, "init", "-b", "main")
    if case == "missing_blob":
        log.unlink()
    elif case == "other_blob":
        log.write_bytes(orig.replace(b"killed", b"failed"))
    run_git(root, "add", ".")
    if case == "symlink_blob":
        run_git(
            root,
            "update-index",
            "--cacheinfo",
            "120000",
            run_git(root, "hash-object", "-w", "--", ref),
            ref,
        )
    if case != "unborn":
        run_git(
            root,
            "-c",
            "user.name=AI Flow",
            "-c",
            "user.email=aiflow@example.invalid",
            "commit",
            "-m",
            "Synthetic",
        )
    co = orig.replace(b"\n", b"\r\n")
    if case == "mixed":
        co = co.replace(b"\r\n", b"\n", 1)
    elif case == "edited":
        co = co.replace(b"killed", b"failed")
    log.write_bytes(co)
    if case == "consistent":
        f = evidence.read_historical_mutation_evidence(root, "TASK-0014", art.evidence_ref)
        assert f.integrity == "unknown" and f.exit_codes == tuple(
            (m.mutation_id, 0, 1) for m in manifest.mutations
        )
    else:
        with pytest.raises(ContractError) as caught:
            evidence.read_historical_mutation_evidence(root, "TASK-0014", art.evidence_ref)
        assert caught.value.code == "MUTATION_EVIDENCE_LOG_INVALID"


def test_materials_helpers_git_content_identity_and_outcomes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths = (
        "src/sitecustomize.py",
        "tests/conftest.py",
        ".ai/policy/r.yml",
        ".ai/schemas/s.json",
        ".ai/mutations/m.json",
        ".ai/templates/t.yaml",
        "pyproject.toml",
        "uv.lock",
        ".gitattributes",
        "pytest.ini",
        "conftest.py",
    )
    oid = "1" * 40
    tree = b"".join(f"100644 blob {oid} 2\t{n}\0".encode() for n in paths)
    objs = b"".join(f"{oid} blob 2\n".encode() + b"x\n\n" for _ in paths)
    monkeypatch.setattr(
        mutation_materials,
        "read_material_git",
        lambda _r, *a, input_bytes=None: tree if a[0] == "ls-tree" else objs,
    )
    mats = mutation_materials.subject_materials(tmp_path, "a" * 40)
    assert set(mats) == set(paths) and mats["conftest.py"] == b"x\n"
    for k in (
        "subject",
        "oversized_tree",
        "duplicate",
        "symlink",
        "path_escape",
        "negative_size",
        "missing_file",
        "header",
        "truncated",
        "trailing",
        "git_failure",
    ):
        t2, o2 = (
            b"".join(f"100644 blob {oid} 2\t{n}\0".encode() for n in paths[:9]),
            b"".join(f"{oid} blob 2\n".encode() + b"x\n\n" for _ in paths[:9]),
        )
        if k == "oversized_tree":
            t2 = b"x" * (8 * 1024 * 1024 + 1)
        elif k == "duplicate":
            t2 += f"100644 blob {oid} 2\t{paths[0]}\0".encode()
        elif k == "symlink":
            t2 = t2.replace(b"100644", b"120000", 1)
        elif k == "path_escape":
            t2 += f"100644 blob {oid} 2\tsrc/../e.py\0".encode()
        elif k == "negative_size":
            t2 = t2.replace(f"100644 blob {oid} 2".encode(), f"100644 blob {oid} -1".encode(), 1)
        elif k == "missing_file":
            t2 = t2.replace(f"100644 blob {oid} 2\tuv.lock\0".encode(), b"")
        elif k == "header":
            o2 = o2.replace(f"{oid} blob 2\n".encode(), b"invalid\n", 1)
        elif k == "truncated":
            o2 = o2[:-2]
        elif k == "trailing":
            o2 += b"extra"

        def fg(_r, *a, input_bytes=None, kind=k, tr=t2, ob=o2):
            if kind == "git_failure":
                raise ContractError("g", code="MUTATION_SUBJECT_INVALID")
            return tr if a[0] == "ls-tree" else ob

        monkeypatch.setattr(mutation_materials, "read_material_git", fg)
        with pytest.raises(ContractError) as c_m:
            mutation_materials.subject_materials(tmp_path, "bad" if k == "subject" else "a" * 40)
        assert c_m.value.code == "MUTATION_SUBJECT_INVALID"
    monkeypatch.undo()
    monkeypatch.setenv("GIT_DIR", "untrusted")
    seen_env: dict[str, str] = {}

    def fake_git(argv: object, **kw: object) -> SimpleNamespace:
        env = kw["env"]
        assert isinstance(env, dict)
        seen_env.update(env)
        return SimpleNamespace(stdout=b"clean")

    monkeypatch.setattr(mutation_materials.subprocess, "run", fake_git)
    assert mutation_materials.read_material_git(tmp_path, "status") == b"clean"
    assert "GIT_DIR" not in seen_env and seen_env["GIT_CONFIG_NOSYSTEM"] == "1"
    monkeypatch.setattr(
        mutation_materials.subprocess,
        "run",
        lambda *_a, **_kw: (_ for _ in ()).throw(OSError("no")),
    )
    with pytest.raises(ContractError):
        mutation_materials.read_material_git(tmp_path, "status")
    for orig, act, exp in (
        (b"a\nb\n", b"a\r\nb\r\n", True),
        (b"a\nb\n", b"a\r\nb\n", False),
        (b"\0\n", b"\0\r\n", False),
        (b"a\r\nb\n", b"a\r\nb\r\n", False),
        (b"\xff\n", b"\xff\r\n", False),
        (b"binary\0", b"binary\0", True),
    ):
        assert mutation_materials.content_matches(act, orig) is exp


def test_file_links_module_identity_report_storage_outcomes_and_lifecycle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    p = tmp_path / "src/aiflow/mod.py"
    p.parent.mkdir(parents=True)
    p.write_bytes(b"source\n")
    assert mutation_materials.material_file_matches(tmp_path, "src/aiflow/mod.py", b"source\n")
    assert not mutation_materials.material_file_matches(tmp_path, "../mod.py", b"source\n")
    assert not mutation_materials.material_file_matches(tmp_path, "src\\mod.py", b"source\n")
    assert not mutation_materials.material_file_matches(tmp_path, "src/missing", b"x")
    orig_link = mutation_materials.is_link_or_reparse_point
    monkeypatch.setattr(
        mutation_materials, "is_link_or_reparse_point", lambda c: c == p or orig_link(c)
    )
    assert not mutation_materials.material_file_matches(tmp_path, "src/aiflow/mod.py", b"source\n")
    pkg = tmp_path / "src/aiflow/__init__.py"
    pkg.write_bytes(b"# bound\n")
    b_mod = ModuleType("aiflow")
    b_mod.__file__ = str(pkg)
    fsys = SimpleNamespace(modules={"aiflow": b_mod})
    monkeypatch.setattr(mutation_materials, "sys", fsys)
    assert mutation_materials.loaded_engine_matches(
        tmp_path, {"src/aiflow/__init__.py": b"# bound\n"}
    )
    fsys.modules["aiflow.unbound"] = ModuleType("aiflow.unbound")
    assert not mutation_materials.loaded_engine_matches(
        tmp_path, {"src/aiflow/__init__.py": b"# bound\n"}
    )
    fsys.modules.clear()
    assert not mutation_materials.loaded_engine_matches(
        tmp_path, {"src/aiflow/__init__.py": b"# bound\n"}
    )
    monkeypatch.undo()
    for bad in ("!!!!", "YQ", "A" * 21849, 1):
        with pytest.raises(ContractError):
            evidence._decode_report(bad)
    assert (
        evidence._decode_report(None) is None
        and evidence._safe_report(b"untrusted", "MUT-V2-001", "a" * 64) is None
        and evidence._safe_report(None, "MUT-V2-001", None) is None
    )
    manifest = _cached_manifest()
    decl = manifest.mutations[0]
    monkeypatch.setattr(evidence, "mutation_bytes", lambda _i, d: d + b"synthetic mutant\n")
    for kind in (
        "baseline_setup teardown missing_report target_drift unknown_runtime survived no_source"
    ).split():
        run = _run(manifest, mutant=0 if kind == "survived" else 1)
        pr, mdict = run.probes[0], {decl.target: f"synthetic {decl.target}\n".encode()}
        if kind in {"baseline_setup", "teardown", "unknown_runtime"}:
            is_b = kind == "baseline_setup"
            rep = json.loads(pr.baseline_report if is_b else pr.mutant_report)
            if kind == "baseline_setup":
                rep["cases"][0].update(setup="failed", call="skipped")
            elif kind == "teardown":
                rep["cases"][0]["teardown"] = "failed"
            else:
                rep["imports"]["reference_ok"] = False
            raw = mutation_protocol.encode_report(rep)
            pr = replace(
                pr,
                **(
                    {
                        "baseline_report": raw,
                        "baseline_lifecycle": _lifecycle(raw, pr.baseline_exit_code),
                    }
                    if is_b
                    else {
                        "mutant_report": raw,
                        "mutant_lifecycle": _lifecycle(raw, pr.mutant_exit_code),
                    }
                ),
            )
        elif kind == "missing_report":
            pr = replace(pr, mutant_report=None)
        elif kind == "target_drift":
            pr = replace(pr, mutant_target_sha256="0" * 64)
        elif kind == "no_source":
            mdict.clear()
        assert evidence._derive_outcome(pr, run, decl, mdict) == (
            "survived" if kind == "survived" else "unverified"
        )


@pytest.mark.parametrize(
    "tamper",
    (
        "unrelated_call setup missing job_empty stderr_eof closed terminate_requested "
        "returncode report_sha256 oversized_int"
    ).split(),
)
def test_replay_rejects_bad_mutant_call_lifecycle_and_oversized_int(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tamper: str
) -> None:
    manifest = _cached_manifest()
    if tamper in {"unrelated_call", "setup"}:
        run = _run(manifest)
        pr = run.probes[0]
        rep = json.loads(pr.mutant_report or b"")
        fc = next(c for c in rep["cases"] if c["call"] == "failed")
        if tamper == "unrelated_call":
            fc["failure"]["anchor"] = "unknown"
        else:
            fc.update(setup="failed", call="skipped", failure=None)
        raw = mutation_protocol.encode_report(rep)
        run = replace(
            run,
            probes=(
                replace(pr, mutant_report=raw, mutant_lifecycle=_lifecycle(raw, 1)),
                *run.probes[1:],
            ),
        )
        root, _, _ = _prepare(tmp_path, monkeypatch, run)
        rec = evidence.record_targeted_mutation_evidence(root, "TASK-0014", "a" * 40)
        art = evidence.load_targeted_mutation_evidence(root, "TASK-0014", rec.evidence_ref)
        assert [i["outcome"] for i in art["results"]] == [
            "unverified",
            *("killed" for _ in run.probes[1:]),
        ]
        assert not evidence.consume_targeted_mutation_evidence(
            root, "TASK-0014", _v2_projection(art, rec.evidence_ref)
        ).passed
        return
    root, _, _ = _prepare(tmp_path, monkeypatch, _run(manifest))
    rec = evidence.record_targeted_mutation_evidence(root, "TASK-0014", "a" * 40)
    art = evidence.load_targeted_mutation_evidence(root, "TASK-0014", rec.evidence_ref)
    proj = _v2_projection(art, rec.evidence_ref)
    if tamper == "oversized_int":
        saved = sys.get_int_max_str_digits()
        try:
            sys.set_int_max_str_digits(4300)
            (root / rec.evidence_ref).write_bytes(b'{"count":' + b"1" * 5000 + b"}")
            assert (
                evidence.consume_targeted_mutation_evidence(root, "TASK-0014", proj).reason_code
                == "MUTATION_EVIDENCE_INVALID"
            )
        finally:
            sys.set_int_max_str_digits(saved)
        return
    lp = root / art["results"][0]["log_ref"]
    log, field = (
        json.loads(lp.read_bytes()),
        "baseline_lifecycle"
        if tamper in {"missing", "stderr_eof", "returncode"}
        else "mutant_lifecycle",
    )
    if tamper == "missing":
        del log[field]
    elif tamper == "report_sha256":
        log[field][tamper] = "0" * 64
    elif tamper == "returncode":
        log[field][tamper] = 1
    else:
        log[field][tamper] = tamper == "terminate_requested"
    lp.write_text(json.dumps(log), encoding="utf-8")
    raw_art = json.loads((root / rec.evidence_ref).read_bytes())
    raw_art["results"][0]["log_sha256"] = evidence._source_sha256(lp)
    _resign(raw_art)
    (root / rec.evidence_ref).write_text(json.dumps(raw_art), encoding="utf-8")
    with pytest.raises(ContractError):
        evidence.load_targeted_mutation_evidence(root, "TASK-0014", rec.evidence_ref)
    assert not evidence.consume_targeted_mutation_evidence(
        root, "TASK-0014", _v2_projection(raw_art, rec.evidence_ref)
    ).passed
