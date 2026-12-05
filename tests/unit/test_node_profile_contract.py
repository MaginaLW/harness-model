"""Synthetic public contracts for the closed Node 3.1/3.2 profiles."""

from __future__ import annotations

import atexit
import base64
import hashlib
import json
import shutil
import subprocess
import sys
import tempfile
from contextlib import contextmanager
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import yaml
from _support import run_git
from node_helpers import (
    LOW_RISK,
    PRODUCT_CASES,
    ROOT,
    apply_ops,
    assert_checkout_module,
    build_public_node_evidence,
    cov_report,
    expect_error,
    forbid_calls,
    init_git_repo,
    make_process_receipt,
    node_policy_documents,
    observe_errors,
    patch_attrs,
    rebind_evidence,
    ts_source,
    write_tree,
)
from node_helpers import canonical_sha256 as _evidence_hash
from node_helpers import set_nested as _replace_evidence_value_base

import aiflow
import aiflow.node_verification as node
import aiflow.verification_service as verification_service
from aiflow.errors import AiflowError
from aiflow.evidence import validate_node_evidence
from aiflow.node_execution import _source as _transaction_source
from aiflow.policy import POLICY_FILES, load_policy_bundle
from aiflow.verification import (
    VerificationContext,
    parse_verification_plan,
)
from aiflow.verification_level import determine_verification_level

assert_checkout_module(node, "src/aiflow/node_verification.py")

SOURCE = "src/local/example.ts"
_NATIVE_OWNERSHIP_UNIT_BYTES = {
    "scripts/windows-owned-launcher.cs": b"// public synthetic CS role, never compiled\n",
    "src/local/ownership/windows-native.ts": b"export const syntheticProducer = true;\n",
}


def _init_git(root: Path) -> None:
    init_git_repo(root)


@contextmanager
def _baseline_root_and_checkout_guard(runtime, monkeypatch):
    """Hold real baseline root/checkout invariants constant across synthetic process loops."""
    check_root, checkout_files = runtime._check_root, runtime._checkout_files
    captured: list[tuple[tuple[Any, ...], dict[str, Any]]] = []
    checkout_captured: list[tuple[tuple[Any, ...], dict[str, Any]]] = []
    checkout_baseline: list[dict[str, object]] = []

    def _guard(bucket, baseline, fn, *args, **kwargs):
        arguments = deepcopy((args, kwargs))
        if not bucket:
            val = fn(*args, **kwargs)
            if baseline is not None:
                baseline.append(deepcopy(val))
        else:
            assert arguments == bucket[0], "Baseline guard inputs changed"
        bucket.append(arguments)
        return deepcopy(baseline[0]) if baseline is not None else None

    with monkeypatch.context() as mp:
        mp.setattr(
            runtime, "_check_root", lambda *a, **kw: _guard(captured, None, check_root, *a, **kw)
        )
        mp.setattr(
            runtime,
            "_checkout_files",
            lambda *a, **kw: _guard(checkout_captured, checkout_baseline, checkout_files, *a, **kw),
        )
        yield captured, checkout_captured, checkout_baseline
        assert captured and checkout_captured
        check_root(*captured[0][0], **captured[0][1])
        assert (
            checkout_files(*checkout_captured[0][0], **checkout_captured[0][1])
            == checkout_baseline[0]
        )


@pytest.fixture
def tmp_path(tmp_path_factory: pytest.TempPathFactory, request) -> Path:
    prefix = (
        "n-" + request.param + "-" if getattr(request, "param", None) == "native-owned" else "n"
    )
    return tmp_path_factory.mktemp(prefix)


def _build_node_policy_seed_bytes() -> tuple[tuple[str, bytes], ...]:
    documents = node_policy_documents(1)
    return tuple(
        (name, yaml.safe_dump(documents[name], sort_keys=False).encode("utf-8"))
        for name in POLICY_FILES
    )


@pytest.fixture(scope="module")
def node_policy_seed_bytes() -> tuple[tuple[str, bytes], ...]:
    return _build_node_policy_seed_bytes()


@pytest.fixture
def node_policy_directory(
    tmp_path: Path, node_policy_seed_bytes: tuple[tuple[str, bytes], ...]
) -> Path:
    directory = tmp_path / "node-policy"
    directory.mkdir(parents=True, exist_ok=True)
    for name, data in node_policy_seed_bytes:
        (directory / name).write_bytes(data)
    return directory


def test_closed_profile_and_ci_contracts(tmp_path: Path, node_policy_directory: Path) -> None:
    policy = load_policy_bundle(tmp_path, policy_directory=node_policy_directory)
    for level in ("V0", "V1", "V2"):
        unit = {"decision_unit_id": "DU-001", "change_characteristics": deepcopy(LOW_RISK)}
        if level == "V1":
            unit["change_characteristics"].update(code_modified=True, mechanical=False)
        elif level == "V2":
            unit["verification_requirements"] = {"targeted_mutation_required": True}
        decision = determine_verification_level(unit, policy)
        assert decision.level == level and bool(decision.blocking_reasons) is (level == "V2")

    orig = (node_policy_directory / "verification-levels.yaml").read_bytes()
    for mut in (
        lambda d: d["levels"][1]["checks"][-2].__setitem__("threshold", 84),
        lambda d: d["profile"].__setitem__("revision", 2),
        lambda d: d["levels"][1]["checks"].pop(),
        lambda d: d["levels"][1]["checks"][3].__setitem__(
            "environment", {"NODE_OPTIONS": "--import=unreviewed"}
        ),
    ):
        doc = yaml.safe_load(orig)
        mut(doc)
        (node_policy_directory / "verification-levels.yaml").write_text(
            yaml.safe_dump(doc, sort_keys=False), encoding="utf-8"
        )
        expect_error(load_policy_bundle, tmp_path, policy_directory=node_policy_directory)
    (node_policy_directory / "verification-levels.yaml").write_bytes(orig)

    py_policy = load_policy_bundle(ROOT)
    assert load_policy_bundle(ROOT).sha256 == py_policy.sha256


source = ts_source
report = cov_report


def _cov(
    reports: dict,
    *,
    sources: dict | None = None,
    expected: dict | None = None,
    changed: dict | None = None,
    deleted: tuple[str, ...] = (),
) -> dict[str, object]:
    return node.validate_node_line_coverage(
        reports,
        tracked_sources={SOURCE: source(1)} if sources is None else sources,
        expected_executable_lines={SOURCE: [1]} if expected is None else expected,
        changed_lines={} if changed is None else changed,
        deleted_sources=deleted,
    )


def _coverage_with_auxiliary_range(role: str) -> tuple[dict, dict]:
    data = report(SOURCE, [1])
    loc = {"start": {"line": 1, "column": 0}, "end": {"line": 1, "column": None}}
    if role == "statement":
        data["statementMap"]["0"] = loc
    else:
        data["branchMap"] = {"0": {"locations": [loc]}}
    return data, loc


def test_coverage_boundaries_utf16_auxiliary_and_mapping_contracts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def validate(hits: list[int], changed: list[int]) -> None:
        _cov(
            {SOURCE: report(SOURCE, hits)},
            sources={SOURCE: source(len(hits))},
            expected={SOURCE: list(range(1, len(hits) + 1))},
            changed={SOURCE: changed},
        )

    validate([1] * 85 + [0] * 15, [1, 2, 3, 4, 5, 6, 7, 8, 9, 86])
    expect_error(validate, [1] * 8 + [0], list(range(1, 10)))

    u16 = report(SOURCE, [0, 1])
    u16["statementMap"] = {
        "0": {"start": {"line": 1, "column": 0}, "end": {"line": 1, "column": 25}},
        "1": {"start": {"line": 1, "column": 26}, "end": {"line": 1, "column": 49}},
    }
    contents = 'export const face = "😀"; export const value = 1;\r\n'.encode()
    _cov({SOURCE: u16}, sources={SOURCE: contents}, changed={SOURCE: [1]})
    bad = report(SOURCE, [1])
    bad["statementMap"]["0"]["end"]["column"] = 50
    expect_error(_cov, {SOURCE: bad}, sources={SOURCE: contents}, changed={SOURCE: [1]})
    expect_error(
        _cov, {SOURCE: report(SOURCE, [1])}, sources={SOURCE: b'export const v = "\xff";\r\n'}
    )

    for role in ("statement", "branch_locations"):
        contents = 'export const face = "😀";\r\n'.encode()
        data, loc = _coverage_with_auxiliary_range(role)
        data["statementMap"]["0"]["end"]["column"] = 25
        loc["end"]["column"], loc["start"]["column"] = None, 25
        assert _cov({SOURCE: data}, sources={SOURCE: contents}, changed={SOURCE: [1]})["total"] == {
            "covered": 1,
            "executable": 1,
            "threshold": 85,
        }
        data, loc = _coverage_with_auxiliary_range(role)
        loc["start"]["line"] = 2
        expect_error(_cov, {SOURCE: data}, sources={SOURCE: source(2)})

    for field, val in (("start_column", None), ("end_line", 999), ("end_column", -1)):
        data, loc = _coverage_with_auxiliary_range("statement")
        pos, coord = field.split("_")
        loc[pos][coord] = val
        expect_error(_cov, {SOURCE: data}, code="NODE_COVERAGE_INVALID")

    for mut in (
        lambda d: d.__setitem__("statementMap", {}),
        lambda d: d["s"].__setitem__("0", True),
        lambda d: d.__setitem__("path", "../outside.ts"),
    ):
        data = report(SOURCE, [1])
        mut(data)
        expect_error(_cov, {SOURCE: data})

    expect_error(_cov, {SOURCE: report(SOURCE, [1])}, changed={"scripts/build.mjs": [1]})
    _cov({SOURCE: report(SOURCE, [1])}, deleted=("src/local/deleted.ts",))
    with monkeypatch.context() as mp:
        mp.setattr(node, "monotonic", lambda: 2.0)
        expect_error(
            lambda: node._position(
                {"line": 1, "column": None}, ["x"], {1: {0, 1}}, 1.0, allow_line_end=True
            ),
            code="NODE_COVERAGE_TIMEOUT",
        )


@pytest.fixture
def node_public_evidence(tmp_path: Path, node_policy_directory: Path):
    return lambda level="V1": build_public_node_evidence(
        tmp_path, level=level, revision=1, policy_directory=node_policy_directory
    )


def _replace_evidence_value(evidence, path, value):
    _replace_evidence_value_base(evidence, path, value)
    if path[0] == "node_binding":
        evidence["node_binding_sha256"] = _evidence_hash(evidence["node_binding"])


def test_public_evidence_contracts_mutations_prefixes_and_schemas(
    node_public_evidence, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import aiflow.evidence as module
    from aiflow.contracts import require_valid_contract

    for level in ("V0", "V1"):
        ev = node_public_evidence(level)
        before = deepcopy(ev)
        validate_node_evidence(ev, require_passed=True)
        require_valid_contract("evidence", ev)
        assert ev == before and sum(len(r["executions"]) for r in ev["checks"]) == (
            8 if level == "V0" else 10
        )

    base_v1 = node_public_evidence("V1")
    for path, val in (
        (("schema_version",), "3.0"),
        (("checks", 0, "executions", 0, "execution_id"), "EXEC-002"),
        (("node_binding", "coverage"), None),
    ):
        ev = deepcopy(base_v1)
        _replace_evidence_value(ev, path, val)
        expect_error(validate_node_evidence, ev)

    ev = deepcopy(base_v1)
    for chk in ev["checks"]:
        chk.update(executions=[], status="unverified")
    ev.update(conclusion="failed", unverified_scenarios=[r["check_id"] for r in ev["checks"]])
    ev["node_binding"]["coverage"] = None
    rebind_evidence(ev)
    validate_node_evidence(ev)
    expect_error(validate_node_evidence, ev, require_passed=True, match="not passed")

    with monkeypatch.context() as mp:
        forbid_calls(
            mp,
            (module, "require_valid_contract"),
            (Path, "open"),
            (verification_service, "verify_task"),
        )
        validate_node_evidence(deepcopy(base_v1), require_passed=True)

    dest, arch = tmp_path / "node-evidence.json", tmp_path / "node-archive.json"
    module.save_evidence(dest, deepcopy(base_v1), archive_path=arch)
    assert json.loads(dest.read_text()) == json.loads(arch.read_text()) == base_v1
    with monkeypatch.context() as mp:
        forbid_calls(mp, (module, "atomic_write_json"))
        bad = deepcopy(base_v1)
        _replace_evidence_value(bad, ("node_binding", "profile", "revision"), 1.0)
        expect_error(module.save_evidence, dest, bad, archive_path=arch)


def _setup_synthetic_engine(root: Path, mp: pytest.MonkeyPatch, *, setuptools: bool = False):
    import aiflow.node_execution as runtime

    site = root / "site-packages"
    for mod in ("sitecustomize", "usercustomize"):
        mp.delitem(sys.modules, mod, raising=False)
    mp.setattr(
        runtime,
        "_engine_site_facts",
        lambda: {
            "prefix": str(site.parent),
            "base_prefix": str(site.parent),
            "site_roots": [str(site)],
            "active_site_roots": [str(site)],
            "enable_user_site": False,
        },
        raising=False,
    )
    names = {
        "aiflow": "aiflow",
        "PyYAML": "yaml",
        "jsonschema": "jsonschema",
        "attrs": "attrs",
        "referencing": "referencing",
        "jsonschema-specifications": "jsonschema_specifications",
        "rpds-py": "rpds",
        "typing_extensions": "typing_extensions",
    }
    dists, mods = {}, {}
    for name, module in names.items():
        rel = Path(module) / "__init__.py"
        p = site / rel
        p.parent.mkdir(parents=True)
        p.write_bytes(b"# controlled unit fixture; never imported\n")
        dists[name] = SimpleNamespace(
            files=[rel],
            metadata={"Name": name},
            version="1.0",
            locate_file=lambda v, b=site: b / v,
            read_text=lambda _n: None,
        )
        mods[module] = SimpleNamespace(__file__=str(p), __spec__=SimpleNamespace(origin=str(p)))
    orig_dist, orig_imp = runtime.importlib.metadata.distribution, runtime.importlib.import_module
    mp.setattr(
        runtime.importlib.metadata,
        "distribution",
        lambda n: (
            (_ for _ in ()).throw(runtime.importlib.metadata.PackageNotFoundError(n))
            if n in dists and dists[n] is None
            else (dists[n] if n in dists else orig_dist(n))
        ),
    )
    mp.setattr(runtime.importlib, "import_module", lambda n: mods[n] if n in mods else orig_imp(n))
    mp.setattr(aiflow, "__file__", str(site / "aiflow/__init__.py"))
    if not setuptools:
        return runtime, site, dists, mods
    data = runtime._DISTUTILS_PTH + b"\n"
    hook = site / "distutils-precedence.pth"
    hook.write_bytes(data)
    rec = runtime.importlib.metadata.PackagePath(hook.name)
    rec.hash = SimpleNamespace(
        mode="sha256",
        value=base64.urlsafe_b64encode(hashlib.sha256(data).digest()).decode().rstrip("="),
    )
    rec.size = len(data)
    files: list[Any] = [rec]
    for mod in ("setuptools", "_distutils_hack"):
        rel = Path(mod) / "__init__.py"
        p = site / rel
        p.parent.mkdir()
        p.write_bytes(b"# controlled startup dependency; never imported\n")
        files.append(rel)
        mods[mod] = SimpleNamespace(__file__=str(p), __spec__=SimpleNamespace(origin=str(p)))
    dists["setuptools"] = SimpleNamespace(
        files=files,
        metadata={"Name": "setuptools"},
        version="1.0",
        locate_file=lambda v, s=site: s / v,
        read_text=lambda _n: None,
    )
    return runtime, site, dists["setuptools"], mods, rec, hook


@pytest.fixture
def synthetic_installed_engine(tmp_path, monkeypatch):
    return _setup_synthetic_engine(tmp_path, monkeypatch)


def test_ordinary_engine_and_startup_contracts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import site as std_site

    import aiflow.node_execution as rt

    facts_now = rt._engine_site_facts()
    assert facts_now == {
        "prefix": str(Path(sys.prefix).absolute()),
        "base_prefix": str(Path(sys.base_prefix).absolute()),
        "site_roots": [str(Path(v).absolute()) for v in std_site.getsitepackages()],
        "active_site_roots": facts_now["active_site_roots"],
        "enable_user_site": std_site.ENABLE_USER_SITE,
    }
    eng_muts = (
        (("write", "s", "aiflow/unexpected.py", b"unrecorded"), "unrecorded file"),
        (
            (
                "attr",
                "d",
                "aiflow",
                "read_text",
                lambda _e: lambda _n: '{"dir_info":{"editable":true}}',
            ),
            "",
        ),
        (lambda _e: [1, 4096], "Combined material inventory"),
    )
    for idx, (mut, msg) in enumerate(eng_muts):
        with monkeypatch.context() as mp:
            runtime, site, dists, mods = _setup_synthetic_engine(tmp_path / f"eng-{idx}", mp)
            res = apply_ops({"s": site, "d": dists, "m": mods, "aiflow": aiflow}, mut)
            caught = expect_error(runtime._engine, budget=res if isinstance(res, list) else None)
            assert not msg or msg in str(caught)

    with monkeypatch.context() as mp:
        runtime, site, _d, _m, _r, _hk = _setup_synthetic_engine(
            tmp_path / "st", mp, setuptools=True
        )
        budget = [1000, 1024 * 1024]
        startup = runtime._engine_startup(site, budget)
        assert startup["setuptools"] is True and len(startup["files"]) == 1 and budget[0] == 998
        inv = runtime._engine()
        assert (
            inv["startup"]["setuptools"] is True
            and inv["distributions"][-1]["name"] == "setuptools"
        )

    for idx, mut in enumerate(
        (
            lambda e: e["hk"].write_bytes(e["hk"].read_bytes().replace(b"local", b"wrong")),
            ("write", "s", "setuptools/unbound.pyc", b"unrecorded"),
        )
    ):
        with monkeypatch.context() as mp:
            runtime, site, dist, mods, record, hook = _setup_synthetic_engine(
                tmp_path / f"sm-{idx}", mp, setuptools=True
            )
            res = apply_ops(
                {"mp": mp, "s": site, "d": dist, "m": mods, "r": record, "hk": hook}, mut
            )
            expect_error(runtime._engine, budget=res if isinstance(res, list) else None)

    with monkeypatch.context() as mp:
        runtime, site, _d, _m = _setup_synthetic_engine(tmp_path / "sf", mp)
        facts = runtime._engine_site_facts()
        facts["prefix"] = "relative"
        mp.setattr(runtime, "_engine_site_facts", lambda fl=facts: fl)
        expect_error(runtime._engine_startup, site, [1000, 1024 * 1024])

    with monkeypatch.context() as mp:
        runtime, site, _d, _m = _setup_synthetic_engine(tmp_path / "sr-0", mp)
        (site.parent / "pyvenv.cfg").write_bytes(b"include-system-site-packages=true\n")
        expect_error(runtime._engine_startup, site, [1000, 1024 * 1024])


def _negative_process_original(runtime, directory, argv, cwd, environment, stdout):
    receipt = make_process_receipt(argv, cwd, environment, stdout)
    write_tree(
        directory,
        {
            "stdout.raw": stdout,
            "stdout.log": stdout,
            "stderr.raw": b"",
            "stderr.log": b"",
            "receipt.json": runtime._canonical(receipt),
        },
    )
    return receipt


_NEGATIVE_MATERIAL_PAYLOAD_SEED_CACHE: list[Path] = []


def _get_negative_material_payload_seed() -> Path:
    if _NEGATIVE_MATERIAL_PAYLOAD_SEED_CACHE:
        return _NEGATIVE_MATERIAL_PAYLOAD_SEED_CACHE[0]
    import aiflow.node_execution as runtime

    seed_dir = tempfile.TemporaryDirectory(
        prefix="aiflow-neg-mat-seed-", ignore_cleanup_errors=True
    )
    atexit.register(seed_dir.cleanup)
    payload = Path(seed_dir.name) / "preparation"
    pe = bytearray(128)
    for off, val in ((0, b"MZ"), (60, b"@\0\0\0PE\0\0d\x86"), (88, b"\x0b\x02")):
        pe[off : off + len(val)] = val
    deps = {
        f"dependencies/node_modules/{n}/package.json": runtime._canonical({"name": n, "version": v})
        for n, v in (
            ("vitest", runtime.VERSIONS["vitest"]),
            ("@vitest/coverage-v8", runtime.VERSIONS["vitest"]),
            ("vite", runtime.VERSIONS["vite"]),
        )
    }
    write_tree(
        payload,
        {
            "node/node.exe": bytes(pe),
            "node/node_modules/npm/bin/npm-cli.js": b"fixed synthetic fixture bytes",
            "node/npm.cmd": b"fixed synthetic fixture bytes",
            "node/node_modules/npm/bin/npm.cmd": b"fixed synthetic fixture bytes",
            "node/node_modules/npm/package.json": runtime._canonical(
                {"name": "npm", "version": runtime.VERSIONS["npm"]}
            ),
            **deps,
        },
    )
    _NEGATIVE_MATERIAL_PAYLOAD_SEED_CACHE.append(payload)
    return payload


def _build_negative_materials(root: Path, monkeypatch: pytest.MonkeyPatch):
    import aiflow.node_execution as runtime

    payload = root / ".ai/tasks/TASK-0001/logs/node-payload/preparation"
    payload.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(_get_negative_material_payload_seed(), payload)
    node_root = payload / "node"
    package = {"name": "npm", "version": runtime.VERSIONS["npm"]}
    deps = payload / "dependencies/node_modules"
    packages = {
        "node_modules/" + n: {
            "version": v,
            "resolved": "https://registry.npmjs.org/synthetic/-/synthetic.tgz",
            "integrity": "sha512-synthetic",
        }
        for n, v in (
            ("vitest", runtime.VERSIONS["vitest"]),
            ("@vitest/coverage-v8", runtime.VERSIONS["vitest"]),
            ("vite", runtime.VERSIONS["vite"]),
        )
    }
    source, engine, host = (
        {"files": [], "subject": "synthetic"},
        {"distributions": []},
        {"git": {"path": str(root / "Git/cmd/git.exe")}},
    )
    monkeypatch.setattr(runtime, "_source", lambda *_a, **_kw: source)
    monkeypatch.setattr(
        runtime, "_source_contract", lambda *_a, **_kw: ({}, {"packages": packages})
    )
    monkeypatch.setattr(runtime, "_engine", lambda **_kw: engine)
    monkeypatch.setattr(runtime, "_host_tools", lambda **_kw: host)
    inventory = runtime._inventory(node_root)
    manifests = {
        "source.json": deepcopy(source),
        "node.json": {"runtime": inventory, "selected": "node.exe"},
        "npm.json": runtime._npm_manifest(inventory, package),
        "dependencies.json": runtime._inventory(deps),
        "engine.json": deepcopy(engine),
        "host-tools.json": deepcopy(host),
        "preflight.json": {},
    }
    prepared = {
        "payload": {"path": str(payload)},
        "binding": {"subject_commit": "b" * 40, "profile": runtime.PROFILE},
    }
    preflight_root = payload.parent.parent / "node-preflight-preparation"
    environment = runtime._preflight_env(payload, preflight_root, host["git"]["path"])
    for name, argv, expected in runtime._preflight_specs(payload):
        d = preflight_root / name
        rec = _negative_process_original(
            runtime, d, argv, payload, environment, expected.encode() + b"\n"
        )
        manifests["preflight.json"][name] = {
            "directory": str(d),
            "receipt": rec,
            "expected": expected,
        }
    return runtime, payload, prepared, manifests


@pytest.fixture
def negative_material_originals(tmp_path, monkeypatch):
    return _build_negative_materials(tmp_path, monkeypatch)


def test_material_recheck_governance_advancement_and_bounded_reads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, node_policy_directory, node_public_evidence
) -> None:
    import aiflow.node_execution as runtime
    from aiflow.process_runner import NodeProcessResult

    def _set_raw_v(e: dict[str, Any]) -> None:
        (e["pd"] / "stdout.raw").write_bytes(b"v0.0.0\n")
        (e["pd"] / "stdout.log").write_bytes(b"v0.0.0\n")
        e["rec"].update(stdout_size=7, stdout_sha256=e["rt"]._sha(b"v0.0.0\n"))

    mat_muts = (
        (("corrupt", "p", "node/node.exe"), "NODE_MATERIALS_DRIFT", None),
        (_set_raw_v, None, "preflight version changed"),
    )
    for idx, (mut, code, msg) in enumerate(mat_muts):
        with monkeypatch.context() as mp:
            rt, payload, prepared, manifests = _build_negative_materials(tmp_path / f"mr-{idx}", mp)
            np = manifests["preflight.json"]["node"]
            rec, pd = np["receipt"], Path(np["directory"])
            apply_ops(
                {"rt": rt, "p": payload, "pr": prepared, "m": manifests, "rec": rec, "pd": pd}, mut
            )
            (pd / "receipt.json").write_bytes(rt._canonical(rec))
            with pytest.raises(AiflowError) as caught:
                rt._check_materials(payload.parents[5], prepared, manifests)
            assert (not code or caught.value.code == code) and (not msg or msg in str(caught.value))

    for hook in (
        "unit-injected.pth",
        "sitecustomize.py",
        "sitecustomize/__init__.py",
        "__pycache__/sitecustomize.cpython-311.pyc",
    ):
        with monkeypatch.context() as mp:
            rt_e, site, _d, _m = _setup_synthetic_engine(
                tmp_path / f"sh-{hook.replace('/', '_')}", mp
            )
            write_tree(site, {hook: b"# unrecorded startup input\n"})
            expect_error(rt_e._engine)

    for st_flag, mut_dist in ((False, True), (True, False)):
        with monkeypatch.context() as mp:
            res = _setup_synthetic_engine(tmp_path / f"st-{st_flag}", mp, setuptools=st_flag)
            rt_e, site = res[0], res[1]
            if mut_dist:
                write_tree(site, {"distutils-precedence.pth": rt_e._DISTUTILS_PTH + b"\n"})
                res[2]["setuptools"] = None
            else:
                res[2].files = []
            expect_error(rt_e._engine)

    with monkeypatch.context() as mp:
        p = tmp_path / "br-grew.bin"
        p.write_bytes(b"data")
        orig_fstat, count = runtime.os.fstat, 0

        def fstat(desc, pth=p, of=orig_fstat):
            nonlocal count
            info = of(desc)
            count += 1
            if count == 1:
                with pth.open("ab") as s:
                    s.write(b"growth beyond initial size")
            return info

        mp.setattr(runtime.os, "fstat", fstat)
        expect_error(runtime._read, p, limit=4)

    with monkeypatch.context() as mp:
        res = NodeProcessResult(
            None,
            True,
            b"token=unit-secret\n",
            b"failed",
            False,
            False,
            "unknown",
            True,
            {"job_empty": False},
        )
        mp.setattr(runtime, "run_node_process", lambda *_a, **_kw: res)
        out = tmp_path / "failed-process"
        rec = runtime._process(
            (sys.executable, "-I", "-c", "never launched"),
            cwd=tmp_path,
            environment={},
            timeout=1,
            output=out,
        )
        assert not runtime._successful(rec) and rec["cleanup"] == "unknown" and rec["timed_out"]
        assert rec["receipt"] == {"job_empty": False}
        assert (out / "stdout.raw").read_bytes() == b"token=unit-secret\n"
        assert b"unit-secret" not in (out / "stdout.log").read_bytes()
        assert runtime._json(out / "receipt.json") == rec


@pytest.fixture(scope="module")
def _governance_advancement_seed(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, str]:
    import aiflow.node_execution as runtime

    seed = tmp_path_factory.mktemp("governance-advancement-seed")
    _init_git(seed)
    (seed / ".ai/tasks/TASK-0001").mkdir(parents=True)
    (seed / ".ai/tasks/TASK-0001/approvals.json").write_bytes(b"[]")
    (seed / "protected.txt").write_bytes(b"protected input\n")
    run_git(seed, "add", ".")
    run_git(seed, "commit", "--quiet", "-m", "Synthetic baseline")
    return seed, runtime._sha((seed / "protected.txt").read_bytes())


def test_governance_advancement_append_and_rejections(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, _governance_advancement_seed: tuple[Path, str]
) -> None:
    import aiflow.node_execution as runtime

    seed, protected_sha256 = _governance_advancement_seed

    def setup(sub: Path, mp: pytest.MonkeyPatch):
        shutil.copytree(seed, sub, dirs_exist_ok=True)
        before = {
            "identity": runtime._identity(sub.lstat()),
            "files": [{"path": "protected.txt", "sha256": protected_sha256}],
            "task": {"task_id": "TASK-0001"},
            "git": runtime._git_state(sub),
            "metadata": [],
            "git_audit": runtime._git_audit_inputs(sub),
            "events": [{"event_type": "verification_passed", "payload": {}}],
            "governance": {
                "paths": [".ai/tasks/TASK-0001/approvals.json"],
                "immutable": {"review": "a" * 64},
                "approvals": [{"bound": "original"}],
            },
        }
        after = deepcopy(before)
        mp.setattr(runtime, "_root_snapshot", lambda *_a, af=after: af)
        return sub, sub / ".ai/tasks/TASK-0001", before, after

    with monkeypatch.context() as mp:
        root, task, before, after = setup(tmp_path / "append", mp)
        (task / "approvals.json").write_bytes(b"[{},{}]")
        run_git(root, "add", ".ai/tasks/TASK-0001/approvals.json")
        run_git(root, "commit", "--quiet", "-m", "Synthetic governance append")
        after["git"], after["git_audit"] = runtime._git_state(root), runtime._git_audit_inputs(root)
        after["events"].extend([{"event_type": "code_approved"}, {"event_type": "review_recorded"}])
        after["governance"]["approvals"].append({"bound": "appended"})
        after["governance"]["immutable"]["new-review"] = "b" * 64
        runtime._check_root(root, "TASK-0001", before)
        assert (root / "protected.txt").read_bytes() == b"protected input\n"

    with monkeypatch.context() as mp:
        root, _t, before, after = setup(tmp_path / "rej-diverge", mp)
        run_git(root, "checkout", "--orphan", "synthetic-divergent")
        (root / "protected.txt").write_bytes(b"changed input\n")
        run_git(root, "add", "protected.txt")
        run_git(root, "commit", "--quiet", "-m", "Synthetic forbidden advancement")
        after["git"] = runtime._git_state(root)
        expect_error(runtime._check_root, root, "TASK-0001", before)


def test_preparation_late_failure_never_publishes_a_usable_selection(
    negative_material_originals, monkeypatch
) -> None:
    runtime, old_payload, _prepared, _manifests = negative_material_originals
    payload = old_payload.with_name("late-preparation")
    old_payload.rename(payload)
    root = payload.parents[5]
    monkeypatch.setattr(
        runtime,
        "_binding",
        lambda *_a: ({"subject_commit": "b" * 40, "profile": runtime.PROFILE}, None),
    )
    calls: list[str] = []

    def process(argv, *, cwd, environment, timeout, output):
        calls.append(output.name)
        data = (
            "v" + runtime.VERSIONS["node"] if output.name == "node" else runtime.VERSIONS["npm"]
        ).encode() + b"\n"
        return _negative_process_original(runtime, output, argv, cwd, environment, data)

    write = runtime._write_new
    monkeypatch.setattr(runtime, "_process", process)
    monkeypatch.setattr(
        runtime,
        "_write_new",
        lambda p, d: (
            (_ for _ in ()).throw(OSError("fail")) if p.name == "prepared.json" else write(p, d)
        ),
    )
    with pytest.raises(OSError):
        runtime.prepare_node_materials(root, "TASK-0001", payload_root=payload)
    assert calls == ["node", "npm"]
    preflight = payload.parent.parent / "node-preflight-late-preparation"
    assert all((preflight / name / "receipt.json").is_file() for name in calls)
    assert not list((payload.parent.parent / "node-prepared").glob("*/prepared.json"))
    assert (payload / "node/node.exe").is_file() and list(
        (payload.parent.parent / "node-prepared").glob("*/source.json")
    )
    monkeypatch.setattr(runtime, "_write_new", write)

    def _prep():
        shutil.rmtree(preflight)
        return runtime.prepare_node_materials(root, "TASK-0001", payload_root=payload)

    expect_error(_prep)
    for d in (payload.parent.parent / "node-prepared").iterdir():
        shutil.rmtree(d)
    sel = _prep()
    assert _prep() == sel
    (payload.parent.parent / "node-prepared" / sel / "source.json").write_bytes(b"{}")
    expect_error(_prep)


_NEGATIVE_TRANSACTION_GIT_SEEDS: dict[tuple[int, bool], tuple[Path, str, str, dict[str, Any]]] = {}


def _get_negative_transaction_git_seed(
    revision: int, native_sources: bool
) -> tuple[Path, str, str, dict[str, Any]]:
    key = (revision, native_sources)
    if key in _NEGATIVE_TRANSACTION_GIT_SEEDS:
        return _NEGATIVE_TRANSACTION_GIT_SEEDS[key]
    import aiflow.node_execution as runtime

    seed_dir = tempfile.TemporaryDirectory(
        prefix=f"aiflow-neg-tx-seed-r{revision}-", ignore_cleanup_errors=True
    )
    atexit.register(seed_dir.cleanup)
    root = Path(seed_dir.name)
    ts_opts = {
        "outDir": "dist",
        "rootDir": "src/local",
        **dict.fromkeys(("sourceMap", "declaration", "declarationMap"), True),
    }
    write_tree(
        root,
        {
            **{
                f".ai/policy/{n}": yaml.safe_dump(d, sort_keys=False).encode("utf-8")
                for n, d in node_policy_documents(revision).items()
            },
            ".ai/tasks/TASK-0001/approvals.json": b"[]",
            ".ai/tasks/TASK-0001/spec.md": b"# Controlled negative transaction specification\n",
            ".ai/repository-id": b"11111111-2222-3333-4444-555555555555",
            ".gitignore": b"/.ai/tasks/*/logs/\n",
            "src/local/example.ts": b"export const value = 0;\n",
            "tsconfig.json": runtime._canonical({"compilerOptions": ts_opts}),
            **(_NATIVE_OWNERSHIP_UNIT_BYTES if native_sources else {}),
        },
    )
    source_file = root / "src/local/example.ts"
    _init_git(root)
    run_git(root, "checkout", "-b", "codex/synthetic-transaction")
    run_git(root, "add", ".")
    run_git(root, "commit", "--quiet", "-m", "Synthetic transaction baseline")
    base = run_git(root, "rev-parse", "HEAD")
    source_file.write_bytes(b"export const value = 1;\n")
    run_git(root, "add", "src/local/example.ts")
    run_git(root, "commit", "--quiet", "-m", "Synthetic transaction subject")
    subject = run_git(root, "rev-parse", "HEAD")
    _NEGATIVE_TRANSACTION_GIT_SEEDS[key] = (root, base, subject, _transaction_source(root, subject))
    return _NEGATIVE_TRANSACTION_GIT_SEEDS[key]


@pytest.fixture
def negative_node_transaction(
    negative_material_originals, node_policy_directory, monkeypatch, request
):
    import aiflow.node_execution as runtime
    import aiflow.storage as storage
    import aiflow.task_service as task_service
    from aiflow.decision_units import classification_input_digest, parse_decision_units
    from aiflow.evidence import EvidenceFacts
    from aiflow.specification import specification_digest

    _runtime, payload, _prepared, manifests = negative_material_originals
    root = payload.parents[5]
    revision, native_sources = getattr(request, "param", (1, False))
    seed_root, base, subject, seed_source = _get_negative_transaction_git_seed(
        revision, native_sources
    )
    shutil.copytree(seed_root, root, dirs_exist_ok=True)
    task_dir = root / ".ai/tasks/TASK-0001"
    bundle = load_policy_bundle(root)
    spec_sha256 = specification_digest((task_dir / "spec.md").read_text(encoding="utf-8"))
    if native_sources:
        monkeypatch.setattr(
            runtime,
            "NATIVE_OWNERSHIP_INPUTS",
            {name: runtime._sha(data) for name, data in _NATIVE_OWNERSHIP_UNIT_BYTES.items()},
        )
    manifests["source.json"] = deepcopy(seed_source)
    manifests["host-tools.json"] = {
        "python": {"path": sys.executable},
        "git": {"path": shutil.which("git") or manifests["host-tools.json"]["git"]["path"]},
    }
    binding = {
        "task_id": "TASK-0001",
        "repository_id": "11111111-2222-3333-4444-555555555555",
        "branch": "codex/synthetic-transaction",
        "base_commit": base,
        "subject_commit": subject,
        "subject_tree": seed_source["subject_tree"],
        "spec_sha256": spec_sha256,
        "policy_sha256": bundle.sha256,
        "classification_input_sha256": "a" * 64,
        "profile": runtime.PROFILE if revision == 1 else runtime.PROFILE_V2,
    }
    patch_attrs(
        monkeypatch,
        runtime,
        _source=lambda *_a, **_kw: manifests["source.json"],
        _engine=lambda **_kw: manifests["engine.json"],
        _host_tools=lambda **_kw: manifests["host-tools.json"],
    )
    unit = json.loads((ROOT / "tests/fixtures/contracts/valid/decision-unit.json").read_text())
    record = SimpleNamespace(
        task={
            **binding,
            "decision_units": [unit],
            "goal": "Controlled failure transaction",
            "allowed_scope": ["src/local/example.ts"],
            "forbidden_actions": [],
            "frozen_spec_sha256": spec_sha256,
            "current_state": "VERIFYING",
        },
        events=[],
    )
    binding["classification_input_sha256"] = classification_input_digest(
        record.task, parse_decision_units(record.task)
    )
    settings: dict[str, Any] = dict.fromkeys(("material_checks",), 0) | {
        "level": "V0",
        "fault": "last_nonzero",
        "calls": [],
        "events": [],
    }
    monkeypatch.setattr(
        task_service,
        "read_task_record_strict",
        lambda *_a: SimpleNamespace(task=record.task, events=list(settings["events"])),
    )
    orig_read_task_json = storage.read_task_json

    def read_json(r, t, n, **kw):
        if n == "classification.json":
            return {
                "effective_verification_level": settings["level"],
                "classifications": [{"verification_level": settings["level"]}],
                "subject_commit": subject,
                "policy_sha256": bundle.sha256,
                "classification_input_sha256": binding["classification_input_sha256"],
            }
        return orig_read_task_json(r, t, n, **kw)

    monkeypatch.setattr(storage, "read_task_json", read_json)

    def material_check(*_a):
        settings["material_checks"] += 1
        if settings["fault"] == "late_materials" and settings["material_checks"] == 2:
            raise runtime._error("Controlled final material drift", "UNIT_MATERIALS_DRIFT")

    monkeypatch.setattr(runtime, "_check_materials", material_check)
    encoded = {n: runtime._canonical(manifests[n]) for n in runtime.MANIFEST_NAMES}
    prepared = {
        "schema_version": "1.0",
        "kind": "aiflow-node-prepared-3.1" if revision == 1 else "aiflow-node-prepared-3.2",
        "binding": binding,
        "payload": {"path": str(payload), "identity": runtime._identity(payload.lstat())},
        "manifests": [
            {"name": n, "size": len(d), "sha256": runtime._sha(d)} for n, d in encoded.items()
        ],
        "versions": runtime.VERSIONS,
        "semantic_contract_sha256": runtime._semantic_digest(binding),
    }
    prepared_data = runtime._canonical(prepared)
    selector = runtime._sha(prepared_data)
    selected = task_dir / "logs/node-prepared" / selector
    selected.mkdir(parents=True)
    for n, d in {**encoded, "prepared.json": prepared_data}.items():
        (selected / n).write_bytes(d)

    def process(argv, *, cwd, environment, timeout, output):
        name = output.name
        settings["calls"].append(name)
        if name.startswith("setup-"):
            completed = subprocess.run(
                argv, cwd=cwd, env=environment, capture_output=True, timeout=30
            )
            assert completed.returncode == 0, completed.stderr.decode(errors="replace")
        if name == "EXEC-004":
            for rel in runtime._dist_paths(cwd, manifests["source.json"]):
                p = cwd / rel
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_bytes(b"synthetic build bytes for a failing transaction\n")
        receipt = _negative_process_original(
            runtime, output, argv, cwd, environment, b"negative transaction process seam\n"
        )
        receipt["timeout_seconds"] = timeout
        if settings["fault"] == "clone_unknown" and name == "setup-clone":
            receipt.update(returncode=None, cleanup="unknown", execution_error=True)
        if settings["fault"] == "json_limit_final" and name == "EXEC-008":
            monkeypatch.setattr(runtime, "MAX_JSON_BYTES", 1)
        if settings["fault"] == "last_nonzero" and name == "EXEC-008":
            receipt["returncode"] = 17
        elif settings["fault"] == "helper_unknown" and name == "EXEC-010":
            receipt.update(returncode=None, cleanup="unknown", execution_error=True)
        (output / "receipt.json").write_bytes(runtime._canonical(receipt))
        return receipt

    monkeypatch.setattr(runtime, "_process", process)

    def execute(fault="last_nonzero", level="V0", run_id=None, **kw):
        settings.update(level=level, fault=fault, material_checks=0, calls=[])
        run_id = run_id or ("n" if revision == 2 else "unit-negative-" + fault.replace("_", "-"))
        cmd = (
            "python",
            "-m",
            "aiflow",
            "verify",
            "TASK-0001",
            "--actor",
            "synthetic-agent",
            "--node-materials",
            selector,
        )
        if kw.get("installed_reference") is not None:
            cmd = (*cmd, "--installed-mutations", run_id)
        facts = EvidenceFacts(
            "TASK-0001",
            ("DU-001",),
            binding["repository_id"],
            binding["branch"],
            base,
            subject,
            binding["spec_sha256"],
            bundle.sha256,
            binding["classification_input_sha256"],
            level,
            "local",
            run_id,
            task_dir / "logs" / run_id,
            "2026-10-31T00:00:00Z",
            cmd,
        )
        evidence = runtime.execute_node_verification(
            root,
            "TASK-0001",
            material_sha256=selector,
            context=VerificationContext(root, "TASK-0001", base, subject, sys.executable, run_id),
            bundle=bundle,
            facts=facts,
            **kw,
        )
        if fault != "pass_v2":
            assert evidence["conclusion"] == "failed"
        return evidence, (task_dir / "logs" / run_id) / "node"

    return runtime, root, settings, execute


@pytest.mark.parametrize(
    ("fault", "level", "prefix"),
    [("last_nonzero", "V0", 8), ("helper_unknown", "V1", 10), ("late_materials", "V0", 8)],
)
def test_negative_transaction_preserves_prefix_and_never_runs_after_failure(
    negative_node_transaction, fault, level, prefix
) -> None:
    runtime, _root, settings, execute = negative_node_transaction
    evidence, node_dir = execute(fault, level)
    validate_node_evidence(evidence)
    with pytest.raises(AiflowError):
        validate_node_evidence(evidence, require_passed=True)
    expected_ids = [f"EXEC-{i:03d}" for i in range(1, prefix + 1)]
    assert settings["calls"] == ["setup-clone", "setup-checkout", *expected_ids]
    original = runtime._json(node_dir / "run.json")
    assert [r["execution_id"] for r in original["executions"]] == expected_ids
    assert all((node_dir / "raw" / name / "receipt.json").is_file() for name in expected_ids)
    assert evidence["node_binding"]["coverage"] is None
    if level == "V1":
        assert evidence["checks"][-2]["status"] == evidence["checks"][-1]["status"] == "unverified"
    if fault == "helper_unknown":
        assert original["executions"][-1]["receipt"]["cleanup"] == "unknown"


@pytest.mark.parametrize(
    ("fault", "calls"),
    [
        ("clone_unknown", ["setup-clone"]),
        (
            "json_limit_final",
            ["setup-clone", "setup-checkout", *[f"EXEC-{i:03d}" for i in range(1, 9)]],
        ),
    ],
)
def test_transaction_setup_and_publication_faults_keep_originals_without_continuation(
    negative_node_transaction, fault, calls
) -> None:
    _rt, root, settings, execute = negative_node_transaction
    with pytest.raises(AiflowError):
        execute(fault)
    run = root / ".ai/tasks/TASK-0001/logs" / ("unit-negative-" + fault.replace("_", "-")) / "node"
    assert settings["calls"] == calls and not (run / "run.json").exists()
    assert all((run / "raw" / name / "receipt.json").is_file() for name in calls)


def test_failed_transaction_cannot_be_consumed_after_readonly_original_recheck(
    negative_node_transaction, monkeypatch
) -> None:
    runtime, root, settings, execute = negative_node_transaction
    with _baseline_root_and_checkout_guard(runtime, monkeypatch) as (
        captured,
        checkout_captured,
        _,
    ):
        base_evidence, node_dir = execute("late_materials", "V0")
        assert len(captured) == len(checkout_captured) == 9 and settings["material_checks"] == 2
    original = runtime._json(node_dir / "run.json")
    assert len(original["executions"]) == 8 and all(
        runtime._successful(r["receipt"]) for r in original["executions"]
    )
    settings["fault"] = "read_only_recheck"
    run_path = node_dir / "run.json"
    orig_run = run_path.read_bytes()

    raw8, orig_npmrc = node_dir / "raw/EXEC-008/stdout.raw", (node_dir / "user.npmrc").read_bytes()
    orig_rec1 = (node_dir / "raw/EXEC-001/receipt.json").read_bytes()
    orig_raw8 = raw8.read_bytes()
    doc0 = json.loads(orig_run)
    dist_rel = next(i["path"] for i in doc0["outputs"]["dist"]["entries"] if i["kind"] == "file")
    dist_js = Path(doc0["outputs"]["dist"]["root"]) / dist_rel
    orig_dist_js = dist_js.read_bytes()

    def _dep_bytes(d: dict) -> Path:
        deps = Path(d["inputs"]["dependencies"]["root"])
        extra = deps / "vitest/unbound.js"
        extra.write_bytes(b"new bytes outside prepared inventory")
        d["inputs"]["dependencies"] = runtime._inventory(deps)
        return extra

    def _build_dist_fault(d: dict) -> None:
        init = d["outputs"].setdefault("build_dist", deepcopy(d["outputs"]["dist"]))
        assert set(d["outputs"]) == {"build_dist", "dist", "fixtures"}
        next(i for i in init["entries"] if i["kind"] == "file")["sha256"] = "0" * 64

    def _sel_fault(e: dict) -> None:
        z64 = "0" * 64
        e["b"]["prepared"].update(sha256=z64, ref=f"logs/node-prepared/{z64}/prepared.json")
        e["ev"]["reproduce_command"][-1] = z64

    def _env_fault(e: dict) -> None:
        e["d"]["environment"]["PATH"] = "unbound"
        e["b"]["environment_sha256"] = runtime._sha(runtime._canonical(e["d"]["environment"]))

    def _deadline_fault(e: dict) -> None:
        e["d"]["executions"][0]["receipt"]["timeout_seconds"] = 31
        raw_rec = runtime._canonical(e["d"]["executions"][0]["receipt"])
        (e["nd"] / "raw/EXEC-001/receipt.json").write_bytes(raw_rec)

    z64 = "0" * 64
    _s = lambda *p: ("set", *p)  # noqa: E731
    faults = (
        ("derived_results", False, 10, None),
        ("decision_units", False, 0, _s("ev", "decision_unit_ids", ["DU-002"])),
        ("spec_binding", False, 0, _s("ev", "spec_sha256", z64)),
        (
            "prepared_size",
            False,
            0,
            _s("b", "prepared", "size", lambda e: e["b"]["prepared"]["size"] + 1),
        ),
        ("prepared_selector", False, 0, _sel_fault),
        ("run_digest", False, 0, _s("b", "run", "sha256", z64)),
        ("run_size", False, 0, _s("b", "run", "size", lambda e: e["b"]["run"]["size"] + 1)),
        ("run_extra", True, 0, _s("d", "unbound", True)),
        ("run_version", True, 0, _s("d", "schema_version", "3.0")),
        ("run_kind", True, 0, _s("d", "kind", "unbound")),
        ("run_prepared", True, 0, _s("d", "prepared_sha256", z64)),
        ("run_binding", True, 0, _s("d", "binding", "subject_tree", "0" * 40)),
        ("run_noncanonical", True, 0, None),
        ("environment", True, 0, _env_fault),
        ("npm_config", True, 0, ("write", "nd", "user.npmrc", b"script-shell=unbound\n")),
        ("input_roles", True, 0, _s("d", "inputs", "unbound", {})),
        ("input_source", True, 0, _s("d", "inputs", "source", "files", 0, "sha256", z64)),
        ("input_runtime", True, 0, _s("d", "inputs", "runtime", "root", str(root))),
        ("dependency_role", True, 0, _s("d", "inputs", "dependencies", "root", str(root))),
        (
            "dependency_inventory",
            True,
            0,
            _s("d", "inputs", "dependencies", "entries", -1, "sha256", z64),
        ),
        ("material_digest", True, 0, _s("b", "materials_sha256", z64)),
        ("semantic_digest", True, 0, _s("b", "semantic_contract_sha256", z64)),
        ("root_roles", True, 0, _s("d", "roots", "unbound", {})),
        ("checkout_binding", True, 0, _s("d", "roots", "checkout", "files", 0, "sha256", z64)),
        ("execution_type", True, 2, _s("d", "executions", {})),
        (
            "execution_extra",
            True,
            2,
            lambda e: e["d"]["executions"].append(deepcopy(e["d"]["executions"][-1])),
        ),
        ("execution_order", True, 2, _s("d", "executions", 0, "execution_id", "EXEC-002")),
        ("execution_deadline", True, 3, _deadline_fault),
        ("execution_missing", True, 9, lambda e: e["d"]["executions"].pop()),
        ("output_roles", True, 10, ("pop", "d", "outputs", "fixtures")),
        ("dist_binding", True, 10, _s("d", "outputs", "dist", "entries", 0, "sha256", z64)),
        ("build_dist_content", True, 10, lambda e: _build_dist_fault(e["d"])),
        ("raw_stream", False, 10, lambda _e: raw8.write_bytes(b"tampered")),
        ("dist_output", False, 10, lambda _e: dist_js.write_bytes(b"tampered")),
        ("dependency_bytes", True, 0, lambda e: _dep_bytes(e["d"])),
    )
    restore = {
        "raw_stream": (raw8, orig_raw8),
        "dist_output": (dist_js, orig_dist_js),
        "npm_config": (node_dir / "user.npmrc", orig_npmrc),
        "execution_deadline": (node_dir / "raw/EXEC-001/receipt.json", orig_rec1),
    }
    for fault, touched_doc, expected_receipts, mutate in faults:
        ev = deepcopy(base_evidence)
        binding, document = ev["node_binding"], json.loads(orig_run)
        res_mut = apply_ops({"ev": ev, "b": binding, "d": document, "nd": node_dir}, mutate)
        extra_dep_file = res_mut if fault == "dependency_bytes" else None
        if touched_doc:
            raw = runtime._canonical(document) + (b"\n" if fault == "run_noncanonical" else b"")
            run_path.write_bytes(raw)
            binding["run"].update(size=len(raw), sha256=runtime._sha(raw))
        ev["node_binding_sha256"] = runtime._sha(runtime._canonical(binding))
        witnessed, validated_receipts = [], []
        validate_receipt, orig_checks = runtime._validate_receipt, runtime._checks
        with monkeypatch.context() as mp:
            mp.setattr(
                runtime,
                "_validate_receipt",
                lambda d, *a, vr=validated_receipts, fn=validate_receipt, **kw: (
                    vr.append(d.name) or fn(d, *a, **kw)
                ),
            )
            mp.setattr(
                runtime,
                "_checks",
                lambda *a, w=witnessed, fn=orig_checks, **kw: w.append(True) or fn(*a, **kw),
            )
            rejected_errors = observe_errors(mp, runtime) if fault == "build_dist_content" else []
            calls, orig_bytes = tuple(settings["calls"]), run_path.read_bytes()
            res = runtime.recheck_node_evidence(root, "TASK-0001", ev)
            assert not res.current and not res.passed and res.reason_codes
            assert run_path.read_bytes() == orig_bytes
            if fault == "build_dist_content":
                assert rejected_errors == [
                    ("NODE_OUTPUT_INVALID", "Initial and final Node output content differs")
                ]
            assert bool(witnessed) is (fault == "derived_results")
            assert (
                len(validated_receipts) == expected_receipts and tuple(settings["calls"]) == calls
            )
            assert run_path.is_file()
        if fault in restore:
            restore[fault][0].write_bytes(restore[fault][1])
        elif extra_dep_file is not None:
            extra_dep_file.unlink()
        if touched_doc:
            run_path.write_bytes(orig_run)


@pytest.mark.parametrize("negative_node_transaction", [(2, False)], indirect=True)
def test_v2_passing_execute_and_recheck_roundtrip(negative_node_transaction, monkeypatch) -> None:
    from aiflow.installed_mutations import InstalledMutationFacts, InstalledMutationReference
    from aiflow.node_verification import COVERAGE_ISTANBUL_METHOD

    runtime, root, settings, execute = negative_node_transaction
    run_id = "IMUT-0123456789abcdef"
    (nd_claim := root / f".ai/tasks/TASK-0001/logs/{run_id}/node").mkdir(parents=True)
    ref = InstalledMutationReference(f".ai/tasks/TASK-0001/logs/{run_id}/run.json", 1, "a" * 64)
    settings["events"] = [{"event_type": "verification_started", "actor": "synthetic-agent"}]
    cur = SimpleNamespace(
        inputs=SimpleNamespace(
            sha256="b" * 64, verifier_actor="synthetic-agent", verifier_context_sha256="c" * 64
        )
    )
    res_ok = tuple((f"MUT-V2-{i:03d}", "killed") for i in range(1, 6))
    mf = [InstalledMutationFacts(True, True, res_ok, ())]
    cov = {
        "scope_files": 2,
        "total": {"covered": 85, "executable": 100, "threshold": 85},
        "changed": {"covered": 9, "executable": 10, "threshold": 90, "applicability": "applicable"},
        "method": COVERAGE_ISTANBUL_METHOD,
    }
    prod = {
        "report": {"ref": "vitest.json", "size": 2, "sha256": runtime._sha(b"{}")},
        "expected_tests": [],
        "result": {"passed": True, "inventory_sha256": "d" * 64, **deepcopy(PRODUCT_CASES)},
    }

    def fake_cov(_c, nd, *_a, **_kw):
        for rel in (
            "coverage/coverage-final.json",
            "coverage/coverage-summary.json",
            "expected-map.json",
        ):
            if not (nd / rel).exists():
                (nd / rel).parent.mkdir(parents=True, exist_ok=True)
                (nd / rel).write_bytes(b"{}")
        return dict(cov)

    patch_attrs(
        monkeypatch,
        runtime,
        _installed_for_node=lambda *_a, **_kw: (cur, mf[0]),
        _coverage=fake_cov,
        _products=lambda *_a, **_kw: deepcopy(prod),
    )
    ev, _ = execute(
        "pass_v2",
        "V2",
        run_id=run_id,
        installed_reference=ref,
        node_claim_identity=runtime._identity(nd_claim.lstat()),
    )
    assert ev["conclusion"] == "passed"
    ev.update(
        verifier_actor="synthetic-agent",
        verifier_context_sha256="c" * 64,
        phase="final",
        review_refs={
            s: {"review_id": f"REV-000{i}", "context_sha256": str(i) * 64}
            for i, s in enumerate(("design", "implementation"), 1)
        },
    )
    validate_node_evidence(rebind_evidence(ev))
    assert runtime.recheck_node_evidence(root, "TASK-0001", ev).passed
    ev_fail = deepcopy(ev)
    ev_fail["conclusion"] = "failed"
    assert not runtime.recheck_node_evidence(root, "TASK-0001", rebind_evidence(ev_fail)).passed
    for mut in (
        lambda e: e["node_binding"]["coverage"].__setitem__("scope_files", 3),
        lambda e: e["installed_mutation"]["reference"].__setitem__("ref", "other/run.json"),
        lambda e: e["node_binding"]["product_tests"].__setitem__("inventory_sha256", "0" * 64),
        lambda e: e.__setitem__("verifier_context_sha256", "0" * 64),
    ):
        bad = deepcopy(ev)
        mut(bad)
        assert not runtime.recheck_node_evidence(root, "TASK-0001", rebind_evidence(bad)).current
    mf[0] = InstalledMutationFacts(
        True, False, (("MUT-V2-001", "survived"), *res_ok[1:]), ("survived",)
    )
    assert not runtime.recheck_node_evidence(root, "TASK-0001", ev).current


@pytest.fixture(scope="module")
def _source_contract_git_seeds(
    tmp_path_factory: pytest.TempPathFactory,
) -> tuple[Path, dict[str, Any]]:
    import aiflow.node_execution as runtime

    baseline_repo = tmp_path_factory.mktemp("source-contract-baseline-git")
    _init_git(baseline_repo)
    package = {
        "scripts": {
            **{
                n: "controlled unit fixture"
                for n in ("build", "check", "typecheck", "docs:check", "clean")
            },
            "test": runtime.SEMANTIC_CONTRACT["test_script"],
        }
    }
    write_tree(
        baseline_repo,
        {
            "package.json": runtime._canonical(package),
            "package-lock.json": runtime._canonical({"lockfileVersion": 3}),
            "tsconfig.json": b"{}",
            "tsconfig.tests.json": b"{}",
            "vitest.config.ts": b"export default {};\n",
            "agent-commands.json": b"{}",
        },
    )
    run_git(baseline_repo, "add", ".")
    run_git(baseline_repo, "commit", "--quiet", "-m", "Controlled invalid source contract")
    return baseline_repo, _transaction_source(
        baseline_repo, run_git(baseline_repo, "rev-parse", "HEAD")
    )


def test_source_contract_rejects_real_git_execution_input_drift(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    _source_contract_git_seeds: tuple[Path, dict[str, Any]],
) -> None:
    import aiflow.node_execution as runtime

    baseline_repo, baseline_source = _source_contract_git_seeds
    cases = (
        ("gitcfg-0", lambda s: run_git(s, "config", "core.hooksPath", "unit-undeclared"), True),
        ("sc-0", lambda s: (s / "agent-commands.json").unlink(), False),
        ("sc-1", lambda s: write_tree(s, {"scripts/.npmrc": b"script-shell=unreviewed\n"}), False),
        ("sc-2", lambda s: write_tree(s, {".gitattributes": b"* filter=unit-undeclared\n"}), False),
    )
    for name, mutate, keep_source in cases:
        with monkeypatch.context() as mp:
            mp.delenv("NODE_OPTIONS", raising=False)
            sub = tmp_path / name
            shutil.copytree(baseline_repo, sub, dirs_exist_ok=True)
            mutate(sub)
            if not keep_source:
                run_git(sub, "add", "-A", ".")
                run_git(sub, "commit", "--quiet", "-m", "Controlled invalid source contract")
            src = (
                deepcopy(baseline_source)
                if keep_source
                else _transaction_source(sub, run_git(sub, "rev-parse", "HEAD"))
            )
            forbid_calls(mp, (runtime, "_process"))
            expect_error(runtime._source_contract, sub, src)
            assert not (sub / ".ai/tasks/TASK-0001/logs").exists()


def _make_native_ownership_case(root_base: Path, mp: pytest.MonkeyPatch):
    import aiflow.node_execution as runtime

    root, temporary = root_base / "checkout", root_base / "tmp"
    root.mkdir(parents=True)
    temporary.mkdir()
    rows, pins = [], {}
    for name, data in _NATIVE_OWNERSHIP_UNIT_BYTES.items():
        p = root / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)
        pins[name] = hashlib.sha256(data).hexdigest()
        hdr = b"blob " + str(len(data)).encode("ascii") + b"\0" + data
        rows.append(
            {
                "path": name,
                "size": len(data),
                "sha256": pins[name],
                "blob": hashlib.sha1(hdr).hexdigest(),
            }
        )
    mp.setattr(runtime, "NATIVE_OWNERSHIP_INPUTS", pins)
    attempts = forbid_calls(
        mp,
        (runtime, "_process"),
        (runtime, "_write_new"),
        message="Native output must be read only",
    )
    return SimpleNamespace(
        runtime=runtime,
        root=root,
        temporary=temporary,
        source={"files": rows},
        pins=pins,
        cs_sha=pins["scripts/windows-owned-launcher.cs"],
        attempts=attempts,
    )


def native_ownership_cache(case, executable=b"synthetic executable bytes; never executed\n"):
    directory = case.root / ".runtime/native-ownership"
    directory.mkdir(parents=True)
    binary = directory / f"own-{case.cs_sha}.exe"
    binary.write_bytes(executable)
    sidecar = binary.with_name(binary.name + ".json")
    sidecar.write_bytes(
        json.dumps(
            {"sourceHash": case.cs_sha, "executableHash": hashlib.sha256(executable).hexdigest()},
            separators=(",", ":"),
        ).encode()
        + b"\n"
    )
    return directory, binary, sidecar


def test_native_ownership_roles_cache_sidecar_and_output_exemptions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import aiflow.node_execution as rt

    assert rt.NATIVE_OWNERSHIP_DIRECTORY == ".runtime/native-ownership"
    assert set(rt.NATIVE_OWNERSHIP_INPUTS) == set(_NATIVE_OWNERSHIP_UNIT_BYTES)
    assert rt.NATIVE_OWNERSHIP_INPUTS["scripts/windows-owned-launcher.cs"].startswith("7972a55b")
    assert rt.NATIVE_OWNERSHIP_INPUTS["src/local/ownership/windows-native.ts"].startswith(
        "438e19b6"
    )
    for sub_name in ("absent", "src-0", "complete"):
        with monkeypatch.context() as mp:
            case = _make_native_ownership_case(tmp_path / sub_name, mp)
            if sub_name == "absent":
                for row in case.source["files"]:
                    (case.root / row["path"]).unlink()
                case.source["files"] = []
                assert case.runtime._native_ownership_applicable(case.root, case.source) is False
                assert case.runtime._native_ownership_inventory(case.root, case.source) is None
                assert set(
                    case.runtime._fixtures(case.root, case.temporary, case.source, revision=2)
                ) == {"temporary"}
                native_ownership_cache(case)
                expect_error(case.runtime._native_ownership_inventory, case.root, case.source)
                expect_error(
                    case.runtime._fixtures, case.root, case.temporary, case.source, revision=2
                )
            elif sub_name == "src-0":
                cs, ts = case.source["files"]
                apply_ops(
                    {"c": case, "cs": cs, "ts": ts, "ts_p": case.root / ts["path"]},
                    (("unlink", "ts_p"), ("set", "c", "source", "files", lambda e: [e["cs"]])),
                )
                expect_error(case.runtime._native_ownership_applicable, case.root, case.source)
                assert not (case.root / ".runtime").exists()
            else:
                assert case.runtime._native_ownership_applicable(case.root, case.source) is True
                expect_error(case.runtime._native_ownership_inventory, case.root, case.source)
                d, b, s = native_ownership_cache(case)
                inv = case.runtime._native_ownership_inventory(case.root, case.source)
                assert inv == case.runtime._inventory(d)
                assert {r["path"] for r in inv["entries"]} == {b.name, s.name}
            assert not case.attempts

    with monkeypatch.context() as mp:
        case = _make_native_ownership_case(tmp_path / "ex-2-True", mp)
        native_ownership_cache(case)
        fixtures = case.runtime._fixtures(case.root, case.temporary, case.source, revision=2)
        assert fixtures["native_ownership"] == case.runtime._native_ownership_inventory(
            case.root, case.source
        )
        for dn in ("node_modules", "dist"):
            (case.root / dn).mkdir()
        (case.root / ".runtime/unreviewed-neighbor").mkdir()
        expect_error(
            case.runtime._output_check,
            case.root,
            case.source,
            case.runtime._inventory(case.root / "dist"),
            case.runtime._inventory(case.root / "node_modules"),
            fixtures,
            revision=2,
        )
        assert not case.attempts


def test_native_ownership_reparse_roles_are_not_followed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    case = _make_native_ownership_case(tmp_path, monkeypatch)
    _d, b, _s = native_ownership_cache(case)
    owned = case.root.parent / "owned-link-executable"
    b.rename(owned)
    try:
        b.symlink_to(owned)
    except OSError as error:
        pytest.skip(f"Host does not allow the owned synthetic symlink: {error.errno}")
    with pytest.raises(AiflowError):
        case.runtime._native_ownership_inventory(case.root, case.source)
    assert not case.attempts


def _tamper_native_binary(binary: Path, data: bytes) -> None:
    sidecar = binary.with_name(binary.name + ".json")
    binary.write_bytes(data)
    doc = json.loads(sidecar.read_bytes())
    doc["executableHash"] = hashlib.sha256(data).hexdigest()
    sidecar.write_bytes(json.dumps(doc, separators=(",", ":")).encode() + b"\n")


@pytest.fixture
def native_ownership_transaction(negative_node_transaction, monkeypatch):
    runtime, root, settings, execute = negative_node_transaction
    process, inventory = runtime._process, runtime._native_ownership_inventory
    events, sealed = [], []
    cs_sha = runtime.NATIVE_OWNERSHIP_INPUTS["scripts/windows-owned-launcher.cs"]

    def observe_inventory(checkout, source):
        observed = inventory(checkout, source)
        events.append(("inventory", settings["calls"][-1]))
        sealed.append(deepcopy(observed))
        return observed

    def controlled_process(argv, *, cwd, environment, timeout, output):
        events.append(("process", output.name))
        receipt = process(argv, cwd=cwd, environment=environment, timeout=timeout, output=output)
        if tuple(argv[-2:]) == ("run", "check"):
            native_ownership_cache(SimpleNamespace(root=cwd, cs_sha=cs_sha))
        if settings["native_fault"] == "coverage_drift" and output.name == "EXEC-009":
            _tamper_native_binary(
                next((output.parent.parent / "checkout/.runtime/native-ownership").glob("*.exe")),
                b"self-consistent replacement after first seal\n",
            )
        return receipt

    monkeypatch.setattr(runtime, "_process", controlled_process)
    monkeypatch.setattr(runtime, "_native_ownership_inventory", observe_inventory)
    monkeypatch.setattr(runtime, "_coverage", lambda *_a, **_kw: None)

    def guarded_execute(*args, **kwargs):
        with _baseline_root_and_checkout_guard(runtime, monkeypatch):
            return execute(*args, **kwargs)

    return SimpleNamespace(
        runtime=runtime,
        root=root,
        settings=settings,
        execute=guarded_execute,
        events=events,
        sealed=sealed,
    )


@pytest.mark.parametrize("negative_node_transaction", [(2, True)], indirect=True)
@pytest.mark.parametrize("tmp_path", ["native-owned"], indirect=True)
@pytest.mark.parametrize(("level", "fault"), [("V0", "valid"), ("V1", "coverage_drift")])
def test_native_ownership_transaction_seals_only_successful_check_and_never_reselects(
    native_ownership_transaction, level, fault
) -> None:
    case = native_ownership_transaction
    case.settings["native_fault"] = fault
    evidence, directory = case.execute("late_materials", level)
    document, calls = case.runtime._json(directory / "run.json"), case.settings["calls"]
    assert evidence["conclusion"] == "failed" and calls[:7] == ["setup-clone", "setup-checkout"] + [
        f"EXEC-{i:03d}" for i in range(1, 6)
    ]
    if fault == "coverage_drift":
        assert calls[-1] == "EXEC-009" and "EXEC-010" not in calls
        assert document["outputs"].get("fixtures") is None
    else:
        first = case.events.index(("inventory", "EXEC-005"))
        assert case.events[first - 1 : first + 3] == [
            ("process", "EXEC-005"),
            ("inventory", "EXEC-005"),
            ("inventory", "EXEC-005"),
            ("process", "EXEC-006"),
        ]
        assert document["outputs"]["fixtures"]["native_ownership"] == case.sealed[0]
        assert all(i == case.sealed[0] for i in case.sealed) and calls[-1] == "EXEC-008"


@pytest.mark.parametrize("negative_node_transaction", [(2, True)], indirect=True)
@pytest.mark.parametrize("tmp_path", ["native-owned"], indirect=True)
def test_native_ownership_readonly_recheck_uses_real_files_receipts_and_sealed_roles(
    native_ownership_transaction, monkeypatch
) -> None:
    case = native_ownership_transaction
    case.settings["native_fault"] = "valid"
    evidence, directory = case.execute("late_materials", "V0")
    document = case.runtime._json(directory / "run.json")
    assert document["outputs"]["fixtures"]["native_ownership"] == case.sealed[0]
    _tamper_native_binary(
        next((directory / "checkout/.runtime/native-ownership").glob("*.exe")),
        b"changed executable with a self-consistent sidecar\n",
    )
    binding, bundle = case.runtime._binding(case.root, "TASK-0001")
    _p, manifests = case.runtime._load_prepared(
        case.root, "TASK-0001", document["prepared_sha256"], binding
    )
    context = case.runtime._context(
        case.root, "TASK-0001", directory.parent.name, binding, manifests
    )
    plan = parse_verification_plan(bundle, context, level="V0", tool_available=lambda _a: True)
    document["outputs"]["node_inventory"] = case.runtime._node_inventory(directory, "V0", plan)
    raw = case.runtime._canonical(document)
    (directory / "run.json").write_bytes(raw)
    evidence["node_binding"]["run"].update(size=len(raw), sha256=case.runtime._sha(raw))
    rebind_evidence(evidence)
    errors = observe_errors(monkeypatch, case.runtime)
    forbid_calls(
        monkeypatch,
        (case.runtime, "_process"),
        (case.runtime, "_write_new"),
        message="Read-only replay wrote",
    )
    before = case.runtime._inventory(directory)
    res = case.runtime.recheck_node_evidence(case.root, "TASK-0001", evidence)
    assert not res.passed and res.reason_codes and case.runtime._inventory(directory) == before
    assert any("fixture originals differ" in m for _c, m in errors)
