"""Unit tests for one-step init install, safe upgrade, layout detection, and staged uninstall."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import tempfile
from pathlib import Path

import pytest
import yaml

from aiflow import cli, initialization, initialization_manage
from aiflow.errors import AiflowError
from aiflow.resource_bundle import build_bundle
from tests.unit.initialization_helpers import PortableFilesystem, fixture_git, snapshot_tree
from tests.unit.test_node_v2_contract import node_documents

ROOT = Path(__file__).resolve().parents[2]


def _make_bundle(target: Path) -> Path:
    manifest, resources = build_bundle(ROOT)
    for rel, data in resources.items():
        (target / rel).parent.mkdir(parents=True, exist_ok=True)
        (target / rel).write_bytes(data)
    (target / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    return target


def _make_python_repo(
    repo: Path,
    *,
    pyproject_text: str | None = None,
    layout: str = "src",
    pkg_name: str = "demo_pkg",
    agents_content: bytes | None = None,
) -> Path:
    repo.mkdir(parents=True, exist_ok=True)
    fixture_git(repo, "init", "-b", "main")
    fixture_git(repo, "config", "user.name", "Tester")
    fixture_git(repo, "config", "user.email", "tester@example.invalid")
    pkg_dir = (
        repo / ("src" if layout == "src" else ("lib" if layout == "lib" else "")) / pkg_name
        if layout in {"src", "lib"}
        else repo / pkg_name
    )
    pkg_dir.mkdir(parents=True, exist_ok=True)
    (pkg_dir / "__init__.py").write_text("VALUE = 1\n", encoding="utf-8")
    (repo / "pyproject.toml").write_text(
        pyproject_text or f'[project]\nname = "{pkg_name.replace("_", "-")}"\nversion = "0.1.0"\n',
        encoding="utf-8",
    )
    if agents_content is not None:
        (repo / "AGENTS.md").write_bytes(agents_content)
    fixture_git(repo, "add", ".")
    fixture_git(repo, "commit", "-m", "initial commit")
    return repo


@pytest.fixture(scope="module")
def seed_bundle(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return _make_bundle(tmp_path_factory.mktemp("manage-bundle"))


@pytest.fixture(scope="module")
def seed_repo(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return _make_python_repo(tmp_path_factory.mktemp("manage-seed") / "repo")


@pytest.fixture
def repo(tmp_path: Path, seed_repo: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(initialization, "WindowsFilesystem", PortableFilesystem)
    target = tmp_path / "target-repo"
    shutil.copytree(seed_repo, target, copy_function=shutil.copyfile)
    return target


def _cbytes(v: object) -> bytes:
    return json.dumps(
        v, sort_keys=True, separators=(",", ":"), allow_nan=False, ensure_ascii=False
    ).encode("utf-8")


def _sha256(d: bytes) -> str:
    return hashlib.sha256(d).hexdigest()


def _rewrite_installed_state(
    target: Path,
    *,
    cli_version: str | None = None,
    bundle_version: str | None = None,
    drop_resource: str | None = None,
) -> None:
    sp, rp, cp = (
        target / ".ai/init-state.json",
        target / ".ai/policy-review.json",
        target / ".ai/init-complete.json",
    )
    state, rev = json.loads(sp.read_text("utf-8")), json.loads(rp.read_text("utf-8"))
    if cli_version:
        state["bundle"]["cli_version"] = cli_version
    if bundle_version:
        state["bundle"]["bundle_version"] = bundle_version
    objs, hashes = [], {}
    for row in state["objects"]:
        rel = row["path"]
        if rel == drop_resource:
            continue
        if rel.startswith((".ai/policy/", ".ai/schemas/", ".ai/templates/")):
            data = (target / rel).read_bytes()
            sha = _sha256(data)
            row, hashes[rel.removeprefix(".ai/")] = {**row, "size": len(data), "sha256": sha}, sha
        objs.append(row)
    state["objects"] = objs
    state["policy"]["files"] = [
        {"path": r["path"].removeprefix(".ai/"), "size": r["size"], "sha256": r["sha256"]}
        for r in objs
        if r["path"].startswith(".ai/policy/")
    ]
    rev["policies"] = [{"path": i["path"], "sha256": i["sha256"]} for i in state["policy"]["files"]]
    rb = _cbytes(rev)
    state["policy_review_sha256"] = _sha256(rb)
    sb = _cbytes(state)
    cb = _cbytes(
        {
            "schema_version": "1.0",
            "kind": "aiflow-init-complete",
            "repository_id": state["repository_id"],
            "preview_sha256": state["preview_sha256"],
            "state_sha256": _sha256(sb),
            "policy_review_sha256": _sha256(rb),
            "resources_sha256": _sha256(_cbytes(hashes)),
        }
    )
    rp.write_bytes(rb)
    sp.write_bytes(sb)
    cp.write_bytes(cb)


def _node_policy_dir(directory: Path, rev: int) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    for fn, doc in node_documents(rev).items():
        (directory / fn).write_text(
            yaml.safe_dump(doc, sort_keys=False), encoding="utf-8", newline="\n"
        )
    return directory


def test_detect_python_layout_priorities_and_edge_layouts(tmp_path: Path) -> None:
    r1 = _make_python_repo(tmp_path / "r1")
    assert initialization_manage.detect_python_layout(
        r1, cov_target="demo_pkg", sources=["src/demo_pkg", "src/demo_pkg"]
    ) == {"cov_target": "demo_pkg", "sources": ["src/demo_pkg"], "detection_source": "explicit"}
    assert initialization_manage.detect_python_layout(r1, sources=["src/demo_pkg"]) == {
        "cov_target": "src/demo_pkg",
        "sources": ["src/demo_pkg"],
        "detection_source": "explicit_sources",
    }
    assert initialization_manage.detect_python_layout(r1, cov_target="demo_pkg") == {
        "cov_target": "demo_pkg",
        "sources": ["src/demo_pkg"],
        "detection_source": "explicit_cov_target",
    }

    r_cov = _make_python_repo(
        tmp_path / "r_cov",
        pyproject_text=(
            '[project]\nname = "other"\nversion = "0.1.0"\n'
            '[tool.coverage.run]\nsource = ["demo_pkg"]\n'
        ),
    )
    assert initialization_manage.detect_python_layout(r_cov) == {
        "cov_target": "demo_pkg",
        "sources": ["src/demo_pkg"],
        "detection_source": "coverage_config",
    }

    r_lib = _make_python_repo(tmp_path / "r_lib", layout="lib", pkg_name="my_lib")
    assert initialization_manage.detect_python_layout(r_lib) == {
        "cov_target": "lib/my_lib",
        "sources": ["lib/my_lib"],
        "detection_source": "project_name",
    }

    r_src = _make_python_repo(
        tmp_path / "r_src",
        pyproject_text='[project]\nname = "unrelated"\nversion = "0.1.0"\n',
        pkg_name="actual_pkg",
    )
    for ign in ("unrelated.egg-info", "__pycache__", ".hidden"):
        (r_src / "src" / ign).mkdir()
    assert initialization_manage.detect_python_layout(r_src) == {
        "cov_target": "src/actual_pkg",
        "sources": ["src/actual_pkg"],
        "detection_source": "src_single_package",
    }

    r_nested = _make_python_repo(
        tmp_path / "nested",
        pyproject_text=(
            '[project]\nname = "nested"\nversion = "0.1.0"\n'
            '[tool.coverage.run]\nsource = ["src/nested_pkg"]\n'
        ),
        pkg_name="nested_pkg",
    )
    (r_nested / "src/nested_pkg/__init__.py").unlink()
    (r_nested / "src/nested_pkg/__pycache__").mkdir()
    (r_nested / "src/nested_pkg/sub").mkdir()
    (r_nested / "src/nested_pkg/sub/mod.py").write_text("X = 1\n", encoding="utf-8")
    assert initialization_manage.detect_python_layout(r_nested)["sources"] == ["src/nested_pkg"]
    (r_nested / "src/empty_dir").mkdir()
    (r_nested / "src/plain.txt").write_text("hi\n", encoding="utf-8")
    for bad_s in ("src/empty_dir", "src/plain.txt"):
        with pytest.raises(AiflowError) as es:
            initialization_manage.detect_python_layout(r_nested, sources=[bad_s])
        assert es.value.code == "INITIALIZATION_PYTHON_SOURCE_INVALID"

    r_up = _make_python_repo(
        tmp_path / "up",
        pyproject_text='[project]\nname = "DemoPkg"\nversion = "0.1.0"\n',
        layout="flat",
        pkg_name="DemoPkg",
    )
    assert initialization_manage.detect_python_layout(r_up)["detection_source"] == "project_name"
    assert (
        initialization_manage.detect_python_layout(r_up, cov_target="DemoPkg")["detection_source"]
        == "explicit_cov_target"
    )
    r_nt = _make_python_repo(
        tmp_path / "nt",
        pyproject_text='[project]\nname = "demo-pkg"\nversion = "0.1.0"\ntool = "not-table"\n',
    )
    assert initialization_manage.detect_python_layout(r_nt)["sources"] == ["src/demo_pkg"]


def test_detect_python_layout_error_and_ambiguity_cases(tmp_path: Path) -> None:
    r = _make_python_repo(tmp_path / "r")
    (r / "src/second_pkg").mkdir(parents=True)
    (r / "src/second_pkg/__init__.py").write_text("X = 2\n", encoding="utf-8")
    for kw, code in (
        ({"cov_target": "../escape"}, "INITIALIZATION_PYTHON_COV_TARGET_INVALID"),
        ({"sources": ["../escape"]}, "INITIALIZATION_PYTHON_SOURCE_INVALID"),
        ({"sources": ["src/missing"]}, "INITIALIZATION_PYTHON_SOURCE_INVALID"),
        ({"sources": ["src/demo_pkg", "src/second_pkg"]}, "INITIALIZATION_PYTHON_LAYOUT_AMBIGUOUS"),
        ({"cov_target": "nonexistent"}, "INITIALIZATION_PYTHON_LAYOUT_AMBIGUOUS"),
    ):
        with pytest.raises(AiflowError) as err:
            initialization_manage.detect_python_layout(r, **kw)
        assert err.value.code == code

    (r / "demo_pkg").mkdir()
    (r / "demo_pkg/__init__.py").write_text("D = 1\n", encoding="utf-8")
    with pytest.raises(AiflowError) as dup:
        initialization_manage.detect_python_layout(r, cov_target="demo_pkg")
    assert dup.value.code == "INITIALIZATION_PYTHON_LAYOUT_AMBIGUOUS" and dup.value.details[
        "candidates"
    ] == ["src/demo_pkg", "demo_pkg"]

    rm = _make_python_repo(
        tmp_path / "rm",
        pyproject_text=(
            '[project]\nname = "m"\nversion = "0.1"\n'
            '[tool.coverage.run]\nsource = ["pkg_a", "pkg_b"]\n'
        ),
        pkg_name="pkg_a",
    )
    (rm / "src/pkg_b").mkdir()
    (rm / "src/pkg_b/__init__.py").write_text("B = 1\n", encoding="utf-8")
    for toml_txt, code in (
        (
            '[project]\nname="m"\n[tool.coverage.run]\nsource=["pkg_a","pkg_b"]\n',
            "INITIALIZATION_PYTHON_LAYOUT_AMBIGUOUS",
        ),
        (
            '[project]\nname="m"\n[tool.coverage.run]\nsource=[123]\n',
            "INITIALIZATION_PYTHON_LAYOUT_AMBIGUOUS",
        ),
        (
            '[project]\nname="m"\n[tool.coverage.run]\nsource=["no_such"]\n',
            "INITIALIZATION_PYTHON_LAYOUT_AMBIGUOUS",
        ),
        ('[project]\nname="unrelated"\n', "INITIALIZATION_PYTHON_LAYOUT_AMBIGUOUS"),
        ("[invalid toml", "INITIALIZATION_TARGET_PROFILE_UNSUPPORTED"),
        ('project = "not-a-table"\n', "INITIALIZATION_TARGET_PROFILE_UNSUPPORTED"),
    ):
        (rm / "pyproject.toml").write_text(toml_txt, encoding="utf-8")
        with pytest.raises(AiflowError) as e:
            initialization_manage.detect_python_layout(rm)
        assert e.value.code == code
    (rm / "pyproject.toml").unlink()
    with pytest.raises(AiflowError) as em:
        initialization_manage.detect_python_layout(rm)
    assert em.value.code == "INITIALIZATION_TARGET_PROFILE_UNSUPPORTED"

    rh = _make_python_repo(
        tmp_path / "rh",
        pyproject_text='[project]\nname="other"\n[tool.coverage.run]\nsource=["src/my-pkg"]\n',
        pkg_name="my-pkg",
    )
    with pytest.raises(AiflowError) as eh:
        initialization_manage.detect_python_layout(rh)
    assert eh.value.code == "INITIALIZATION_PYTHON_LAYOUT_AMBIGUOUS"
    (rh / "pyproject.toml").write_text('[project]\nname="other"\n', encoding="utf-8")
    with pytest.raises(AiflowError) as eh2:
        initialization_manage.detect_python_layout(rh)
    assert eh2.value.code == "INITIALIZATION_PYTHON_LAYOUT_AMBIGUOUS"


def test_install_dry_run_full_crlf_agents_and_conflicts(
    repo: Path, tmp_path: Path, seed_bundle: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    before = snapshot_tree(repo)
    plan = initialization_manage.install_initialization(
        repo, bundle_root=seed_bundle, with_agents=True, with_ci=True, dry_run=True
    )
    assert snapshot_tree(repo) == before and plan["dry_run"] is True and plan["phase"] == "dry_run"
    assert plan["python_layout"]["sources"] == ["src/demo_pkg"] and plan["review_attestation"] == {
        "reviewer": "self-install",
        "self_generated": True,
        "independent_approval": False,
    }
    assert plan["managed_extras"] == [
        {"path": "AGENTS.md", "action": "create"},
        {"path": ".github/workflows/ai-flow-python-gate.yml", "action": "create"},
    ]

    inst = initialization_manage.install_initialization(
        repo, bundle_root=seed_bundle, reviewer="owner-local", with_agents=True, with_ci=True
    )
    assert inst["phase"] == "installed" and inst["review_attestation"]["reviewer"] == "owner-local"
    assert initialization.inspect_initialization(repo)["status"] == "complete"
    initialization.require_initialization_ready(repo)

    # Existing CRLF AGENTS.md round-trip & clean uninstall restoration
    orig_agents = b"# Existing Team Rules\r\n\r\n- Keep tests green.\r\n"
    t2 = _make_python_repo(tmp_path / "crlf-repo", agents_content=orig_agents)
    b2 = snapshot_tree(t2)
    i2 = initialization_manage.install_initialization(
        t2, bundle_root=seed_bundle, with_agents=True, with_ci=True
    )
    assert i2["managed_extras"] == [
        {"path": "AGENTS.md", "action": "appended"},
        {"path": ".github/workflows/ai-flow-python-gate.yml", "action": "created"},
    ]
    assert (t2 / "AGENTS.md").read_bytes().startswith(
        orig_agents
    ) and b"\r\n<!-- BEGIN AIFLOW:MANAGED-RULES v1 sha256=" in (t2 / "AGENTS.md").read_bytes()
    un2 = initialization_manage.uninstall_initialization(t2)
    assert (
        un2["status"] == "uninstalled"
        and un2["updated_files"] == ["AGENTS.md"]
        and (t2 / "AGENTS.md").read_bytes() == orig_agents
        and set(snapshot_tree(t2)) == set(b2)
    )

    # Explicit policy_dir skips layout detection; AGENTS edge variants & non-UTF8
    pdir = tmp_path / "custom-pol"
    initialization.render_python_policy(
        pdir, cov_target="demo_pkg", sources=["src/demo_pkg"], bundle_root=seed_bundle
    )
    t3 = _make_python_repo(tmp_path / "exp-pol")
    assert (
        initialization_manage.install_initialization(
            t3, bundle_root=seed_bundle, policy_directory=pdir
        )["python_layout"]
        is None
    )
    for idx, init_b in enumerate((b"", b"# No newline", b"# Two\n\n")):
        rv = _make_python_repo(tmp_path / f"ag-{idx}", agents_content=init_b)
        initialization_manage.install_initialization(rv, bundle_root=seed_bundle, with_agents=True)
        initialization_manage.uninstall_initialization(rv)
        assert (not (rv / "AGENTS.md").exists()) if init_b == b"" else (rv / "AGENTS.md").is_file()
    rmid = _make_python_repo(
        tmp_path / "ag-mid",
        agents_content=(
            "# Top\n\n" + initialization_manage.render_managed_agents_block() + "\n# Bottom\n"
        ).encode("utf-8"),
    )
    assert (initialization_manage.uninstall_initialization(rmid))["updated_files"] == ["AGENTS.md"]
    assert (rmid / "AGENTS.md").read_text("utf-8") == "# Top\n\n# Bottom\n"
    rbad = _make_python_repo(tmp_path / "ag-bad", agents_content=b"\xff\xfe")
    with pytest.raises(AiflowError) as e_utf:
        initialization_manage.install_initialization(
            rbad, bundle_root=seed_bundle, with_agents=True
        )
    assert e_utf.value.code == "INITIALIZATION_MANAGED_FILE_INVALID"

    # Conflicts & option rejections on fresh repo
    rf = _make_python_repo(tmp_path / "fresh")
    (rf / ".github/workflows").mkdir(parents=True)
    (rf / ".github/workflows/ai-flow-python-gate.yml").write_text(
        "name: custom\n", encoding="utf-8"
    )
    with pytest.raises(AiflowError) as e_ci:
        initialization_manage.install_initialization(rf, bundle_root=seed_bundle, with_ci=True)
    assert e_ci.value.code == "INITIALIZATION_MANAGED_FILE_CONFLICT" and not (rf / ".ai").exists()
    (rf / "AGENTS.md").write_text(
        initialization_manage.render_managed_agents_block(), encoding="utf-8"
    )
    with pytest.raises(AiflowError) as e_ag:
        initialization_manage.install_initialization(rf, bundle_root=seed_bundle, with_agents=True)
    assert e_ag.value.code == "INITIALIZATION_MANAGED_FILE_CONFLICT" and not (rf / ".ai").exists()
    for kw, code in (
        ({"reviewer": "bad:label"}, "INITIALIZATION_POLICY_REVIEW_INVALID"),
        ({"profile": "unknown-v1"}, "INITIALIZATION_PROFILE_UNSUPPORTED"),
        (
            {"profile": "agent-bridge-node@1", "with_ci": True},
            "INITIALIZATION_CI_PROFILE_UNSUPPORTED",
        ),
        (
            {"profile": "agent-bridge-node@1", "cov_target": "demo_pkg"},
            "INITIALIZATION_OPTIONS_CONFLICT",
        ),
        ({"profile": "agent-bridge-node@1"}, "INITIALIZATION_NODE_POLICY_REQUIRED"),
    ):
        with pytest.raises(AiflowError) as e_opt:
            initialization_manage.install_initialization(rf, bundle_root=seed_bundle, **kw)
        assert e_opt.value.code == code

    # Temp dir inside target repo rejected
    inside = rf / ".tmp_inside"
    inside.mkdir()
    rtmp = tempfile.TemporaryDirectory
    monkeypatch.setattr(
        initialization_manage.tempfile, "TemporaryDirectory", lambda *_a, **_k: rtmp(dir=inside)
    )
    with pytest.raises(AiflowError) as e_tmp:
        initialization_manage.install_initialization(rf, bundle_root=seed_bundle)
    assert e_tmp.value.code == "INITIALIZATION_TEMP_DIR_INSIDE_TARGET" and not (rf / ".ai").exists()


def test_uninstall_guards_history_unknown_modified_extras_and_failures(
    repo: Path, seed_bundle: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert initialization_manage.uninstall_initialization(repo)["status"] == "absent"
    (repo / ".ai").mkdir()
    (repo / ".ai/repository-id").write_text("legacy\n", encoding="utf-8")
    with pytest.raises(AiflowError) as e_un:
        initialization_manage.uninstall_initialization(repo, force=True, purge_history=True)
    assert e_un.value.code == "INITIALIZATION_UNMANAGED_INSTALLATION"
    with pytest.raises(AiflowError) as e_cf:
        initialization_manage.uninstall_initialization(repo, keep_history=True, purge_history=True)
    assert e_cf.value.code == "INITIALIZATION_OPTIONS_CONFLICT"
    shutil.rmtree(repo / ".ai")

    # Orthogonal history + modified + unknown + other CI workflow
    initialization_manage.install_initialization(
        repo, bundle_root=seed_bundle, with_agents=True, with_ci=True
    )
    tf = repo / ".ai/tasks/TASK-0001/events.jsonl"
    tf.parent.mkdir(parents=True)
    tf.write_text("{}\n", encoding="utf-8")
    (repo / ".ai/templates/spec.md").write_text("# edit\n", encoding="utf-8")
    (repo / ".ai/owner-note.txt").write_text("keep\n", encoding="utf-8")
    (repo / ".github/workflows/other.yml").write_text("name: o\n", encoding="utf-8")
    before = snapshot_tree(repo)
    dry = initialization_manage.uninstall_initialization(repo, dry_run=True)
    assert (
        dry["status"] == "blocked"
        and {i["code"] for i in dry["blocked_reasons"]}
        == {"history_present", "modified_managed_files", "unknown_ai_objects"}
        and snapshot_tree(repo) == before
    )
    for kw in ({}, {"keep_history": True}, {"force": True}):
        with pytest.raises(AiflowError) as eb:
            initialization_manage.uninstall_initialization(repo, **kw)
        assert eb.value.code == "INITIALIZATION_UNINSTALL_BLOCKED" and snapshot_tree(repo) == before
    kept = initialization_manage.uninstall_initialization(repo, keep_history=True, force=True)
    assert (
        kept["status"] == "uninstalled_history_preserved"
        and ".ai/tasks" in kept["preserved"]
        and ".ai/owner-note.txt" in kept["preserved"]
        and tf.is_file()
        and (repo / ".github/workflows/other.yml").is_file()
        and not (repo / ".ai/init-state.json").exists()
    )
    with pytest.raises(AiflowError) as e2:
        initialization_manage.uninstall_initialization(repo, purge_history=True, force=True)
    assert e2.value.code == "INITIALIZATION_UNMANAGED_INSTALLATION"

    # Purge history vs unknown object, unmanaged extras, corrupted markers, and tampered init-state
    r2 = _make_python_repo(tmp_path / "r2")
    monkeypatch.setattr(initialization, "WindowsFilesystem", PortableFilesystem)
    initialization_manage.install_initialization(
        r2, bundle_root=seed_bundle, with_agents=True, with_ci=True
    )
    (r2 / ".ai/mutations").mkdir()
    (r2 / ".ai/mutations/m.json").write_text("{}\n", encoding="utf-8")
    (r2 / ".ai/extra.txt").write_text("p\n", encoding="utf-8")
    with pytest.raises(AiflowError):
        initialization_manage.uninstall_initialization(r2, purge_history=True)
    purged = initialization_manage.uninstall_initialization(r2, purge_history=True, force=True)
    assert (
        purged["purged_history"] is True
        and not (r2 / ".ai/mutations").exists()
        and (r2 / ".ai/extra.txt").is_file()
    )
    shutil.rmtree(r2 / ".ai")

    initialization_manage.install_initialization(r2, bundle_root=seed_bundle)
    (r2 / "AGENTS.md").write_text("# User\n", encoding="utf-8")
    wf = r2 / ".github/workflows/ai-flow-python-gate.yml"
    wf.parent.mkdir(parents=True)
    wf.write_text("name: user\n", encoding="utf-8")
    u_res = initialization_manage.uninstall_initialization(r2, force=True)
    assert (
        "AGENTS.md" in u_res["preserved"]
        and ".github/workflows/ai-flow-python-gate.yml" in u_res["preserved"]
    )

    initialization_manage.install_initialization(r2, bundle_root=seed_bundle)
    (r2 / "AGENTS.md").write_text(
        "<!-- BEGIN AIFLOW:MANAGED-RULES v1 sha256=bad -->\nbroken\n", encoding="utf-8"
    )
    wf.write_text("# Managed by aiflow init install (corrupted)\nname: x\n", encoding="utf-8")
    with pytest.raises(AiflowError) as e_cor:
        initialization_manage.uninstall_initialization(r2, force=True)
    assert {i["code"] for i in e_cor.value.details["blocked_reasons"]} == {
        "agents_markers_corrupted",
        "ci_header_corrupted",
    }
    (r2 / "AGENTS.md").unlink()
    wf.write_bytes(b"\xff\xfe")
    assert (
        ".github/workflows/ai-flow-python-gate.yml"
        in initialization_manage.uninstall_initialization(r2, dry_run=True)["preserved"]
    )
    wf.write_text(
        f"# Managed by aiflow init install (template: external-python-ci-v1, sha256: {'0' * 64})",
        encoding="utf-8",
    )
    assert (
        initialization_manage.uninstall_initialization(r2, dry_run=True)["blocked_reasons"][0][
            "code"
        ]
        == "ci_header_corrupted"
    )
    wf.unlink()

    sp = r2 / ".ai/init-state.json"
    orig_st = json.loads(sp.read_text("utf-8"))
    for mut in (
        {**orig_st, "repository_id": "bad"},
        {**orig_st, "objects": ["bad"]},
        {**orig_st, "objects": []},
        json.dumps(orig_st, indent=2),
    ):
        sp.write_text(
            mut if isinstance(mut, str) else json.dumps(mut, sort_keys=True, separators=(",", ":")),
            encoding="utf-8",
        )
        assert (
            initialization_manage.uninstall_initialization(r2, dry_run=True)["status"] == "blocked"
        )
    sp.unlink()
    assert initialization_manage.uninstall_initialization(r2, dry_run=True)["status"] == "blocked"

    # Scan limit, hardlink preflight, retryable delete, race checks
    monkeypatch.setattr(initialization_manage, "MAX_PURGE_ENTRIES", 5)
    with pytest.raises(AiflowError) as e_lim:
        initialization_manage.uninstall_initialization(r2, dry_run=True)
    assert e_lim.value.code == "INITIALIZATION_INVENTORY_TOO_LARGE"
    monkeypatch.setattr(initialization_manage, "MAX_PURGE_ENTRIES", 50_000)

    r3 = _make_python_repo(tmp_path / "r3")
    initialization_manage.install_initialization(r3, bundle_root=seed_bundle, with_agents=True)
    out = r3 / "out.txt"
    out.write_text("hl\n", encoding="utf-8")
    td = r3 / ".ai/tasks/TASK-0001"
    td.mkdir(parents=True)
    os.link(out, td / "linked.txt")
    with pytest.raises(AiflowError) as e_hl:
        initialization_manage.uninstall_initialization(r3, purge_history=True)
    assert e_hl.value.code == "INITIALIZATION_PATH_TYPE"
    (td / "linked.txt").unlink()
    (td / "task.yaml").write_text("id: 1\n", encoding="utf-8")

    real_val = initialization_manage.validate_plain_path
    monkeypatch.setattr(
        initialization_manage,
        "validate_plain_path",
        lambda p, *, directory=None: (
            (_ for _ in ()).throw(AiflowError("link", code="INITIALIZATION_PATH_LINK"))
            if p.name == "task.yaml"
            else real_val(p, directory=directory)
        ),
    )
    with pytest.raises(AiflowError) as e_tl:
        initialization_manage.uninstall_initialization(r3, purge_history=True)
    assert e_tl.value.code == "INITIALIZATION_PATH_LINK"
    monkeypatch.setattr(initialization_manage, "validate_plain_path", real_val)

    real_su = initialization_manage._safe_unlink
    monkeypatch.setattr(
        initialization_manage,
        "_safe_unlink",
        lambda rt, rel: (
            (real_su(rt, rel), (rt / "AGENTS.md").write_text("# conc\n", encoding="utf-8"))
            if rel == ".ai/init-state.json"
            else real_su(rt, rel)
        ),
    )
    with pytest.raises(AiflowError) as e_rc:
        initialization_manage.uninstall_initialization(r3, purge_history=True)
    assert e_rc.value.code == "INITIALIZATION_READ_CHANGED"
    monkeypatch.setattr(initialization_manage, "_safe_unlink", real_su)

    r4 = _make_python_repo(tmp_path / "r4")
    initialization_manage.install_initialization(r4, bundle_root=seed_bundle)
    real_unlink = os.unlink
    monkeypatch.setattr(
        initialization_manage.os,
        "unlink",
        lambda p: (
            (_ for _ in ()).throw(OSError("e"))
            if Path(p).name == "routing.yaml"
            else real_unlink(p)
        ),
    )
    with pytest.raises(AiflowError) as e_df:
        initialization_manage.uninstall_initialization(r4)
    assert (
        e_df.value.code == "INITIALIZATION_DELETE_FAILED"
        and (r4 / ".ai/init-state.json").is_file()
        and not (r4 / ".ai/repository-id").exists()
    )
    monkeypatch.setattr(initialization_manage.os, "unlink", real_unlink)
    assert (
        initialization_manage.uninstall_initialization(r4)["status"] == "uninstalled"
        and not (r4 / ".ai").exists()
    )

    (r4 / "AGENTS.md").write_text("# owner\n", encoding="utf-8")
    real_apply = initialization_manage.apply_initialization
    monkeypatch.setattr(
        initialization_manage,
        "apply_initialization",
        lambda *a, **k: (
            real_apply(*a, **k),
            (r4 / "AGENTS.md").write_text("# edit\n", encoding="utf-8"),
        )[0],
    )
    with pytest.raises(AiflowError) as e_ia:
        initialization_manage.install_initialization(r4, bundle_root=seed_bundle, with_agents=True)
    assert e_ia.value.code == "INITIALIZATION_READ_CHANGED"
    monkeypatch.setattr(initialization_manage, "apply_initialization", real_apply)

    monkeypatch.setattr(
        initialization_manage.os, "mkdir", lambda _p: (_ for _ in ()).throw(OSError("full"))
    )
    with pytest.raises(AiflowError) as e_mk:
        initialization_manage._apply_managed_ci(r4)
    assert e_mk.value.code == "INITIALIZATION_WRITE_FAILED"


def test_cli_install_uninstall_and_upgrade_dispatch(
    repo: Path, seed_bundle: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert (
        cli.main(
            [
                "init",
                "install",
                "--target",
                str(repo),
                "--bundle-root",
                str(seed_bundle),
                "--with-agents",
                "--with-ci",
                "--dry-run",
            ]
        )
        == 0
    )
    assert json.loads(capsys.readouterr().out)["dry_run"] is True
    assert (
        cli.main(
            [
                "init",
                "install",
                "--target",
                str(repo),
                "--bundle-root",
                str(seed_bundle),
                "--with-agents",
                "--with-ci",
            ]
        )
        == 0
    )
    assert json.loads(capsys.readouterr().out)["phase"] == "installed"

    with pytest.raises(SystemExit) as bad:
        cli.main(["init", "uninstall", "--target", str(repo), "--keep-history", "--purge-history"])
    assert bad.value.code == 2
    capsys.readouterr()
    assert cli.main(["init", "uninstall", "--target", str(repo)]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "uninstalled"

    initialization_manage.install_initialization(repo, bundle_root=seed_bundle, with_agents=True)
    (repo / ".ai/templates/spec.md").write_text("# Older\n", encoding="utf-8")
    _rewrite_installed_state(repo, cli_version="0.3.3")
    assert (
        cli.main(
            [
                "init",
                "upgrade",
                "--target",
                str(repo),
                "--bundle-root",
                str(seed_bundle),
                "--dry-run",
            ]
        )
        == 0
    )
    assert json.loads(capsys.readouterr().out)["status"] == "ready"
    assert (
        cli.main(["init", "upgrade", "--target", str(repo), "--bundle-root", str(seed_bundle)]) == 0
    )
    assert json.loads(capsys.readouterr().out)["status"] == "upgraded"
    assert (
        cli.main(["init", "upgrade", "--target", str(repo), "--bundle-root", str(seed_bundle)]) == 0
    )
    assert json.loads(capsys.readouterr().out)["status"] == "up_to_date"
    (repo / ".ai/templates/spec.md").write_text("# Local Edit\n", encoding="utf-8")
    assert (
        cli.main(["init", "upgrade", "--target", str(repo), "--bundle-root", str(seed_bundle)]) == 1
    )
    assert "UPGRADE_BLOCKED" in capsys.readouterr().err
    assert (
        cli.main(
            ["init", "upgrade", "--target", str(repo), "--bundle-root", str(seed_bundle), "--force"]
        )
        == 0
    )
    assert json.loads(capsys.readouterr().out)["force"] is True


@pytest.mark.contract
def test_external_python_ci_example_matches_managed_template_body() -> None:
    lines = (
        (ROOT / "examples/adoption/external-python-ci.yml")
        .read_bytes()
        .decode("utf-8")
        .replace("\r\n", "\n")
        .splitlines(keepends=True)
    )
    body_start = next(
        i for i, line in enumerate(lines) if not line.startswith("#") and line.strip() != ""
    )
    example_body = "".join(lines[body_start:])
    assert body_start > 0 and example_body == initialization_manage.EXTERNAL_PYTHON_CI_BODY
    header, rendered_body = (
        initialization_manage.render_managed_ci_workflow().decode("utf-8").split("\n", 1)
    )
    assert (
        header.startswith("# Managed by aiflow init install (template: external-python-ci-v1,")
        and rendered_body == example_body
    )
    parsed = yaml.safe_load(example_body)
    assert parsed["name"] == "ai-flow-python-gate" and "ai-flow-gate" in parsed["jobs"]


def test_upgrade_rejects_missing_unmanaged_partial_corrupted_and_invalid_options(
    repo: Path, seed_bundle: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    before = snapshot_tree(repo)
    with pytest.raises(AiflowError) as e_ni:
        initialization_manage.upgrade_initialization(repo, bundle_root=seed_bundle)
    assert e_ni.value.code == "INITIALIZATION_NOT_INSTALLED" and snapshot_tree(repo) == before

    for sub in ("policy", "schemas", "templates"):
        (repo / ".ai" / sub).mkdir(parents=True)
    (repo / ".ai/repository-id").write_text("legacy\n", encoding="utf-8")
    expected_self = {"INITIALIZATION_UNMANAGED_INSTALLATION", "INIT_GIT_CONFIG_UNSUPPORTED"}
    if (ROOT / ".git").is_file():
        expected_self.add("INIT_LINKED_WORKTREE_UNSUPPORTED")
    for kw in ({"dry_run": True}, {"force": True}):
        with pytest.raises(AiflowError) as eu:
            initialization_manage.upgrade_initialization(repo, bundle_root=seed_bundle, **kw)
        assert eu.value.code == "INITIALIZATION_UNMANAGED_INSTALLATION"
        with pytest.raises(AiflowError) as eself:
            initialization_manage.upgrade_initialization(ROOT, bundle_root=seed_bundle, **kw)
        assert eself.value.code in expected_self
    shutil.rmtree(repo / ".ai")

    for kw, code in (
        ({"reviewer": "bad:rev"}, "INITIALIZATION_POLICY_REVIEW_INVALID"),
        ({"profile": "unknown-v1"}, "INITIALIZATION_PROFILE_UNSUPPORTED"),
        (
            {"policy_directory": seed_bundle / "policy", "cov_target": "demo_pkg"},
            "INITIALIZATION_OPTIONS_CONFLICT",
        ),
    ):
        with pytest.raises(AiflowError) as eo:
            initialization_manage.upgrade_initialization(repo, bundle_root=seed_bundle, **kw)
        assert eo.value.code == code

    initialization_manage.install_initialization(repo, bundle_root=seed_bundle)
    orig_id = (repo / ".ai/repository-id").read_text("utf-8").strip()
    with pytest.raises(AiflowError) as emm:
        initialization_manage.upgrade_initialization(
            repo,
            bundle_root=seed_bundle,
            profile="agent-bridge-node@1",
            policy_directory=seed_bundle / "policy",
        )
    assert emm.value.code == "INITIALIZATION_PROFILE_MISMATCH"

    pend = repo / ".ai/.repository-id.pending"
    pend.write_text(orig_id + "\n", encoding="utf-8")
    with pytest.raises(AiflowError) as ep:
        initialization_manage.upgrade_initialization(repo, bundle_root=seed_bundle, force=True)
    assert ep.value.code == "INITIALIZATION_INSTALLATION_INCOMPLETE"
    pend.unlink()

    for rel, code in (
        (".ai/init-complete.json", "INITIALIZATION_INSTALLATION_INCOMPLETE"),
        (".ai/templates/spec.md", "INITIALIZATION_INSTALLATION_INCOMPLETE"),
    ):
        p = repo / rel
        saved = p.read_bytes()
        p.unlink()
        with pytest.raises(AiflowError) as em:
            initialization_manage.upgrade_initialization(repo, bundle_root=seed_bundle, force=True)
        assert em.value.code == code
        p.write_bytes(saved)

    idp = repo / ".ai/repository-id"
    sid = idp.read_bytes()
    idp.write_text("00000000-0000-4000-8000-000000000000\n", encoding="utf-8")
    with pytest.raises(AiflowError) as eid:
        initialization_manage.upgrade_initialization(repo, bundle_root=seed_bundle, force=True)
    assert eid.value.code == "INITIALIZATION_IDENTITY_INVALID"
    idp.write_bytes(sid)

    cp = repo / ".ai/init-complete.json"
    sc = cp.read_bytes()
    for bad in (
        b"{corrupt",
        _cbytes({**json.loads(sc), "repository_id": "00000000-0000-4000-8000-000000000000"}),
    ):
        cp.write_bytes(bad)
        with pytest.raises(AiflowError) as ec:
            initialization_manage.upgrade_initialization(repo, bundle_root=seed_bundle, force=True)
        assert ec.value.code == "INITIALIZATION_INSTALLATION_STATE_INVALID"
    cp.write_bytes(sc)

    sp = repo / ".ai/init-state.json"
    ss = sp.read_bytes()
    orig_st = json.loads(ss)
    sp.write_text("{corrupt", encoding="utf-8")
    with pytest.raises(AiflowError):
        initialization_manage.upgrade_initialization(repo, bundle_root=seed_bundle, force=True)
    for mut in (
        {**orig_st, "repository_id": "not-a-uuid"},
        {**orig_st, "repository_id": "00000000-0000-1000-8000-000000000000"},
        {**orig_st, "bundle": {"cli_version": ""}},
        {**orig_st, "policy": {"policy_version": ""}},
        {**orig_st, "objects": ["bad"]},
        {**orig_st, "objects": [{"path": "pyproject.toml", "type": "file"}]},
        {**orig_st, "objects": [{"path": ".ai", "type": "file"}]},
        {**orig_st, "objects": [{"path": ".ai/policy/routing.yaml", "type": "file"}]},
        {**orig_st, "objects": [{"path": ".ai/init-state.json", "type": "directory"}]},
        {**orig_st, "objects": []},
        {**orig_st, "policy": {**orig_st["policy"], "files": []}},
    ):
        sp.write_bytes(_cbytes(mut))
        with pytest.raises(AiflowError) as es:
            initialization_manage.upgrade_initialization(repo, bundle_root=seed_bundle, force=True)
        assert es.value.code == "INITIALIZATION_INSTALLATION_STATE_INVALID"
    sp.write_bytes(ss)

    inside = repo / ".tmp_up"
    inside.mkdir()
    rtmp = tempfile.TemporaryDirectory
    monkeypatch.setattr(
        initialization_manage.tempfile, "TemporaryDirectory", lambda *_a, **_k: rtmp(dir=inside)
    )
    with pytest.raises(AiflowError) as etmp:
        initialization_manage.upgrade_initialization(repo, bundle_root=seed_bundle)
    assert etmp.value.code == "INITIALIZATION_TEMP_DIR_INSIDE_TARGET"


def test_upgrade_idempotent_preservation_deltas_modifications_preflight_and_node(
    repo: Path, seed_bundle: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    inst = initialization_manage.install_initialization(
        repo, bundle_root=seed_bundle, with_agents=True, with_ci=True
    )
    orig_uuid = inst["repository_id"]
    tf = repo / ".ai/tasks/TASK-0001/task.yaml"
    tf.parent.mkdir(parents=True)
    tf.write_text("task_id: TASK-0001\n", encoding="utf-8")
    mf = repo / ".ai/mutations/MUT-0001/meta.json"
    mf.parent.mkdir(parents=True)
    mf.write_text('{"id":"MUT-0001"}\n', encoding="utf-8")
    uf = repo / ".ai/custom-note.txt"
    uf.write_text("keep me\n", encoding="utf-8")
    ud = repo / ".ai/custom_dir"
    ud.mkdir()
    (ud / "data.txt").write_text("preserve\n", encoding="utf-8")

    b_cur = snapshot_tree(repo)
    for dry in (True, False):
        up = initialization_manage.upgrade_initialization(
            repo, bundle_root=seed_bundle, dry_run=dry
        )
        assert (
            up["status"] == "up_to_date"
            and up["dry_run"] is dry
            and up["repository_id"] == orig_uuid
            and snapshot_tree(repo) == b_cur
        )
        assert {
            ".ai/repository-id",
            ".ai/tasks",
            ".ai/mutations",
            ".ai/custom-note.txt",
            ".ai/custom_dir",
        }.issubset(up["preserved"])

    # Older install with CRLF AGENTS header/footer and CRLF CI
    (repo / ".ai/templates/spec.md").write_text("# Old Spec\n", encoding="utf-8")
    _rewrite_installed_state(repo, cli_version="0.3.3", bundle_version="0.9.0")
    old_ag_sha = _sha256(b"## Old AI Flow Rules\n- Old bullet.\n")
    (repo / "AGENTS.md").write_bytes(
        (
            "# Owner Header\r\n\r\n"
            f"<!-- BEGIN AIFLOW:MANAGED-RULES v1 sha256={old_ag_sha} -->\r\n"
            "## Old AI Flow Rules\r\n- Old bullet.\r\n"
            "<!-- END AIFLOW:MANAGED-RULES -->\r\n\r\n# Owner Footer\r\n"
        ).encode("utf-8")
    )
    old_ci_sha = _sha256(b"name: ai-flow-python-gate\njobs: {}\n")
    (repo / ".github/workflows/ai-flow-python-gate.yml").write_bytes(
        (
            "# Managed by aiflow init install "
            f"(template: external-python-ci-v1, sha256: {old_ci_sha})\r\n"
            "name: ai-flow-python-gate\r\njobs: {}\r\n"
        ).encode("utf-8")
    )

    plan = initialization_manage.upgrade_initialization(repo, bundle_root=seed_bundle, dry_run=True)
    assert plan["status"] == "ready" and set(plan["updated_files"]) == {
        ".ai/init-complete.json",
        ".ai/init-state.json",
        ".ai/policy-review.json",
        ".ai/templates/spec.md",
        "AGENTS.md",
        ".github/workflows/ai-flow-python-gate.yml",
    }
    up = initialization_manage.upgrade_initialization(repo, bundle_root=seed_bundle)
    assert (
        up["status"] == "upgraded"
        and up["updated_files"] == plan["updated_files"]
        and (repo / ".ai/repository-id").read_text("utf-8") == orig_uuid + "\n"
    )
    assert (
        (repo / "AGENTS.md")
        .read_bytes()
        .startswith(b"# Owner Header\r\n\r\n<!-- BEGIN AIFLOW:MANAGED-RULES v1 ")
    )
    assert (
        (repo / "AGENTS.md")
        .read_bytes()
        .endswith(b"<!-- END AIFLOW:MANAGED-RULES -->\r\n\r\n# Owner Footer\r\n")
    )
    assert (
        repo / ".github/workflows/ai-flow-python-gate.yml"
    ).read_bytes() == initialization_manage.render_managed_ci_workflow()
    assert (
        initialization_manage.upgrade_initialization(repo, bundle_root=seed_bundle)["status"]
        == "up_to_date"
    )
    uf.unlink()
    shutil.rmtree(ud)
    assert initialization.inspect_initialization(repo)["status"] == "complete"

    # Extras-only update skips .ai/ metadata churn; unmanaged extras preserved
    r_ext = _make_python_repo(tmp_path / "r-ext")
    initialization_manage.install_initialization(r_ext, bundle_root=seed_bundle)
    (r_ext / "AGENTS.md").write_text("# Custom\n", encoding="utf-8")
    ci2 = r_ext / ".github/workflows/ai-flow-python-gate.yml"
    ci2.parent.mkdir(parents=True)
    ci2.write_text("name: c\n", encoding="utf-8")
    assert (
        initialization_manage.upgrade_initialization(r_ext, bundle_root=seed_bundle)["status"]
        == "up_to_date"
    )
    old_b = "## Legacy\n"
    (r_ext / "AGENTS.md").write_text(
        f"<!-- BEGIN AIFLOW:MANAGED-RULES v1 sha256={_sha256(old_b.encode())} -->\n"
        f"{old_b}<!-- END AIFLOW:MANAGED-RULES -->\n",
        encoding="utf-8",
    )
    meta_b = {
        r: (r_ext / r).read_bytes()
        for r in (".ai/init-state.json", ".ai/policy-review.json", ".ai/init-complete.json")
    }
    assert initialization_manage.upgrade_initialization(r_ext, bundle_root=seed_bundle)[
        "updated_files"
    ] == ["AGENTS.md"]
    assert all((r_ext / r).read_bytes() == b for r, b in meta_b.items())

    # Subset older install + colliding unknown + local mods + --force + corrupted markers
    tgt_sch = ".ai/schemas/observation.schema.json"
    sp_sch = r_ext / tgt_sch
    exp_sch = sp_sch.read_bytes()
    sp_sch.unlink()
    _rewrite_installed_state(r_ext, cli_version="0.3.3", drop_resource=tgt_sch)
    sp_sch.write_text('{"owner":"c"}\n', encoding="utf-8")
    with pytest.raises(AiflowError) as ec:
        initialization_manage.upgrade_initialization(r_ext, bundle_root=seed_bundle, force=True)
    assert ec.value.code == "INITIALIZATION_UPGRADE_BLOCKED"
    sp_sch.unlink()
    u_add = initialization_manage.upgrade_initialization(r_ext, bundle_root=seed_bundle)
    assert u_add["added_files"] == [tgt_sch] and sp_sch.read_bytes() == exp_sch

    r_mod = _make_python_repo(tmp_path / "r-mod")
    initialization_manage.install_initialization(
        r_mod, bundle_root=seed_bundle, with_agents=True, with_ci=True
    )
    (r_mod / ".ai/policy/hard-rules.yaml").write_text(
        (r_mod / ".ai/policy/hard-rules.yaml").read_text("utf-8") + "# l\n", encoding="utf-8"
    )
    (r_mod / ".ai/init-state.json").write_text(
        json.dumps(json.loads((r_mod / ".ai/init-state.json").read_text("utf-8")), indent=2),
        encoding="utf-8",
    )
    rv_obj = json.loads((r_mod / ".ai/policy-review.json").read_text("utf-8")) | {"reviewer": "ed"}
    (r_mod / ".ai/policy-review.json").write_bytes(_cbytes(rv_obj))
    (r_mod / ".ai/init-complete.json").write_text(
        json.dumps(json.loads((r_mod / ".ai/init-complete.json").read_text("utf-8")), indent=2),
        encoding="utf-8",
    )
    (r_mod / "AGENTS.md").write_text(
        (r_mod / "AGENTS.md").read_text("utf-8").replace("AI Flow Governance", "Local"),
        encoding="utf-8",
    )
    (r_mod / ".github/workflows/ai-flow-python-gate.yml").write_text(
        (r_mod / ".github/workflows/ai-flow-python-gate.yml").read_text("utf-8") + "# t\n",
        encoding="utf-8",
    )
    with pytest.raises(AiflowError) as emod:
        initialization_manage.upgrade_initialization(r_mod, bundle_root=seed_bundle)
    assert emod.value.code == "INITIALIZATION_UPGRADE_BLOCKED"
    assert (
        initialization_manage.upgrade_initialization(r_mod, bundle_root=seed_bundle, force=True)[
            "status"
        ]
        == "upgraded"
    )
    (r_mod / "AGENTS.md").write_text(
        "<!-- BEGIN AIFLOW:MANAGED-RULES v1 sha256=bad -->\nb\n", encoding="utf-8"
    )
    (r_mod / ".github/workflows/ai-flow-python-gate.yml").write_text(
        "# Managed by aiflow init install (bad)\n", encoding="utf-8"
    )
    with pytest.raises(AiflowError):
        initialization_manage.upgrade_initialization(r_mod, bundle_root=seed_bundle, force=True)

    # Preflight link/case/type/scan limits/concurrent race
    r_pre = _make_python_repo(tmp_path / "r-pre")
    initialization_manage.install_initialization(r_pre, bundle_root=seed_bundle, with_agents=True)
    (r_pre / ".ai/templates/spec.md").write_text("# Old\n", encoding="utf-8")
    _rewrite_installed_state(r_pre, cli_version="0.3.3")
    out2 = r_pre / "out.txt"
    out2.write_text("h\n", encoding="utf-8")
    os.link(out2, r_pre / ".ai/hl.txt")
    with pytest.raises(AiflowError) as ehl:
        initialization_manage.upgrade_initialization(r_pre, bundle_root=seed_bundle, force=True)
    assert ehl.value.code == "INITIALIZATION_PATH_TYPE"
    (r_pre / ".ai/hl.txt").unlink()
    (r_pre / ".ai/TASKS").mkdir()
    with pytest.raises(AiflowError) as ecs:
        initialization_manage.upgrade_initialization(r_pre, bundle_root=seed_bundle)
    assert ecs.value.code == "INITIALIZATION_INSTALLATION_CASE_CONFLICT"
    (r_pre / ".ai/TASKS").rmdir()

    sp_p = r_pre / ".ai/templates/spec.md"
    sp_b = sp_p.read_bytes()
    sp_p.unlink()
    sp_p.mkdir()
    with pytest.raises(AiflowError) as edf:
        initialization_manage.upgrade_initialization(r_pre, bundle_root=seed_bundle, force=True)
    assert edf.value.code == "INITIALIZATION_PATH_TYPE"
    sp_p.rmdir()
    shutil.rmtree(r_pre / ".ai/templates")
    (r_pre / ".ai/templates").write_text("not dir\n", encoding="utf-8")
    with pytest.raises(AiflowError) as efd:
        initialization_manage.upgrade_initialization(r_pre, bundle_root=seed_bundle, force=True)
    assert efd.value.code == "INITIALIZATION_PATH_TYPE"
    (r_pre / ".ai/templates").unlink()
    (r_pre / ".ai/templates").mkdir()
    sp_p.write_bytes(sp_b)

    monkeypatch.setattr(initialization_manage, "MAX_PURGE_ENTRIES", 5)
    with pytest.raises(AiflowError) as esc:
        initialization_manage.upgrade_initialization(r_pre, bundle_root=seed_bundle, dry_run=True)
    assert esc.value.code == "INITIALIZATION_INVENTORY_TOO_LARGE"
    monkeypatch.setattr(initialization_manage, "MAX_PURGE_ENTRIES", 50_000)

    rv_fn = initialization_manage.validate_plain_path
    monkeypatch.setattr(
        initialization_manage,
        "validate_plain_path",
        lambda p, *, directory=None: (
            (_ for _ in ()).throw(AiflowError("l", code="INITIALIZATION_PATH_LINK"))
            if p.name == "routing.yaml"
            else rv_fn(p, directory=directory)
        ),
    )
    with pytest.raises(AiflowError) as erl:
        initialization_manage.upgrade_initialization(r_pre, bundle_root=seed_bundle, force=True)
    assert erl.value.code == "INITIALIZATION_PATH_LINK"

    calls_sp = {"n": 0}
    monkeypatch.setattr(
        initialization_manage,
        "validate_plain_path",
        lambda p, *, directory=None: (
            (_ for _ in ()).throw(AiflowError("l", code="INITIALIZATION_PATH_LINK"))
            if (
                p.name == "spec.md"
                and calls_sp.__setitem__("n", calls_sp["n"] + 1) is None
                and calls_sp["n"] == 2
            )
            else rv_fn(p, directory=directory)
        ),
    )
    with pytest.raises(AiflowError) as ear:
        initialization_manage._atomic_replace_file(sp_p, b"new\n")
    assert ear.value.code == "INITIALIZATION_PATH_LINK" and not list(
        (r_pre / ".ai/templates").glob(".aiflow-tmp-*")
    )
    monkeypatch.setattr(initialization_manage, "validate_plain_path", rv_fn)

    rr_fn = initialization_manage._atomic_replace_file
    monkeypatch.setattr(
        initialization_manage,
        "_atomic_replace_file",
        lambda p, d: (
            rr_fn(p, d),
            (r_pre / ".ai/policy-review.json").write_text('{"c":true}', encoding="utf-8")
            if p.name == "spec.md"
            else None,
        ),
    )
    with pytest.raises(AiflowError) as erch:
        initialization_manage.upgrade_initialization(r_pre, bundle_root=seed_bundle)
    assert erch.value.code == "INITIALIZATION_READ_CHANGED"
    monkeypatch.setattr(initialization_manage, "_atomic_replace_file", rr_fn)

    # Node profiles v1 -> v2 upgrade
    node_repo = tmp_path / "node-repo"
    node_repo.mkdir()
    fixture_git(node_repo, "init", "-b", "main")
    fixture_git(node_repo, "config", "user.name", "Tester")
    fixture_git(node_repo, "config", "user.email", "tester@example.invalid")
    (node_repo / "package.json").write_text(
        json.dumps(
            {
                "name": "demo-node",
                "version": "1.0.0",
                "scripts": {"check": "echo ok", "build": "echo ok", "test": "echo ok"},
            }
        )
        + "\n",
        encoding="utf-8",
    )
    fixture_git(node_repo, "add", ".")
    fixture_git(node_repo, "commit", "-m", "node")
    nv1, nv2 = _node_policy_dir(tmp_path / "nv1", 1), _node_policy_dir(tmp_path / "nv2", 2)
    n_inst = initialization_manage.install_initialization(
        node_repo, profile="agent-bridge-node@1", bundle_root=seed_bundle, policy_directory=nv1
    )
    for kw, code in (
        ({}, "INITIALIZATION_NODE_POLICY_REQUIRED"),
        ({"cov_target": "pkg"}, "INITIALIZATION_OPTIONS_CONFLICT"),
        (
            {"profile": "native-python-v1", "policy_directory": nv1},
            "INITIALIZATION_PROFILE_MISMATCH",
        ),
    ):
        with pytest.raises(AiflowError) as en:
            initialization_manage.upgrade_initialization(node_repo, bundle_root=seed_bundle, **kw)
        assert en.value.code == code
    ci_n = node_repo / ".github/workflows/ai-flow-python-gate.yml"
    ci_n.parent.mkdir(parents=True)
    ci_n.write_bytes(initialization_manage.render_managed_ci_workflow())
    same = initialization_manage.upgrade_initialization(
        node_repo, bundle_root=seed_bundle, policy_directory=nv1
    )
    assert (
        same["status"] == "up_to_date"
        and ".github/workflows/ai-flow-python-gate.yml" in same["preserved"]
    )
    upn = initialization_manage.upgrade_initialization(
        node_repo, profile="agent-bridge-node@2", bundle_root=seed_bundle, policy_directory=nv2
    )
    assert (
        upn["status"] == "upgraded"
        and upn["profile"] == "agent-bridge-node@2"
        and upn["policy_version"] == "3.2.0"
        and upn["repository_id"] == n_inst["repository_id"]
    )
    assert initialization.inspect_initialization(node_repo)["status"] == "complete"
