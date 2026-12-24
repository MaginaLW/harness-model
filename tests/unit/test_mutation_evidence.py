"""Synthetic, zero-worktree tests for Chapter 11.4 mutation evidence."""

from __future__ import annotations

import json
import os
import shutil
import sys
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import FrozenInstanceError, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from threading import Barrier
from types import ModuleType, SimpleNamespace
from typing import Any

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
_SUB, _BASE, _SPEC, _CSHA, _POL = "a" * 40, "b" * 40, "c" * 64, "d" * 64, "e" * 64
_TASK_META = {
    "task_id": "TASK-0014",
    "current_state": "IMPLEMENTING",
    "repository_id": "b85e5a53-4935-4436-bdbc-c26a241bfae8",
    "branch": "main",
    "base_commit": _BASE,
    "subject_commit": _SUB,
    "frozen_spec_sha256": _SPEC,
}


def _err(fn: Callable[[], Any], code: str) -> None:
    with pytest.raises(ContractError) as caught:
        fn()
    assert caught.value.code == code


def _raise(exc: BaseException) -> Callable[..., Any]:
    def fn(*_a: Any, **_kw: Any) -> Any:
        raise exc

    return fn


def _patch(mp: pytest.MonkeyPatch, target: Any, **attrs: Any) -> None:
    for k, v in attrs.items():
        mp.setattr(target, k, v)


def _lifecycle(report: bytes, code: int | None) -> ProcessLifecycle | None:
    if code is None:
        return None
    sha = evidence._sha256_bytes(report)
    return ProcessLifecycle(True, True, True, True, True, True, True, True, False, code, sha)


def _run(
    manifest: MutationManifest,
    *,
    reason: str | None = None,
    unchanged: bool = True,
    baseline: int = 0,
    mutant: int = 1,
    timed_out: bool = False,
    probe_reason: str | None = None,
) -> MutationRun:
    def report(mid: str, dig: str, fail: bool) -> bytes:
        ecase, exc, anc, sem = mutation_protocol.SIGNATURES[mid]
        fail_doc = {"exception": exc, "anchor": anc, "semantic": sem}
        cases = [
            {
                "case": c,
                "setup": "passed",
                "teardown": "passed",
                "call": "failed" if (fail and c == ecase) else "passed",
                "failure": fail_doc if (fail and c == ecase) else None,
            }
            for c in mutation_protocol.CASES[mid]
        ]
        doc = {
            "protocol": "1.0",
            "mutation_id": mid,
            "python": "3.11",
            "pytest": "9.1.1",
            "platform": "windows",
            "cases": cases,
            "imports": {"target_sha256": dig, "reference_ok": True},
            "complete": True,
        }
        return mutation_protocol.encode_report(doc)

    probes = []
    for item in manifest.mutations:
        orig = f"synthetic {item.target}\n".encode()
        bh = evidence._sha256_bytes(orig)
        mh = evidence._sha256_bytes(orig + b"synthetic mutant\n")
        br, mr = report(item.mutation_id, bh, False), report(item.mutation_id, mh, mutant == 1)
        probes.append(
            MutationProbe(
                item.mutation_id,
                baseline,
                mutant,
                timed_out,
                5,
                probe_reason,
                br,
                mr,
                bh,
                mh,
                _lifecycle(br, baseline),
                _lifecycle(mr, mutant),
            )
        )
    return MutationRun(manifest.manifest_id, _SUB, tuple(probes), unchanged, reason)


def _synthetic_materials(
    manifest: MutationManifest, source_root: Path = PROJECT_ROOT
) -> dict[str, bytes]:
    mods = (
        "__init__ mutation_evidence mutation_manifest mutation_materials "
        "mutation_process mutation_protocol mutation_reporter mutation_runner"
    ).split()
    fixed = (
        "src/aiflow/process_runner.py",
        ".ai/mutations/phase-02-critical-manifest.json",
        "tests/conftest.py",
        "tests/integration/test_begin_close_commands.py",
        "tests/fixtures/contracts/valid/evidence-v2.json",
        "pyproject.toml",
        "uv.lock",
    )
    paths = {
        *(f"src/aiflow/{n}.py" for n in mods),
        *fixed,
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
            assert seed_tree_sha256(_MATERIAL_SEED_ENTRY[0]) == _MATERIAL_SEED_ENTRY[1]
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
    shutil.copytree(
        _ensure_material_seed(), tmp_path, dirs_exist_ok=True, copy_function=shutil.copyfile
    )
    tdir = tmp_path / ".ai/tasks/TASK-0014"
    tdir.mkdir(parents=True, exist_ok=True)
    manifest, mats, calls = _cached_manifest(), dict(_cached_materials()), {"runner": 0}
    task, cls = dict(_TASK_META), {"classification_input_sha256": _CSHA}
    _patch(
        monkeypatch,
        evidence,
        subject_materials=lambda *_: mats,
        mutation_bytes=lambda _i, d: d + b"synthetic mutant\n",
        _validate_bindings=lambda *_: (task, cls, _POL),
        _load_manifest=lambda _: manifest,
        loaded_engine_matches=lambda *_: True,
        _preflight_targeted_mutation=lambda *_: None,
        _verify_recorded_action=lambda *_: None,
        _utc_now=lambda: datetime(2000, 1, 1, tzinfo=timezone.utc),
        _nonce_hex=lambda: "0" * 16,
        run_targeted_mutations=lambda *_a, **_kw: (calls.update(runner=calls["runner"] + 1), run)[
            1
        ],
    )
    if authorized:
        rec, act = tdir / f"action-use-{'a' * 64}.md", tdir / "action-v2-targeted-mutation-t.json"
        rec.write_text("authorized\n", encoding="utf-8")
        act.write_text("{}\n", encoding="utf-8")
        st = rec.stat()
        use = evidence.MutationActionUse(
            "a" * 64, rec, act, "DU-001", _SPEC, _POL, _BASE, _CSHA, st.st_dev, st.st_ino
        )
        _patch(
            monkeypatch,
            evidence,
            _consume_targeted_mutation_action=lambda *_a, check_inputs: (check_inputs(), use)[1],
            _revalidate_targeted_mutation_action=lambda *_a: (task, cls, _POL),
            _complete_targeted_mutation_action=lambda *_a: None,
            _issue_runner_authorization=lambda *_a, **_kw: object(),
        )
    return tmp_path, manifest, calls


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


def _stub_current_action(mp: pytest.MonkeyPatch, tdir: Path) -> None:
    res = ("1" * 64, {"expires_at": "2099-01-01T00:00:00Z"}, tdir / "action.json", "DU-001")
    mp.setattr(evidence, "_current_targeted_mutation_action", lambda *_: res)


_SAMPLE_PATHS = (
    "src/aiflow/__init__.py tests/conftest.py .ai/policy/r.yml .ai/schemas/s.json "
    ".ai/mutations/m.json .ai/templates/t.yaml pyproject.toml uv.lock .gitattributes"
).split()


def _make_action_setup(tdir: Path, tid: str, now: datetime) -> tuple[dict, ...]:
    tdir.mkdir(parents=True, exist_ok=True)
    ev_t = now.isoformat(timespec="seconds").replace("+00:00", "Z")
    exp = (now + timedelta(days=1)).isoformat(timespec="seconds").replace("+00:00", "Z")
    shared = {
        "decision_unit_id": "DU-001",
        "subject_commit": _SUB,
        "expires_at": exp,
        "single_use": True,
    }
    action = {
        **shared,
        "classification_input_sha256": _CSHA,
        "action_type": "targeted_mutation_v2",
        "target": tid,
        "parameter_summary": "fixed tests",
        "conditions": [],
    }
    afile = tdir / "action-v2-targeted-mutation-test.json"
    afile.write_text(json.dumps(action), encoding="utf-8")
    dig = evidence.canonical_action_sha256(
        evidence.validate_action_file(action, subject_commit=_SUB)
    )
    app = {
        **shared,
        "schema_version": "1.0",
        "task_id": tid,
        "approval_type": "action",
        "actor": "project-owner",
        "reason": "ok",
        "spec_sha256": _SPEC,
        "policy_sha256": _POL,
        "base_commit": _BASE,
        "approved_at": ev_t,
        "action_sha256": dig,
    }
    task = {
        "current_state": "VERIFYING",
        "frozen_spec_sha256": _SPEC,
        "base_commit": _BASE,
        "subject_commit": _SUB,
    }
    cls = {"classification_input_sha256": _CSHA, "effective_verification_level": "V2"}
    unit = {
        "decision_unit_id": "DU-001",
        "permission_requirements": ["action_approval"],
        "verification_requirements": {"targeted_mutation_required": True},
    }
    return action, app, task, cls, unit, afile, dig


def test_action_selection_and_missing_action_contracts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    r0, _, c0 = _prepare(tmp_path / "m", monkeypatch, _run(_cached_manifest()), authorized=False)
    with pytest.raises(ContractError):
        evidence.record_targeted_mutation_evidence(r0, "TASK-0014", _SUB)
    assert c0 == {"runner": 0} and not evidence._unit_supports_targeted_mutation(None)
    monkeypatch.undo()
    tid, now = "TASK-0014", datetime.now(timezone.utc)
    tdir = tmp_path / "sel/.ai/tasks" / tid
    action, app, task, cls, unit, afile, dig = _make_action_setup(tdir, tid, now)
    spec_app = {
        k: v
        for k, v in {**app, "approval_type": "spec"}.items()
        if k not in {"action_sha256", "expires_at", "single_use"}
    }
    cls_rev = {**cls, "classifications": [{"decision_unit_id": "DU-001", "route": "REVIEW"}]}
    (tdir / "action-v2-targeted-mutation-other.json").write_text(
        json.dumps({**action, "subject_commit": "0" * 40}), "utf-8"
    )
    (tdir / "action-v2-targeted-mutation-unapp.json").write_text(
        json.dumps({**action, "conditions": ["unapp"]}), "utf-8"
    )
    sel = lambda cls_arg=cls: evidence._current_targeted_mutation_action(  # noqa: E731
        tmp_path / "sel", tid, _SUB, task, cls_arg, _POL
    )
    _patch(
        monkeypatch,
        evidence,
        read_task_record_strict=lambda *_: SimpleNamespace(events=()),
        _action_approvals=lambda *_: (spec_app, app),
        collect_git_context=lambda *_: SimpleNamespace(dirty_paths=()),
        parse_decision_units=lambda *_: [unit],
        _utc_now=lambda: now,
    )
    assert sel(cls_rev)[:4:2] == (dig, afile)
    dup = tdir / "action-v2-targeted-mutation-dup.json"
    dup.write_text(json.dumps(action), "utf-8")
    _err(sel, "ACTION_APPROVAL_AMBIGUOUS")
    dup.unlink()
    _err(lambda: evidence._write_exclusive(afile, "x"), "ACTION_APPROVAL_USED")
    _err(lambda: evidence._write_exclusive(tdir / "nope/x.md", "x"), "ACTION_RECEIPT_WRITE_FAILED")
    stale_act, used_m = (
        tdir / "action-v2-targeted-mutation-stale.json",
        tdir / f"action-use-{dig}.md",
    )
    stale_act.write_text(json.dumps({**action, "classification_input_sha256": "f" * 64}), "utf-8")
    used_m.write_text("spent\n", "utf-8")
    _err(sel, "ACTION_APPROVAL_USED")
    used_m.unlink()
    afile.unlink()
    for patch_act, code in (
        ({**action, "classification_input_sha256": "f" * 64}, "ACTION_CLASSIFICATION_MISMATCH"),
        ({**action, "expires_at": "2000-01-01T00:00:00Z"}, "ACTION_APPROVAL_REQUIRED"),
    ):
        stale_act.write_text(json.dumps(patch_act), "utf-8")
        _err(sel, code)
    monkeypatch.setattr(Path, "glob", _raise(OSError("glob")))
    _err(sel, "ACTION_FILE_INVALID")
    monkeypatch.undo()
    for val in ({}, [None]):
        monkeypatch.setattr(evidence, "read_task_json", lambda *_a, v=val: v)
        _err(lambda: evidence._action_approvals(tmp_path, tid), "ACTION_APPROVAL_INVALID")
    _patch(
        monkeypatch,
        evidence,
        read_task_json=lambda *_a, **_kw: [{}],
        require_valid_contract=_raise(ContractError("i", code="CONTRACT_INVALID")),
    )
    _err(lambda: evidence._action_approvals(tmp_path, tid), "ACTION_APPROVAL_INVALID")


def test_action_consumption_history_and_revalidation_mismatches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        evidence,
        "read_task_record_strict",
        _raise(StorageError("u", code="STATE_EVENT_LOG_READ_FAILED")),
    )
    _err(lambda: evidence._used_action_digests(tmp_path, "TASK-0014"), "ACTION_APPROVAL_INVALID")
    dig = "a" * 64
    valid = {
        "approval_type": "action",
        "action_status": "consumed",
        "action_sha256": dig,
        "receipt_ref": f".ai/tasks/TASK-0014/action-use-{dig}.md",
        "receipt_device": 1,
        "receipt_inode": 2,
    }
    for patch_p, dup in (({"action_sha256": "invalid"}, False), ({}, True)):
        evs = [{"event_type": "approval_recorded", "payload": {**valid, **patch_p}}] + (
            [{"event_type": "approval_recorded", "payload": valid}] if dup else []
        )
        monkeypatch.setattr(
            evidence, "read_task_record_strict", lambda *_a, e=evs: SimpleNamespace(events=e)
        )
        _err(
            lambda: evidence._used_action_digests(tmp_path, "TASK-0014"), "ACTION_APPROVAL_INVALID"
        )
    tdir = tmp_path / "live/.ai/tasks/TASK-0014"
    _action, app, t2, c2, unit, af2, d2 = _make_action_setup(
        tdir, "TASK-0014", datetime.now(timezone.utc)
    )
    _patch(
        monkeypatch,
        evidence,
        _validate_bindings=lambda *_a: (t2, c2, _POL),
        _require_no_pending_approval=lambda *_a: None,
        collect_git_context=lambda *_: SimpleNamespace(dirty_paths=()),
        parse_decision_units=lambda *_: [unit],
        _action_approvals=lambda *_: (app,),
        read_task_record_strict=lambda *_: SimpleNamespace(events=()),
        record_task_event=_raise(AiflowError("write err")),
    )
    _err(
        lambda: evidence._consume_targeted_mutation_action(
            tmp_path / "live", "TASK-0014", _SUB, t2, c2, _POL
        ),
        "ACTION_RECEIPT_WRITE_FAILED",
    )
    rec2 = tdir / f"action-use-{d2}.md"
    st2 = rec2.stat()
    use2 = evidence.MutationActionUse(
        d2, rec2, af2, "DU-001", _SPEC, _POL, _BASE, _CSHA, st2.st_dev, st2.st_ino
    )
    rel_rec = rec2.relative_to(tmp_path / "live").as_posix()
    for idx in (0, 1, 2):
        mis: list[str | int] = [rel_rec, st2.st_dev, st2.st_ino]
        mis[idx] = "other-receipt.md" if idx == 0 else int(mis[idx]) + 1
        monkeypatch.setattr(evidence, "_used_action_digests", lambda *_a, m=tuple(mis): {d2: m})
        _err(
            lambda: evidence._revalidate_targeted_mutation_action(
                tmp_path / "live", "TASK-0014", _SUB, use2
            ),
            "ACTION_BINDING_STALE",
        )
    monkeypatch.setattr(
        evidence, "_used_action_digests", lambda *_a: {d2: (rel_rec, st2.st_dev, st2.st_ino)}
    )
    assert evidence._revalidate_targeted_mutation_action(
        tmp_path / "live", "TASK-0014", _SUB, use2
    ) == (t2, c2, _POL)
    rec2.unlink()
    _err(
        lambda: evidence._revalidate_targeted_mutation_action(
            tmp_path / "live", "TASK-0014", _SUB, use2
        ),
        "ACTION_BINDING_STALE",
    )
    _err(
        lambda: evidence._complete_targeted_mutation_action(
            use2, evidence.MutationEvidenceArtifact("r", "ref", _SUB[:1] * 64, ())
        ),
        "ACTION_RECEIPT_WRITE_FAILED",
    )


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
        lambda s: _raise(OSError("no"))() if s.name == evidence.APPROVAL_MARKER else orig_lstat(s),
    )
    _err(
        lambda: evidence._require_no_pending_approval(tmp_path, "TASK-0014"),
        "ACTION_APPROVAL_PENDING",
    )
    for os_name, mod_attrs in (
        ("posix", {"LOCK_EX": 1, "LOCK_UN": 2}),
        ("nt", {"LK_LOCK": 1, "LK_UNLCK": 2}),
    ):
        calls: list[int] = []
        mod = SimpleNamespace(
            **mod_attrs,
            flock=lambda _d, op: calls.append(op),
            locking=lambda _d, op, _ln: calls.append(op),
        )
        _patch(monkeypatch, evidence.os, name=os_name)
        monkeypatch.setattr(evidence.importlib, "import_module", lambda _n, m=mod: m)
        fd = evidence.os.open(
            tmp_path / f"lock-{os_name}", evidence.os.O_CREAT | evidence.os.O_RDWR
        )
        try:
            evidence._lock_descriptor(fd)
            evidence._unlock_descriptor(fd)
        finally:
            evidence.os.close(fd)
        assert calls == [1, 2]
    _patch(monkeypatch, evidence, resolve_task_path=lambda *_a: tmp_path / "logs")
    monkeypatch.setattr(evidence.os, "open", _raise(OSError("lock")))
    with pytest.raises(ContractError) as c_lock:
        with evidence._locked_action_consumption(tmp_path, "TASK-0014"):
            pass
    assert c_lock.value.code == "ACTION_RECEIPT_WRITE_FAILED"


def test_v2_consumer_round_trip_and_tampered_projections(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        evidence, "load_targeted_mutation_evidence", _raise(AssertionError("no loader"))
    )
    for proj, rec, exp in (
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
    ):
        f0 = evidence.consume_targeted_mutation_evidence(
            tmp_path, "TASK-0014", proj, recorded_artifact=rec
        )
        assert not f0.passed and f0.reason_code == exp
    monkeypatch.undo()
    root, _, calls = _prepare(tmp_path / "ok", monkeypatch, _run(_cached_manifest()))
    rec = evidence.record_targeted_mutation_evidence(root, "TASK-0014", _SUB)
    art = evidence.load_targeted_mutation_evidence(root, "TASK-0014", rec.evidence_ref)
    proj = _v2_projection(art, rec.evidence_ref)
    assert (
        calls == {"runner": 1}
        and evidence.consume_targeted_mutation_evidence(root, "TASK-0014", proj).passed
    )
    with pytest.raises(FrozenInstanceError):
        rec.record_id = "changed"  # type: ignore[misc]
    for tamper in ("missing", "digest", "projection", "nonobject_0"):
        sub = json.loads(json.dumps(proj))
        mut = sub["targeted_mutation"]
        if tamper == "missing":
            mut.pop("evidence_ref")
        elif tamper == "digest":
            mut["mutation_evidence_sha256"] = "0" * 64
        elif tamper == "projection":
            mut["results"] = []
        else:
            mut["results"].insert(0, None)
        assert not evidence.consume_targeted_mutation_evidence(root, "TASK-0014", sub).passed
    monkeypatch.undo()
    sroot, _, _ = _prepare(tmp_path / "srv", monkeypatch, _run(_cached_manifest(), mutant=0))
    srec = evidence.record_targeted_mutation_evidence(sroot, "TASK-0014", _SUB)
    sart = evidence.load_targeted_mutation_evidence(sroot, "TASK-0014", srec.evidence_ref)
    proj_s = _v2_projection(sart, srec.evidence_ref)
    assert (
        evidence.consume_targeted_mutation_evidence(sroot, "TASK-0014", proj_s).reason_code
        == "MUTATION_EVIDENCE_NOT_KILLED"
    )


def test_record_derives_unverified_outcomes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manifest = _cached_manifest()
    mats = {m.target: f"synthetic {m.target}\n".encode() for m in manifest.mutations}
    r1 = _run(
        manifest,
        reason="CLEANUP",
        unchanged=False,
        baseline=1,
        mutant=1,
        timed_out=True,
        probe_reason="CLEANUP",
    )
    assert evidence._derive_outcome(r1.probes[0], r1, manifest.mutations[0], mats) == "unverified"
    root, manifest, _ = _prepare(tmp_path, monkeypatch, _run(manifest, mutant=-9))
    rec = evidence.record_targeted_mutation_evidence(root, "TASK-0014", _SUB)
    art = evidence.load_targeted_mutation_evidence(root, "TASK-0014", rec.evidence_ref)
    assert [i["outcome"] for i in art["results"]] == ["unverified"] * len(manifest.mutations)


def test_loader_and_recorder_tamper_contracts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = _run(_cached_manifest())
    r_miss, _, _ = _prepare(tmp_path / "m", monkeypatch, replace(run, probes=run.probes[:-1]))
    _err(
        lambda: evidence.record_targeted_mutation_evidence(r_miss, "TASK-0014", _SUB),
        "MUTATION_EVIDENCE_INPUT_MISMATCH",
    )
    monkeypatch.undo()
    root, _, _ = _prepare(tmp_path / "t", monkeypatch, run)
    art = evidence.record_targeted_mutation_evidence(root, "TASK-0014", _SUB)
    path = root / art.evidence_ref
    orig_bytes = path.read_bytes()
    for tamper in "digest outcome result_declaration log_hash log_missing process_drift".split():
        path.write_bytes(orig_bytes)
        val, exp_code = json.loads(orig_bytes), None
        if tamper == "process_drift":
            (root / "src/aiflow/mutation_process.py").write_text("changed", encoding="utf-8")
        elif tamper == "log_missing":
            (root / val["results"][0]["log_ref"]).unlink()
        else:
            if tamper == "digest":
                val["branch"] = "other"
            else:
                if tamper == "outcome":
                    val["results"][0]["outcome"] = "survived"
                elif tamper == "result_declaration":
                    val["results"][0]["operator"] = "wrong"
                    exp_code = "CONTRACT_VALIDATION_FAILED"
                else:
                    val["results"][0]["log_sha256"] = "0" * 64
                _resign(val)
            path.write_text(json.dumps(val), encoding="utf-8")
        with pytest.raises(ContractError) as caught:
            evidence.load_targeted_mutation_evidence(root, "TASK-0014", art.evidence_ref)
        if exp_code:
            assert caught.value.code == exp_code


def test_json_publish_one_winner(tmp_path: Path) -> None:
    target = tmp_path / "evidence.json"
    ready = Barrier(2, timeout=10)

    def publish(writer: int) -> int | None:
        ready.wait()
        try:
            evidence._write_new_json(target, {"writer": writer})
        except ContractError as exc:
            assert exc.code == "MUTATION_EVIDENCE_IMMUTABLE_CONFLICT"
            return None
        return writer

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(publish, (1, 2)))
    assert results.count(None) == 1
    winner = next(i for i in results if i is not None)
    expected = json.dumps({"writer": winner}, indent=2).encode() + b"\n"
    assert target.read_bytes() == expected
    _err(lambda: evidence._write_new_json(target, {}), "MUTATION_EVIDENCE_IMMUTABLE_CONFLICT")
    assert target.read_bytes() == expected
    assert list(tmp_path.iterdir()) == [target]


def test_json_publish_windows_releases_temp_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "log.json"
    reused: list[Path] = []

    def rename(src: Path, dst: Path) -> None:
        assert not dst.exists() and src.parent == dst.parent
        assert src.read_bytes() == b'{\n  "id": 1\n}\n'
        os.rename(src, dst)
        # Another writer can claim the old name before our finally block runs.
        src.write_bytes(b"unrelated")
        reused.append(src)

    api = SimpleNamespace(name="nt", fdopen=os.fdopen, fsync=os.fsync, rename=rename)
    monkeypatch.setattr(evidence, "os", api)
    evidence._write_new_json(target, {"id": 1})
    assert json.loads(target.read_bytes()) == {"id": 1}
    assert reused[0].read_bytes() == b"unrelated"


@pytest.mark.parametrize("platform, fault", [("nt", "fsync"), ("nt", "rename"), ("posix", "link")])
def test_json_publish_failure_cleans_up(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, platform: str, fault: str
) -> None:
    target = tmp_path / "log.json"
    api = SimpleNamespace(name=platform, fdopen=os.fdopen, fsync=os.fsync)
    setattr(api, fault, _raise(PermissionError("denied")))
    monkeypatch.setattr(evidence, "os", api)
    _err(lambda: evidence._write_new_json(target, {"id": 1}), "MUTATION_EVIDENCE_WRITE_FAILED")
    _err(lambda: evidence._write_new_json(target, {"bad": {1}}), "MUTATION_EVIDENCE_WRITE_FAILED")
    assert not list(tmp_path.iterdir())


def test_collision_reserve_and_small_helpers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, _, calls = _prepare(tmp_path / "r1", monkeypatch, _run(_cached_manifest()))
    logs = root / ".ai/tasks/TASK-0014/logs"
    logs.mkdir(parents=True)
    for n in range(3):
        (logs / f"MUTRUN-20000101T000000Z-{n:016x}").mkdir()
    vals = iter(f"{n:016x}" for n in range(3))
    with monkeypatch.context() as mp:
        mp.setattr(evidence, "_nonce_hex", lambda: next(vals))
        with pytest.raises(ContractError):
            evidence.record_targeted_mutation_evidence(root, "TASK-0014", _SUB)
    assert calls == {"runner": 0}
    orig_is_sym = Path.is_symlink
    _err(lambda: evidence._relative_path("../escape", root=root), "MUTATION_EVIDENCE_PATH_INVALID")
    monkeypatch.setattr(Path, "is_symlink", lambda p: p.name == "logs" or orig_is_sym(p))
    _err(
        lambda: evidence._relative_path(".ai/tasks/TASK-0014/logs/x", root=root),
        "MUTATION_EVIDENCE_PATH_ESCAPE",
    )
    monkeypatch.setattr(Path, "is_symlink", orig_is_sym)
    tgt, arr = root / "record.json", tmp_path / "array.json"
    evidence._write_new_json(tgt, {"version": 1})
    arr.write_text("[]", encoding="utf-8")
    with monkeypatch.context() as mp:
        mp.setattr(evidence, "_nonce_hex", lambda: "f" * 16)
        mp.setattr(evidence, "require_valid_contract", _raise(KeyError("x")))
        _err(
            lambda: evidence.record_targeted_mutation_evidence(root, "TASK-0014", _SUB),
            "MUTATION_EVIDENCE_SEMANTICS_INVALID",
        )
    monkeypatch.undo()
    assert (
        evidence._utc_now().tzinfo is timezone.utc
        and len(evidence._nonce_hex()) == 16
        and not evidence._record_time_matches("bad", "2000-01-01T00:00:00Z")
    )
    none_run: Any = None
    for fn, suffix in (
        (lambda: evidence._write_new_json(tgt, {"version": 2}), "IMMUTABLE_CONFLICT"),
        (lambda: evidence._read_json(arr), "LOG_INVALID"),
        (lambda: evidence._source_sha256(tmp_path / "m"), "INPUT_MISMATCH"),
        (lambda: evidence._write_new_json(tmp_path / "i.json", {"i": {1, 2}}), "WRITE_FAILED"),
        (lambda: evidence._validate_run(_cached_manifest(), none_run, _SUB), "INPUT_MISMATCH"),
        (lambda: evidence.load_targeted_mutation_evidence(tmp_path, "T", ""), "PATH_INVALID"),
    ):
        _err(fn, "MUTATION_EVIDENCE_" + suffix)
    monkeypatch.setattr(evidence, "task_root", _raise(AiflowError("task root")))
    _err(
        lambda: evidence._reserve_record_root(
            tmp_path / "res", "TASK-0014", datetime(2000, 1, 1, tzinfo=timezone.utc)
        ),
        "MUTATION_EVIDENCE_PATH_ESCAPE",
    )


def test_bindings_validation_and_git_assessment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    task = {k: _TASK_META[k] for k in ("repository_id", "branch", "base_commit", "subject_commit")}
    task.update(frozen_spec_sha256=_SPEC, allowed_scope=["src/**"], decision_units=[])
    cls = {
        "base_commit": _BASE,
        "subject_commit": _SUB,
        "policy_sha256": _CSHA,
        "classification_input_sha256": _POL,
    }
    spec = tmp_path / "spec.md"
    spec.write_text("# current spec\n", encoding="utf-8")
    for failure in (None, "gate", "committed", "ancestry"):
        assess = SimpleNamespace(
            gate_eligible=failure != "gate",
            subject_commit=_SUB,
            attestation_head="f" * 40,
            committed_scope=SimpleNamespace(passed=failure != "committed"),
            attestation_scope=SimpleNamespace(passed=True),
            worktree_scope=SimpleNamespace(passed=True),
        )
        _patch(
            monkeypatch,
            evidence,
            read_task_record_strict=lambda *_: SimpleNamespace(task=task, events=()),
            resolve_task_path=lambda *_: spec,
            read_task_json=lambda *_a, **_kw: cls,
            load_policy_bundle=lambda *_: SimpleNamespace(sha256=_CSHA),
            specification_digest=lambda *_: _SPEC,
            current_classification_input_digest=lambda *_: (_POL, False),
            evaluate_verification_git_context=lambda *a, **kw: assess,
            commits_are_ancestral=lambda *a, **kw: failure != "ancestry",
        )
        if failure is None:
            assert evidence._validate_bindings(tmp_path, "TASK-0015", _SUB) == (task, cls, _CSHA)
        else:
            _err(
                lambda: evidence._validate_bindings(tmp_path, "TASK-0015", _SUB),
                "MUTATION_EVIDENCE_BINDING_STALE",
            )
    monkeypatch.setattr(
        evidence,
        "read_task_record_strict",
        lambda *_: SimpleNamespace(task={"subject_commit": "bad"}, events=()),
    )
    _err(
        lambda: evidence._validate_bindings(tmp_path, "TASK-0014", "bad"),
        "MUTATION_EVIDENCE_SUBJECT_INVALID",
    )


def test_material_closure_and_helpers(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    mats = {n: b"sample\n" for n in _SAMPLE_PATHS}
    for n, d in mats.items():
        (tmp_path / n).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / n).write_bytes(d)
    assert mutation_materials.checkout_matches_materials(tmp_path, mats)
    (tmp_path / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    assert not mutation_materials.checkout_matches_materials(tmp_path, mats)
    mp = tmp_path / "modtest/src/aiflow/example.py"
    mp.parent.mkdir(parents=True)
    src = b"def example():\n    return 1\n"
    mp.write_bytes(src)
    mod, one_mat = ModuleType("aiflow.example"), {"src/aiflow/example.py": src}
    mod.__file__ = str(mp)
    exec(compile(src, str(mp), "exec", dont_inherit=True), mod.__dict__)
    assert mutation_materials._module_identity_matches(
        tmp_path / "modtest", one_mat, mod.__name__, mod
    )
    mod.example = lambda: None
    mod.example.__module__ = "aiflow.example"
    assert not mutation_materials._module_identity_matches(
        tmp_path / "modtest", one_mat, mod.__name__, mod
    )
    lp, huge = tmp_path / "log.json", tmp_path / "huge.json"
    lp.write_bytes(b'{"value":1}')
    huge.write_bytes(b"x" * (evidence._MAX_ARTIFACT_BYTES + 1))
    assert evidence._read_hashed_log(lp, evidence._sha256_bytes(b'{"value":1}')) == {"value": 1}
    with pytest.raises(ContractError):
        evidence._read_json(huge)
    oid = "e69de29bb2d1d6434b8b29ae775ad8c2e48c5391"
    tree = "".join(f"100644 blob {oid} 2\t{n}\0" for n in _SAMPLE_PATHS).encode()
    objs = b"".join(f"{oid} blob 2\n".encode() + b"x\n\n" for _ in _SAMPLE_PATHS)
    for k in "ok subject duplicate symlink path_escape truncated git_failure".split():
        t2 = tree + (
            f"100644 blob {oid} 2\t{_SAMPLE_PATHS[0]}\0".encode()
            if k == "duplicate"
            else (f"100644 blob {oid} 2\tsrc/../e.py\0".encode() if k == "path_escape" else b"")
        )
        if k == "symlink":
            t2 = t2.replace(b"100644", b"120000", 1)
        o2 = objs[:-2] if k == "truncated" else objs
        fn = (
            _raise(ContractError("g", code="MUTATION_SUBJECT_INVALID"))
            if k == "git_failure"
            else (lambda _r, *a, input_bytes=None, tr=t2, ob=o2: tr if a[0] == "ls-tree" else ob)
        )
        monkeypatch.setattr(mutation_materials, "read_material_git", fn)
        if k == "ok":
            assert set(mutation_materials.subject_materials(tmp_path, _SUB)) == set(_SAMPLE_PATHS)
        else:
            _err(
                lambda s="bad" if k == "subject" else _SUB: mutation_materials.subject_materials(
                    tmp_path, s
                ),
                "MUTATION_SUBJECT_INVALID",
            )
    monkeypatch.undo()
    monkeypatch.setattr(
        mutation_materials.subprocess, "run", lambda _a, **kw: SimpleNamespace(stdout=b"clean")
    )
    assert (
        mutation_materials.read_material_git(tmp_path, "status") == b"clean"
        and mutation_materials.content_matches(b"a\r\nb\r\n", b"a\nb\n")
        and not mutation_materials.content_matches(b"a\r\nb\n", b"a\nb\n")
    )


def _record_synthetic_launch(
    root: Path,
    task_id: str,
    artifact: evidence.MutationEvidenceArtifact,
    now: datetime,
    monkeypatch: pytest.MonkeyPatch,
):
    tdir, ev_t = (
        root / ".ai/tasks" / task_id,
        now.isoformat(timespec="seconds").replace("+00:00", "Z"),
    )
    action, app, task, _cls, unit, afile, dig = _make_action_setup(tdir, task_id, now)
    cls_d = {"classification_input_sha256": _CSHA}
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
    _patch(
        monkeypatch,
        evidence,
        read_task_record_strict=lambda *_: SimpleNamespace(events=events),
        _action_approvals=lambda *_: tuple(approvals),
        parse_decision_units=lambda *_: [unit],
    )
    _authorize = evidence._authorize_targeted_mutation_runner_launch
    with monkeypatch.context() as w:
        _patch(
            w,
            evidence,
            record_task_event=lambda _r, _t, *, event_type, actor, payload: events.append(
                {"event_type": event_type, "occurred_at": ev_t, "payload": payload}
            ),
            _utc_text=lambda: ev_t,
            _current_targeted_mutation_action=lambda *_: (dig, action, afile, "DU-001"),
            _revalidate_targeted_mutation_action=lambda *_: (task, cls_d, _POL),
        )
        use = evidence._consume_targeted_mutation_action(
            root, task_id, _SUB, task, cls_d, _POL, check_inputs=lambda: None
        )
        _authorize(
            root,
            task_id,
            _SUB,
            receipt_device=use.receipt_device,
            receipt_inode=use.receipt_inode,
            **{f: getattr(use, f) for f in evidence._ISSUE_FIELDS},
        )
        evidence._complete_targeted_mutation_action(use, artifact)
    return use, events, approvals


def test_current_action_receipt_is_replayed_at_consumption_time(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tid = "TASK-0014"
    orig_fns = (
        evidence._consume_targeted_mutation_action,
        evidence._complete_targeted_mutation_action,
        evidence._verify_recorded_action,
    )
    root, _, _ = _prepare(tmp_path, monkeypatch, _run(_cached_manifest()))
    rec = evidence.record_targeted_mutation_evidence(root, tid, _SUB)
    art = json.loads((root / rec.evidence_ref).read_bytes())
    for fn in orig_fns:
        monkeypatch.setattr(evidence, fn.__name__, fn)
    use, events, approvals = _record_synthetic_launch(
        root, tid, rec, datetime(2000, 1, 1, tzinfo=timezone.utc), monkeypatch
    )
    claim = use.receipt_path.parent / "logs" / f"action-launch-{use.action_sha256}.json"
    claim_orig, ev_orig, app_orig = claim.read_bytes(), events[-1]["occurred_at"], list(approvals)
    proj = _v2_projection(art, rec.evidence_ref)
    assert evidence.consume_targeted_mutation_evidence(root, tid, proj).passed
    for tamper in (
        "expiry missing_approval late_approval wrong_subject missing_launch amended_receipt".split()
    ):
        events[-1]["occurred_at"], approvals[:] = ev_orig, app_orig
        claim.write_bytes(claim_orig)
        if tamper == "expiry":
            events[-1]["occurred_at"] = "2002-01-01T00:00:00Z"
        elif tamper == "missing_approval":
            approvals.clear()
        elif tamper == "late_approval":
            events.reverse()
        elif tamper == "wrong_subject":
            claim.write_text(
                json.dumps({**json.loads(claim_orig), "subject_commit": "0" * 40}), "utf-8"
            )
        elif tamper == "missing_launch":
            claim.unlink()
        else:
            with use.receipt_path.open("a", encoding="utf-8") as s:
                s.write("- Approval consumed: `false`\n")
        facts = evidence.consume_targeted_mutation_evidence(root, tid, proj)
        if tamper == "late_approval":
            events.reverse()
        assert not facts.passed and facts.reason_code == "MUTATION_EVIDENCE_INVALID"


def test_preflight_and_reservation_drift_reject_before_consuming_action(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for failure in "runtime identity lock_drift filter_locked".split():
        with monkeypatch.context() as mp:
            root, _, calls = _prepare(
                tmp_path / failure, mp, _run(_cached_manifest()), authorized=False
            )
            tdir, sub = root / ".ai/tasks/TASK-0014", _SUB
            _stub_current_action(mp, tdir)
            if failure == "lock_drift":
                mats = dict(evidence.subject_materials(root, _SUB))
                real_lock = evidence._locked_action_consumption
                mp.setattr(evidence, "subject_materials", lambda *_a, m=mats: dict(m))

                @contextmanager
                def drift(*a):
                    with real_lock(*a):
                        mats["tests/conftest.py"] = b"# changed\n"
                        yield

                mp.setattr(evidence, "_locked_action_consumption", drift)
            else:
                _patch(
                    mp,
                    evidence,
                    _preflight_targeted_mutation=_PRODUCTION_PREFLIGHT,
                    sys=SimpleNamespace(platform="win32", version_info=(3, 11)),
                    preflight_mutation_runtime=lambda *_: None,
                )
                ver = "0.0" if failure == "runtime" else "9.1.1"
                mp.setattr(evidence.metadata, "version", lambda _n, v=ver: v)
                if failure == "filter_locked":
                    doc = root / "docs/fixture.txt"
                    doc.parent.mkdir()
                    doc.write_bytes(b"outside\n")
                    run_git(root, "init", "-b", "main")
                    commit_all(root, "Synthetic checkout")
                    sub = run_git(root, "rev-parse", "HEAD")
                    real_lock, entered = evidence._locked_action_consumption, []

                    @contextmanager
                    def reserve(*a):
                        with real_lock(*a):
                            entered.append(True)
                            (root / ".git/info/attributes").write_bytes(
                                b"docs/fixture.txt filter=unconfigured-fixture\n"
                            )
                            yield

                    mp.setattr(evidence, "_locked_action_consumption", reserve)
                    _err(
                        lambda r=root, s=sub: evidence.record_targeted_mutation_evidence(
                            r, "TASK-0014", s
                        ),
                        "MUTATION_WORKSPACE_INVALID",
                    )
                    assert entered == [True] and not list(tdir.glob("action-use-*.md"))
                    assert calls["runner"] == 0
                    continue
                mp.setattr(evidence, "assert_no_checkout_filters", lambda *_: None)
                if failure == "identity":
                    mp.setattr(evidence, "loaded_engine_matches", lambda *_: False)
            _err(
                lambda r=root: evidence.record_targeted_mutation_evidence(r, "TASK-0014", _SUB),
                "MUTATION_EVIDENCE_INPUT_MISMATCH",
            )
            assert not list(tdir.glob("action-use-*.md")) and calls["runner"] == 0


def _record_historical_exits(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    manifest = _cached_manifest()
    root, _, _ = _prepare(tmp_path, monkeypatch, _run(manifest))
    art = evidence.record_targeted_mutation_evidence(root, "TASK-0014", _SUB)
    ap = root / art.evidence_ref
    data = json.loads(ap.read_text(encoding="utf-8"))
    data["schema_version"] = "1.0"
    data.pop("subject_materials_sha256")
    drop = {
        *"baseline_report mutant_report baseline_target_sha256 mutant_target_sha256".split(),
        *"baseline_lifecycle mutant_lifecycle".split(),
    }
    for r in data["results"]:
        lp = root / r["log_ref"]
        log = {k: v for k, v in json.loads(lp.read_text(encoding="utf-8")).items() if k not in drop}
        lp.write_bytes((json.dumps(log, indent=2) + "\n").encode("utf-8"))
        r["log_sha256"] = evidence._source_sha256(lp)
    _resign(data)
    ap.write_bytes((json.dumps(data, indent=2) + "\n").encode("utf-8"))
    return root, manifest, art, data


@pytest.mark.parametrize("case", "consistent mixed edited symlink_blob".split())
def test_historical_crlf_requires_exact_regular_git_blob(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    if case == "consistent":
        mref = (
            ".ai/tasks/TASK-0014/logs/MUTRUN-20000101T000000Z-0000000000000000/"
            "targeted-mutation/evidence.json"
        )
        missing = evidence.read_historical_mutation_evidence(tmp_path, "TASK-0014", mref)
        assert missing.integrity == "unknown" and missing.exit_outcomes == ()
    root, manifest, art, data = _record_historical_exits(tmp_path, monkeypatch)
    if case == "consistent":
        hist = evidence.read_historical_mutation_evidence(root, "TASK-0014", art.evidence_ref)
        assert (
            hist.integrity == "unknown"
            and hist.exit_outcomes == tuple((m.mutation_id, "killed") for m in manifest.mutations)
            and not evidence.consume_targeted_mutation_evidence(
                root, "TASK-0014", _v2_projection(data, art.evidence_ref)
            ).passed
        )
        _err(
            lambda: evidence.read_historical_mutation_evidence(root, "TASK-0015", art.evidence_ref),
            "MUTATION_EVIDENCE_PATH_INVALID",
        )
    ref = data["results"][0]["log_ref"]
    log = root / ref
    orig = log.read_bytes()
    run_git(root, "init", "-b", "main")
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
    run_git(
        root,
        "-c",
        "user.name=AI Flow",
        "-c",
        "user.email=aiflow@example.invalid",
        "commit",
        "-m",
        "S",
    )
    co = orig.replace(b"\n", b"\r\n")
    if case == "mixed":
        co = co.replace(b"\r\n", b"\n", 1)
    elif case == "edited":
        co = co.replace(b"killed", b"failed")
    log.write_bytes(co)
    if case == "consistent":
        f = evidence.read_historical_mutation_evidence(root, "TASK-0014", art.evidence_ref)
        assert f.exit_codes == tuple((m.mutation_id, 0, 1) for m in manifest.mutations)
    else:
        _err(
            lambda: evidence.read_historical_mutation_evidence(root, "TASK-0014", art.evidence_ref),
            "MUTATION_EVIDENCE_LOG_INVALID",
        )


def test_file_links_module_identity_report_storage_outcomes_and_lifecycle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    p, pkg = tmp_path / "src/aiflow/mod.py", tmp_path / "src/aiflow/__init__.py"
    p.parent.mkdir(parents=True)
    p.write_bytes(b"source\n")
    pkg.write_bytes(b"# bound\n")
    assert mutation_materials.material_file_matches(
        tmp_path, "src/aiflow/mod.py", b"source\n"
    ) and not mutation_materials.material_file_matches(tmp_path, "../mod.py", b"source\n")
    b_mod = ModuleType("aiflow")
    b_mod.__file__ = str(pkg)
    fsys = SimpleNamespace(modules={"aiflow": b_mod})
    monkeypatch.setattr(mutation_materials, "sys", fsys)
    bound = {"src/aiflow/__init__.py": b"# bound\n"}
    assert mutation_materials.loaded_engine_matches(tmp_path, bound)
    fsys.modules["aiflow.unbound"] = ModuleType("aiflow.unbound")
    assert not mutation_materials.loaded_engine_matches(tmp_path, bound)
    monkeypatch.undo()
    with pytest.raises(ContractError):
        evidence._decode_report("!!!!")
    assert (
        evidence._decode_report(None) is None
        and evidence._safe_report(b"untrusted", "MUT-V2-001", _SUB[:1] * 64) is None
    )
    manifest = _cached_manifest()
    decl = manifest.mutations[0]
    monkeypatch.setattr(evidence, "mutation_bytes", lambda _i, d: d + b"synthetic mutant\n")
    for kind in "baseline_setup missing_report target_drift no_source".split():
        run = _run(manifest)
        pr, mdict = run.probes[0], {decl.target: f"synthetic {decl.target}\n".encode()}
        if kind == "baseline_setup":
            rep = json.loads(pr.baseline_report or b"")
            rep["cases"][0].update(setup="failed", call="skipped")
            raw = mutation_protocol.encode_report(rep)
            pr = replace(pr, baseline_report=raw, baseline_lifecycle=_lifecycle(raw, 0))
        elif kind == "missing_report":
            pr = replace(pr, mutant_report=None)
        elif kind == "target_drift":
            pr = replace(pr, mutant_target_sha256="0" * 64)
        else:
            mdict.clear()
        assert evidence._derive_outcome(pr, run, decl, mdict) == "unverified"


def test_replay_rejects_bad_mutant_call_lifecycle_and_oversized_int(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manifest = _cached_manifest()
    run = _run(manifest)
    pr = run.probes[0]
    rep = json.loads(pr.mutant_report or b"")
    next(c for c in rep["cases"] if c["call"] == "failed")["failure"]["anchor"] = "unknown"
    raw = mutation_protocol.encode_report(rep)
    bad_run = replace(
        run,
        probes=(
            replace(pr, mutant_report=raw, mutant_lifecycle=_lifecycle(raw, 1)),
            *run.probes[1:],
        ),
    )
    r_bad, _, _ = _prepare(tmp_path / "u", monkeypatch, bad_run)
    u_rec = evidence.record_targeted_mutation_evidence(r_bad, "TASK-0014", _SUB)
    u_art = evidence.load_targeted_mutation_evidence(r_bad, "TASK-0014", u_rec.evidence_ref)
    assert not evidence.consume_targeted_mutation_evidence(
        r_bad, "TASK-0014", _v2_projection(u_art, u_rec.evidence_ref)
    ).passed
    monkeypatch.undo()
    root, _, _ = _prepare(tmp_path / "l", monkeypatch, _run(manifest))
    rec = evidence.record_targeted_mutation_evidence(root, "TASK-0014", _SUB)
    art = evidence.load_targeted_mutation_evidence(root, "TASK-0014", rec.evidence_ref)
    lp = root / art["results"][0]["log_ref"]
    for tamper in ("returncode", "missing"):
        log = json.loads(lp.read_bytes())
        if tamper == "missing":
            del log["baseline_lifecycle"]
        else:
            log["baseline_lifecycle"]["returncode"] = 1
        lp.write_text(json.dumps(log), encoding="utf-8")
        raw_art = json.loads((root / rec.evidence_ref).read_bytes())
        raw_art["results"][0]["log_sha256"] = evidence._source_sha256(lp)
        _resign(raw_art)
        (root / rec.evidence_ref).write_text(json.dumps(raw_art), encoding="utf-8")
        with pytest.raises(ContractError):
            evidence.load_targeted_mutation_evidence(root, "TASK-0014", rec.evidence_ref)
    saved = sys.get_int_max_str_digits()
    try:
        sys.set_int_max_str_digits(4300)
        (root / rec.evidence_ref).write_bytes(b'{"count":' + b"1" * 5000 + b"}")
        assert (
            evidence.consume_targeted_mutation_evidence(
                root, "TASK-0014", _v2_projection(art, rec.evidence_ref)
            ).reason_code
            == "MUTATION_EVIDENCE_INVALID"
        )
    finally:
        sys.set_int_max_str_digits(saved)
