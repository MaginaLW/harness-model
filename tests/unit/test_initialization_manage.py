"""Unit tests for one-step init install, safe upgrade, layout detection, and staged uninstall."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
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
_im = initialization_manage


def _wt(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _err(fn: object, *a: object, **kw: object) -> str:
    with pytest.raises(AiflowError) as e:
        fn(*a, **kw)  # type: ignore[operator]
    return e.value.code


def _err_exc(fn: object, *a: object, **kw: object) -> AiflowError:
    with pytest.raises(AiflowError) as e:
        fn(*a, **kw)  # type: ignore[operator]
    return e.value


def _init_git(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    fixture_git(repo, "init", "-b", "main")
    fixture_git(repo, "config", "user.name", "Tester")
    fixture_git(repo, "config", "user.email", "tester@example.invalid")


def _make_bundle(target: Path) -> Path:
    manifest, resources = build_bundle(ROOT)
    for rel, data in resources.items():
        (target / rel).parent.mkdir(parents=True, exist_ok=True)
        (target / rel).write_bytes(data)
    _wt(target / "manifest.json", json.dumps(manifest))
    return target


def _make_python_repo(
    repo: Path,
    *,
    pyproject_text: str | None = None,
    layout: str = "src",
    pkg_name: str = "demo_pkg",
    agents_content: bytes | None = None,
) -> Path:
    _init_git(repo)
    base = repo / layout if layout in {"src", "lib"} else repo
    _wt(base / pkg_name / "__init__.py", "VALUE = 1\n")
    _wt(
        repo / "pyproject.toml",
        pyproject_text or f'[project]\nname = "{pkg_name.replace("_", "-")}"\nversion = "0.1.0"\n',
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


def test_detect_python_layout_priorities_and_error_cases(tmp_path: Path) -> None:
    def lay(cov: str, src: str, ds: str) -> dict[str, object]:
        return {"cov_target": cov, "sources": [src], "detection_source": ds}

    r1 = _make_python_repo(tmp_path / "r1")
    assert _im.detect_python_layout(
        r1, cov_target="demo_pkg", sources=["src/demo_pkg", "src/demo_pkg"]
    ) == lay("demo_pkg", "src/demo_pkg", "explicit")
    assert _im.detect_python_layout(r1, sources=["src/demo_pkg"]) == lay(
        "src/demo_pkg", "src/demo_pkg", "explicit_sources"
    )
    assert _im.detect_python_layout(r1, cov_target="demo_pkg") == lay(
        "demo_pkg", "src/demo_pkg", "explicit_cov_target"
    )

    cov_toml = (
        '[project]\nname="other"\nversion="0.1.0"\n[tool.coverage.run]\nsource=["demo_pkg"]\n'
    )
    assert _im.detect_python_layout(
        _make_python_repo(tmp_path / "r_cov", pyproject_text=cov_toml)
    ) == lay("demo_pkg", "src/demo_pkg", "coverage_config")
    assert _im.detect_python_layout(
        _make_python_repo(tmp_path / "r_lib", layout="lib", pkg_name="my_lib")
    ) == lay("lib/my_lib", "lib/my_lib", "project_name")

    r_src = _make_python_repo(
        tmp_path / "r_src",
        pyproject_text='[project]\nname="unrelated"\nversion="0.1.0"\n',
        pkg_name="actual_pkg",
    )
    for ign in ("unrelated.egg-info", "__pycache__", ".hidden"):
        (r_src / "src" / ign).mkdir()
    assert _im.detect_python_layout(r_src) == lay(
        "src/actual_pkg", "src/actual_pkg", "src_single_package"
    )

    r_n = _make_python_repo(
        tmp_path / "nested",
        pkg_name="nested_pkg",
        pyproject_text='[project]\nname="nested"\n[tool.coverage.run]\nsource=["src/nested_pkg"]\n',
    )
    (r_n / "src/nested_pkg/__init__.py").unlink()
    _wt(r_n / "src/nested_pkg/sub/mod.py", "X = 1\n")
    assert _im.detect_python_layout(r_n)["sources"] == ["src/nested_pkg"]
    (r_n / "src/empty_dir").mkdir()
    assert (
        _err(_im.detect_python_layout, r_n, sources=["src/empty_dir"])
        == "INITIALIZATION_PYTHON_SOURCE_INVALID"
    )

    r_up = _make_python_repo(
        tmp_path / "up",
        pyproject_text='[project]\nname="DemoPkg"\n',
        layout="flat",
        pkg_name="DemoPkg",
    )
    assert _im.detect_python_layout(r_up)["detection_source"] == "project_name"
    r_nt = _make_python_repo(
        tmp_path / "nt", pyproject_text='[project]\nname="demo-pkg"\ntool="not-table"\n'
    )
    assert _im.detect_python_layout(r_nt)["sources"] == ["src/demo_pkg"]

    _wt(r1 / "src/second_pkg/__init__.py", "X = 2\n")
    for kw, code in (
        ({"cov_target": "../escape"}, "INITIALIZATION_PYTHON_COV_TARGET_INVALID"),
        ({"sources": ["../escape"]}, "INITIALIZATION_PYTHON_SOURCE_INVALID"),
        ({"sources": ["src/missing"]}, "INITIALIZATION_PYTHON_SOURCE_INVALID"),
        ({"sources": ["src/demo_pkg", "src/second_pkg"]}, "INITIALIZATION_PYTHON_LAYOUT_AMBIGUOUS"),
        ({"cov_target": "nonexistent"}, "INITIALIZATION_PYTHON_LAYOUT_AMBIGUOUS"),
    ):
        assert _err(_im.detect_python_layout, r1, **kw) == code
    _wt(r1 / "demo_pkg/__init__.py", "D = 1\n")
    assert _err_exc(_im.detect_python_layout, r1, cov_target="demo_pkg").details["candidates"] == [
        "src/demo_pkg",
        "demo_pkg",
    ]

    rm = _make_python_repo(
        tmp_path / "rm",
        pyproject_text='[project]\nname="m"\n[tool.coverage.run]\nsource=["pkg_a","pkg_b"]\n',
        pkg_name="pkg_a",
    )
    _wt(rm / "src/pkg_b/__init__.py", "B = 1\n")
    for txt, code in (
        (
            '[project]\nname="m"\n[tool.coverage.run]\nsource=["pkg_a","pkg_b"]\n',
            "INITIALIZATION_PYTHON_LAYOUT_AMBIGUOUS",
        ),
        (
            '[project]\nname="m"\n[tool.coverage.run]\nsource=[123]\n',
            "INITIALIZATION_PYTHON_LAYOUT_AMBIGUOUS",
        ),
        ('[project]\nname="unrelated"\n', "INITIALIZATION_PYTHON_LAYOUT_AMBIGUOUS"),
        ("[invalid toml", "INITIALIZATION_TARGET_PROFILE_UNSUPPORTED"),
        ('project = "not-a-table"\n', "INITIALIZATION_TARGET_PROFILE_UNSUPPORTED"),
    ):
        (rm / "pyproject.toml").write_text(txt, encoding="utf-8")
        assert _err(_im.detect_python_layout, rm) == code
    (rm / "pyproject.toml").unlink()
    assert _err(_im.detect_python_layout, rm) == "INITIALIZATION_TARGET_PROFILE_UNSUPPORTED"


def test_install_dry_run_full_crlf_agents_and_conflicts(
    repo: Path, tmp_path: Path, seed_bundle: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    before = snapshot_tree(repo)
    plan = _im.install_initialization(
        repo, bundle_root=seed_bundle, with_agents=True, with_ci=True, dry_run=True
    )
    assert snapshot_tree(repo) == before and plan["dry_run"] is True and plan["phase"] == "dry_run"
    assert plan["review_attestation"] == {
        "reviewer": "self-install",
        "self_generated": True,
        "independent_approval": False,
    }
    assert plan["managed_extras"] == [
        {"path": "AGENTS.md", "action": "create"},
        {"path": ".github/workflows/ai-flow-python-gate.yml", "action": "create"},
    ]

    inst = _im.install_initialization(
        repo, bundle_root=seed_bundle, reviewer="owner-local", with_agents=True, with_ci=True
    )
    assert inst["phase"] == "installed" and inst["review_attestation"]["reviewer"] == "owner-local"
    assert initialization.inspect_initialization(repo)["status"] == "complete"
    initialization.require_initialization_ready(repo)

    orig_agents = b"# Existing Team Rules\r\n\r\n- Keep tests green.\r\n"
    t2 = _make_python_repo(tmp_path / "crlf-repo", agents_content=orig_agents)
    b2 = snapshot_tree(t2)
    i2 = _im.install_initialization(t2, bundle_root=seed_bundle, with_agents=True, with_ci=True)
    assert i2["managed_extras"] == [
        {"path": "AGENTS.md", "action": "appended"},
        {"path": ".github/workflows/ai-flow-python-gate.yml", "action": "created"},
    ]
    assert (t2 / "AGENTS.md").read_bytes().startswith(
        orig_agents
    ) and b"\r\n<!-- BEGIN AIFLOW:MANAGED-RULES v1 sha256=" in (t2 / "AGENTS.md").read_bytes()
    un2 = _im.uninstall_initialization(t2)
    assert (
        un2["status"] == "uninstalled"
        and un2["updated_files"] == ["AGENTS.md"]
        and (t2 / "AGENTS.md").read_bytes() == orig_agents
        and set(snapshot_tree(t2)) == set(b2)
    )

    pdir = tmp_path / "custom-pol"
    initialization.render_python_policy(
        pdir, cov_target="demo_pkg", sources=["src/demo_pkg"], bundle_root=seed_bundle
    )
    assert (
        _im.install_initialization(
            _make_python_repo(tmp_path / "exp-pol"), bundle_root=seed_bundle, policy_directory=pdir
        )["python_layout"]
        is None
    )

    rmid = _make_python_repo(
        tmp_path / "ag-mid",
        agents_content=("# Top\n\n" + _im.render_managed_agents_block() + "\n# Bottom\n").encode(
            "utf-8"
        ),
    )
    assert (
        _im.uninstall_initialization(rmid)["updated_files"] == ["AGENTS.md"]
        and (rmid / "AGENTS.md").read_text("utf-8") == "# Top\n\n# Bottom\n"
    )
    assert (
        _err(
            _im.install_initialization,
            _make_python_repo(tmp_path / "ag-bad", agents_content=b"\xff\xfe"),
            bundle_root=seed_bundle,
            with_agents=True,
        )
        == "INITIALIZATION_MANAGED_FILE_INVALID"
    )

    rf = _make_python_repo(tmp_path / "fresh")
    _wt(rf / ".github/workflows/ai-flow-python-gate.yml", "name: custom\n")
    assert (
        _err(_im.install_initialization, rf, bundle_root=seed_bundle, with_ci=True)
        == "INITIALIZATION_MANAGED_FILE_CONFLICT"
        and not (rf / ".ai").exists()
    )
    _wt(rf / "AGENTS.md", _im.render_managed_agents_block())
    assert (
        _err(_im.install_initialization, rf, bundle_root=seed_bundle, with_agents=True)
        == "INITIALIZATION_MANAGED_FILE_CONFLICT"
    )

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
        assert _err(_im.install_initialization, rf, bundle_root=seed_bundle, **kw) == code

    inside = rf / ".tmp_inside"
    inside.mkdir()
    rtmp = tempfile.TemporaryDirectory
    monkeypatch.setattr(_im.tempfile, "TemporaryDirectory", lambda *_a, **_k: rtmp(dir=inside))
    assert (
        _err(_im.install_initialization, rf, bundle_root=seed_bundle)
        == "INITIALIZATION_TEMP_DIR_INSIDE_TARGET"
        and not (rf / ".ai").exists()
    )


def test_uninstall_guards_history_unknown_modified_extras_and_failures(
    repo: Path, seed_bundle: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert _im.uninstall_initialization(repo)["status"] == "absent"
    _wt(repo / ".ai/repository-id", "legacy\n")
    assert (
        _err(_im.uninstall_initialization, repo, force=True, purge_history=True)
        == "INITIALIZATION_UNMANAGED_INSTALLATION"
    )
    assert (
        _err(_im.uninstall_initialization, repo, keep_history=True, purge_history=True)
        == "INITIALIZATION_OPTIONS_CONFLICT"
    )
    shutil.rmtree(repo / ".ai")

    _im.install_initialization(repo, bundle_root=seed_bundle, with_agents=True, with_ci=True)
    tf = _wt(repo / ".ai/tasks/TASK-0001/events.jsonl", "{}\n")
    _wt(repo / ".ai/templates/spec.md", "# edit\n")
    _wt(repo / ".ai/owner-note.txt", "keep\n")
    _wt(repo / ".github/workflows/other.yml", "name: o\n")
    before = snapshot_tree(repo)
    dry = _im.uninstall_initialization(repo, dry_run=True)
    assert dry["status"] == "blocked" and snapshot_tree(repo) == before
    assert {i["code"] for i in dry["blocked_reasons"]} == {
        "history_present",
        "modified_managed_files",
        "unknown_ai_objects",
    }
    for kw in ({}, {"keep_history": True}, {"force": True}):
        assert (
            _err(_im.uninstall_initialization, repo, **kw) == "INITIALIZATION_UNINSTALL_BLOCKED"
            and snapshot_tree(repo) == before
        )
    kept = _im.uninstall_initialization(repo, keep_history=True, force=True)
    assert kept["status"] == "uninstalled_history_preserved" and {
        ".ai/tasks",
        ".ai/owner-note.txt",
    }.issubset(kept["preserved"])
    assert (
        tf.is_file()
        and (repo / ".github/workflows/other.yml").is_file()
        and not (repo / ".ai/init-state.json").exists()
    )
    assert (
        _err(_im.uninstall_initialization, repo, purge_history=True, force=True)
        == "INITIALIZATION_UNMANAGED_INSTALLATION"
    )

    r2 = _make_python_repo(tmp_path / "r2")
    monkeypatch.setattr(initialization, "WindowsFilesystem", PortableFilesystem)
    _im.install_initialization(r2, bundle_root=seed_bundle, with_agents=True, with_ci=True)
    _wt(r2 / ".ai/mutations/m.json", "{}\n")
    _wt(r2 / ".ai/extra.txt", "p\n")
    assert (
        _err(_im.uninstall_initialization, r2, purge_history=True)
        == "INITIALIZATION_UNINSTALL_BLOCKED"
    )
    purged = _im.uninstall_initialization(r2, purge_history=True, force=True)
    assert (
        purged["purged_history"] is True
        and not (r2 / ".ai/mutations").exists()
        and (r2 / ".ai/extra.txt").is_file()
    )
    shutil.rmtree(r2 / ".ai")

    _im.install_initialization(r2, bundle_root=seed_bundle)
    _wt(r2 / "AGENTS.md", "# User\n")
    wf = _wt(r2 / ".github/workflows/ai-flow-python-gate.yml", "name: user\n")
    assert {"AGENTS.md", ".github/workflows/ai-flow-python-gate.yml"}.issubset(
        _im.uninstall_initialization(r2, force=True)["preserved"]
    )

    _im.install_initialization(r2, bundle_root=seed_bundle)
    _wt(r2 / "AGENTS.md", "<!-- BEGIN AIFLOW:MANAGED-RULES v1 sha256=bad -->\nbroken\n")
    _wt(wf, "# Managed by aiflow init install (corrupted)\nname: x\n")
    assert {
        i["code"]
        for i in _err_exc(_im.uninstall_initialization, r2, force=True).details["blocked_reasons"]
    } == {"agents_markers_corrupted", "ci_header_corrupted"}
    (r2 / "AGENTS.md").unlink()
    wf.write_bytes(b"\xff\xfe")
    assert (
        ".github/workflows/ai-flow-python-gate.yml"
        in _im.uninstall_initialization(r2, dry_run=True)["preserved"]
    )
    _wt(
        wf,
        f"# Managed by aiflow init install (template: external-python-ci-v1, sha256: {'0' * 64})",
    )
    assert (
        _im.uninstall_initialization(r2, dry_run=True)["blocked_reasons"][0]["code"]
        == "ci_header_corrupted"
    )
    wf.unlink()

    sp = r2 / ".ai/init-state.json"
    orig_st = json.loads(sp.read_text("utf-8"))
    for mut in (
        {**orig_st, "repository_id": "bad"},
        {**orig_st, "objects": []},
        json.dumps(orig_st, indent=2),
    ):
        sp.write_bytes(mut.encode("utf-8") if isinstance(mut, str) else _cbytes(mut))
        assert _im.uninstall_initialization(r2, dry_run=True)["status"] == "blocked"
    sp.unlink()
    assert _im.uninstall_initialization(r2, dry_run=True)["status"] == "blocked"

    monkeypatch.setattr(_im, "MAX_PURGE_ENTRIES", 5)
    assert (
        _err(_im.uninstall_initialization, r2, dry_run=True) == "INITIALIZATION_INVENTORY_TOO_LARGE"
    )
    monkeypatch.setattr(_im, "MAX_PURGE_ENTRIES", 50_000)

    r3 = _make_python_repo(tmp_path / "r3")
    _im.install_initialization(r3, bundle_root=seed_bundle, with_agents=True)
    out = _wt(r3 / "out.txt", "hl\n")
    td = r3 / ".ai/tasks/TASK-0001"
    td.mkdir(parents=True)
    os.link(out, td / "linked.txt")
    assert _err(_im.uninstall_initialization, r3, purge_history=True) == "INITIALIZATION_PATH_TYPE"
    (td / "linked.txt").unlink()
    _wt(td / "task.yaml", "id: 1\n")

    real_su = _im._safe_unlink
    monkeypatch.setattr(
        _im,
        "_safe_unlink",
        lambda rt, rel: (
            (real_su(rt, rel), _wt(rt / "AGENTS.md", "# c\n"))
            if rel == ".ai/init-state.json"
            else real_su(rt, rel)
        ),
    )
    assert (
        _err(_im.uninstall_initialization, r3, purge_history=True) == "INITIALIZATION_READ_CHANGED"
    )
    monkeypatch.setattr(_im, "_safe_unlink", real_su)

    r4 = _make_python_repo(tmp_path / "r4")
    _im.install_initialization(r4, bundle_root=seed_bundle)
    real_unlink = os.unlink
    monkeypatch.setattr(
        _im.os,
        "unlink",
        lambda p: (
            (_ for _ in ()).throw(OSError("e"))
            if Path(p).name == "routing.yaml"
            else real_unlink(p)
        ),
    )
    assert (
        _err(_im.uninstall_initialization, r4) == "INITIALIZATION_DELETE_FAILED"
        and (r4 / ".ai/init-state.json").is_file()
    )
    monkeypatch.setattr(_im.os, "unlink", real_unlink)
    assert _im.uninstall_initialization(r4)["status"] == "uninstalled" and not (r4 / ".ai").exists()

    _wt(r4 / "AGENTS.md", "# owner\n")
    real_apply = _im.apply_initialization
    monkeypatch.setattr(
        _im,
        "apply_initialization",
        lambda *a, **k: (real_apply(*a, **k), _wt(r4 / "AGENTS.md", "# edit\n"))[0],
    )
    assert (
        _err(_im.install_initialization, r4, bundle_root=seed_bundle, with_agents=True)
        == "INITIALIZATION_READ_CHANGED"
    )
    monkeypatch.setattr(_im, "apply_initialization", real_apply)

    monkeypatch.setattr(_im.os, "mkdir", lambda _p: (_ for _ in ()).throw(OSError("full")))
    assert _err(_im._apply_managed_ci, r4) == "INITIALIZATION_WRITE_FAILED"


def test_cli_install_uninstall_upgrade_and_example_contract(
    repo: Path, seed_bundle: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    def run_cli(*args: str) -> dict:
        assert cli.main(["init", *args]) == 0
        return json.loads(capsys.readouterr().out)

    assert (
        run_cli(
            "install",
            "--target",
            str(repo),
            "--bundle-root",
            str(seed_bundle),
            "--with-agents",
            "--with-ci",
        )["phase"]
        == "installed"
    )
    with pytest.raises(SystemExit) as bad:
        cli.main(["init", "uninstall", "--target", str(repo), "--keep-history", "--purge-history"])
    assert bad.value.code == 2
    capsys.readouterr()
    assert run_cli("uninstall", "--target", str(repo))["status"] == "uninstalled"

    _im.install_initialization(repo, bundle_root=seed_bundle, with_agents=True)
    _wt(repo / ".ai/templates/spec.md", "# Older\n")
    _rewrite_installed_state(repo, cli_version="0.3.3")
    assert (
        run_cli("upgrade", "--target", str(repo), "--bundle-root", str(seed_bundle), "--dry-run")[
            "status"
        ]
        == "ready"
    )
    assert (
        run_cli("upgrade", "--target", str(repo), "--bundle-root", str(seed_bundle))["status"]
        == "upgraded"
    )
    assert (
        run_cli("upgrade", "--target", str(repo), "--bundle-root", str(seed_bundle))["status"]
        == "up_to_date"
    )
    _wt(repo / ".ai/templates/spec.md", "# Local Edit\n")
    assert (
        cli.main(["init", "upgrade", "--target", str(repo), "--bundle-root", str(seed_bundle)]) == 1
    )
    assert "UPGRADE_BLOCKED" in capsys.readouterr().err
    assert (
        run_cli("upgrade", "--target", str(repo), "--bundle-root", str(seed_bundle), "--force")[
            "force"
        ]
        is True
    )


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
        i for i, ln in enumerate(lines) if not ln.startswith("#") and ln.strip() != ""
    )
    example_body = "".join(lines[body_start:])
    assert body_start > 0 and example_body == _im.EXTERNAL_PYTHON_CI_BODY
    header, rendered_body = _im.render_managed_ci_workflow().decode("utf-8").split("\n", 1)
    assert (
        header.startswith("# Managed by aiflow init install (template: external-python-ci-v1,")
        and rendered_body == example_body
    )
    parsed = yaml.safe_load(example_body)
    assert parsed["name"] == "ai-flow-python-gate"
    assert "# Trust prerequisites" in rendered_body
    assert "Protect .github/workflows/**" in rendered_body
    assert "vars.AIFLOW_WHEEL_PATH" in rendered_body
    assert "vars.AIFLOW_PYTHON_VERSION" in rendered_body

    jobs = parsed["jobs"]
    assert list(jobs) == ["ai-flow-preflight", "ai-flow-verify", "ai-flow-gate"]

    preflight = jobs["ai-flow-preflight"]
    assert preflight["outputs"] == {
        "task_id": "${{ steps.task.outputs.task_id }}",
        "task_state": "${{ steps.task.outputs.task_state }}",
        "aiflow_spec": "${{ steps.verifier.outputs.spec }}",
    }
    pf_steps = preflight["steps"]
    pf_names = [s.get("name", s.get("uses")) for s in pf_steps]
    assert pf_names == [
        "actions/checkout@v7",
        "actions/setup-python@v7",
        "Install trusted aiflow verifier",
        "Resolve task and attach PR head branch",
        "Validate task artifacts",
        "Verify post-merge task closeout",
        "Verify PR implementation range",
    ]
    assert pf_steps[0]["with"] == {
        "fetch-depth": 0,
        "ref": "${{ github.event.pull_request.head.sha }}",
    }
    py_ver_expr = "${{ vars.AIFLOW_PYTHON_VERSION || '3.11' }}"
    assert pf_steps[1]["with"] == {"python-version": py_ver_expr}
    assert pf_steps[2]["id"] == "verifier"
    assert pf_steps[2]["env"] == {
        "AIFLOW_PYTHON_VERSION": "${{ vars.AIFLOW_PYTHON_VERSION }}",
        "AIFLOW_WHEEL_PATH": "${{ vars.AIFLOW_WHEEL_PATH }}",
        "WORKSPACE_ROOT": "${{ github.workspace }}",
    }
    assert pf_steps[2]["run"].index("AIFLOW_PYTHON_VERSION") < pf_steps[2]["run"].index(
        "spec=$(python -I -c '"
    )
    assert 'cd "$RUNNER_TEMP"' in pf_steps[2]["run"]
    assert 'python -I -m venv "$venv_dir"' in pf_steps[2]["run"]
    assert '"$venv_dir/bin/python" -I -m pip install --upgrade pip' in pf_steps[2]["run"]
    assert '"$venv_dir/bin/python" -I -m pip install -- "$spec"' in pf_steps[2]["run"]
    assert 'echo "spec=$spec" >> "$GITHUB_OUTPUT"' in pf_steps[2]["run"]
    assert 'echo "python=$venv_dir/bin/python" >> "$GITHUB_OUTPUT"' in pf_steps[2]["run"]
    assert pf_steps[3]["id"] == "task"
    assert pf_steps[3]["env"] == {
        "AI_FLOW_TASK_ID": "${{ vars.AI_FLOW_TASK_ID }}",
        "AIFLOW_PYTHON": "${{ steps.verifier.outputs.python }}",
        "BASE_SHA": "${{ github.event.pull_request.base.sha }}",
        "HEAD_SHA": "${{ github.event.pull_request.head.sha }}",
        "PR_HEAD_REF": "${{ github.head_ref }}",
    }
    assert "git merge-base --all" in pf_steps[3]["run"]
    assert "--no-renames" in pf_steps[3]["run"]
    assert "--ignore-submodules=none" in pf_steps[3]["run"]
    assert "--name-only -z" in pf_steps[3]["run"]
    assert r"^TASK-[0-9]{4,}$" in pf_steps[3]["run"]
    assert '"$AIFLOW_PYTHON" -I -c' in pf_steps[3]["run"]
    assert pf_steps[3]["run"].count('"$AIFLOW_PYTHON" -I -c') >= 2
    assert '"$AIFLOW_PYTHON" -I -m aiflow status "$task_id" --format json' in pf_steps[3]["run"]
    assert 'echo "task_id=$task_id" >> "$GITHUB_OUTPUT"' in pf_steps[3]["run"]
    assert 'echo "task_state=$task_state" >> "$GITHUB_OUTPUT"' in pf_steps[3]["run"]
    assert pf_steps[4]["env"] == {
        "AIFLOW_PYTHON": "${{ steps.verifier.outputs.python }}",
        "TASK_ID": "${{ steps.task.outputs.task_id }}",
    }
    assert '"$AIFLOW_PYTHON" -I -m aiflow validate "$TASK_ID"' in pf_steps[4]["run"]
    assert pf_steps[5]["if"] == "steps.task.outputs.task_state == 'MERGED'"
    assert pf_steps[5]["env"] == {
        "AIFLOW_PYTHON": "${{ steps.verifier.outputs.python }}",
        "BASE_SHA": "${{ github.event.pull_request.base.sha }}",
        "HEAD_SHA": "${{ github.event.pull_request.head.sha }}",
        "TASK_ID": "${{ steps.task.outputs.task_id }}",
    }
    assert '"$AIFLOW_PYTHON" -I -m aiflow.closeout_check' in pf_steps[5]["run"]
    assert "--reject-other-paths" in pf_steps[5]["run"]
    assert pf_steps[6]["if"] == "steps.task.outputs.task_state != 'MERGED'"
    assert pf_steps[6]["env"] == pf_steps[5]["env"]
    assert '"$AIFLOW_PYTHON" -I -m aiflow.closeout_check' in pf_steps[6]["run"]
    assert "--implementation-range" in pf_steps[6]["run"]

    verify_job = jobs["ai-flow-verify"]
    assert verify_job["needs"] == "ai-flow-preflight"
    assert verify_job["if"] == "needs.ai-flow-preflight.outputs.task_state != 'MERGED'"
    v_steps = verify_job["steps"]
    assert [s.get("name", s.get("uses")) for s in v_steps] == [
        "actions/checkout@v7",
        "actions/setup-python@v7",
        "Attach PR head branch",
        "Install target repository dependencies",
        "Run portable CI verification",
        "Upload CI verification evidence",
    ]
    assert v_steps[0]["with"] == {
        "fetch-depth": 0,
        "ref": "${{ github.event.pull_request.head.sha }}",
    }
    assert v_steps[1]["with"] == {"python-version": py_ver_expr}
    assert v_steps[2]["env"] == {
        "HEAD_SHA": "${{ github.event.pull_request.head.sha }}",
        "PR_HEAD_REF": "${{ github.head_ref }}",
    }
    assert v_steps[3]["env"] == {
        "AIFLOW_INSTALL_SPEC": "${{ needs.ai-flow-preflight.outputs.aiflow_spec }}",
        "AIFLOW_PYTHON_VERSION": "${{ vars.AIFLOW_PYTHON_VERSION }}",
    }
    assert v_steps[3]["run"].index("AIFLOW_PYTHON_VERSION") < v_steps[3]["run"].index(
        "python -m pip install --upgrade pip"
    )
    assert v_steps[3]["run"].index("python -m pip install --upgrade pip") < v_steps[3]["run"].index(
        "install_mode=$(python -I -c '"
    )
    assert v_steps[4]["env"] == {
        "TASK_ID": "${{ needs.ai-flow-preflight.outputs.task_id }}",
        "TMPDIR": "${{ runner.temp }}",
    }
    assert 'mkdir -p "$RUNNER_TEMP/aiflow"' in v_steps[4]["run"]
    assert 'python -I -m aiflow verify "$TASK_ID"' in v_steps[4]["run"]
    assert v_steps[5]["uses"] == "actions/upload-artifact@v4"
    assert v_steps[5]["with"] == {
        "name": "aiflow-ci-evidence",
        "path": "${{ runner.temp }}/aiflow/evidence.json",
        "if-no-files-found": "error",
        "retention-days": 1,
    }

    gate_job = jobs["ai-flow-gate"]
    assert gate_job["needs"] == ["ai-flow-preflight", "ai-flow-verify"]
    assert gate_job["if"] == "always()"
    g_steps = gate_job["steps"]
    assert [s.get("name", s.get("uses")) for s in g_steps] == [
        "Enforce upstream job verdicts",
        "actions/checkout@v7",
        "actions/setup-python@v7",
        "Attach PR head branch",
        "Install trusted aiflow verifier",
        "Download CI verification evidence",
        "Evaluate AI Flow merge gate",
    ]
    assert g_steps[0]["env"] == {
        "PREFLIGHT_RESULT": "${{ needs.ai-flow-preflight.result }}",
        "VERIFY_RESULT": "${{ needs.ai-flow-verify.result }}",
        "TASK_STATE": "${{ needs.ai-flow-preflight.outputs.task_state }}",
    }
    for step in g_steps[1:]:
        assert step["if"] == "needs.ai-flow-preflight.outputs.task_state != 'MERGED'"
    assert g_steps[1]["with"] == {
        "fetch-depth": 0,
        "ref": "${{ github.event.pull_request.head.sha }}",
    }
    assert g_steps[2]["with"] == {"python-version": py_ver_expr}
    assert g_steps[3]["env"] == {
        "HEAD_SHA": "${{ github.event.pull_request.head.sha }}",
        "PR_HEAD_REF": "${{ github.head_ref }}",
    }
    assert g_steps[4]["id"] == "verifier"
    assert g_steps[4]["env"] == pf_steps[2]["env"]
    assert g_steps[4]["run"].index("AIFLOW_PYTHON_VERSION") < g_steps[4]["run"].index(
        "spec=$(python -I -c '"
    )
    assert 'cd "$RUNNER_TEMP"' in g_steps[4]["run"]
    assert 'python -I -m venv "$venv_dir"' in g_steps[4]["run"]
    assert '"$venv_dir/bin/python" -I -m pip install --upgrade pip' in g_steps[4]["run"]
    assert '"$venv_dir/bin/python" -I -m pip install -- "$spec"' in g_steps[4]["run"]
    assert 'echo "spec=$spec" >> "$GITHUB_OUTPUT"' in g_steps[4]["run"]
    assert 'echo "python=$venv_dir/bin/python" >> "$GITHUB_OUTPUT"' in g_steps[4]["run"]
    assert g_steps[5]["uses"] == "actions/download-artifact@v4"
    assert g_steps[5]["with"] == {
        "name": "aiflow-ci-evidence",
        "path": "${{ runner.temp }}/aiflow-artifact",
    }
    assert g_steps[6]["env"] == {
        "AIFLOW_PYTHON": "${{ steps.verifier.outputs.python }}",
        "TASK_ID": "${{ needs.ai-flow-preflight.outputs.task_id }}",
    }
    ev_run = g_steps[6]["run"]
    assert '"$AIFLOW_PYTHON" -I -m aiflow.closeout_check' in ev_run
    assert '"$AIFLOW_PYTHON" -I -m aiflow gate' in ev_run
    assert "--verify-evidence" in ev_run and "-I -m aiflow gate" in ev_run
    assert ev_run.index("--verify-evidence") < ev_run.index("-I -m aiflow gate")


def _extract_python_snippet(bash_script: str, marker: str) -> str:
    start = bash_script.index(marker) + len(marker)
    end = bash_script.index("')", start)
    return bash_script[start:end]


def _find_bash() -> str | None:
    if os.name == "nt":
        git_bash = Path(r"C:\Program Files\Git\bin\bash.exe")
        if git_bash.is_file():
            return str(git_bash)
        return None
    return shutil.which("bash")


def test_rendered_external_ci_scripts_wheel_resolver_verdicts_and_isolation(
    tmp_path: Path, seed_bundle: Path
) -> None:
    parsed = yaml.safe_load(_im.EXTERNAL_PYTHON_CI_BODY)
    pf_steps = parsed["jobs"]["ai-flow-preflight"]["steps"]
    v_steps = parsed["jobs"]["ai-flow-verify"]["steps"]
    g_steps = parsed["jobs"]["ai-flow-gate"]["steps"]

    # 0. Live execution of extracted AIFLOW_PYTHON_VERSION validators across all 3 jobs.
    def _extract_pyver(script: str) -> str:
        marker = "python -I -c '"
        start = script.index(marker) + len(marker)
        end = script.index("'\n", start)
        return script[start:end]

    pyver_pf = _extract_pyver(pf_steps[2]["run"])
    pyver_v = _extract_pyver(v_steps[3]["run"])
    pyver_g = _extract_pyver(g_steps[4]["run"])
    assert pyver_pf == pyver_v == pyver_g

    def _run_pyver(val: str | None, *, preamble: str = "") -> subprocess.CompletedProcess[str]:
        env = dict(os.environ)
        if val is None:
            env.pop("AIFLOW_PYTHON_VERSION", None)
        else:
            env["AIFLOW_PYTHON_VERSION"] = val
        return subprocess.run(
            [sys.executable, "-I", "-c", preamble + pyver_pf],
            env=env,
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            timeout=20,
        )

    cur_mm = f"{sys.version_info.major}.{sys.version_info.minor}"
    cur_mmm = f"{cur_mm}.{sys.version_info.micro}"
    assert _run_pyver(None).returncode == 0
    assert _run_pyver("").returncode == 0
    assert _run_pyver(cur_mm).returncode == 0
    assert _run_pyver(cur_mmm).returncode == 0
    for bad_ver in (
        f"{cur_mm}\n",
        f"{cur_mm}\r\n",
        f"{cur_mm} ",
        f" {cur_mm}",
        "   ",
        "3.12.01",
        "3.10",
        "2.7",
        "3.12-dev",
        "3.99",
        f"{cur_mm}.999",
    ):
        assert _run_pyver(bad_ver).returncode != 0, repr(bad_ver)
    # Non-final releaselevel and <3.11 must fail closed.
    assert (
        _run_pyver(
            "",
            preamble=(
                "import sys, types; "
                "class V(tuple): releaselevel = 'beta'\n"
                "sys.version_info = V((3, 12, 0, 'beta', 1))\n"
            ),
        ).returncode
        != 0
    )
    assert (
        _run_pyver(
            "",
            preamble=(
                "import sys; "
                "class V(tuple): releaselevel = 'final'\n"
                "sys.version_info = V((3, 10, 9, 'final', 0))\n"
            ),
        ).returncode
        != 0
    )

    # 1. Live execution of extracted AIFLOW_WHEEL_PATH validators (RF-004, RF-020, RF-031, S-06).
    wheel_py_pf = _extract_python_snippet(pf_steps[2]["run"], "spec=$(python -I -c '")
    wheel_py_g = _extract_python_snippet(g_steps[4]["run"], "spec=$(python -I -c '")
    assert wheel_py_pf == wheel_py_g
    ws = tmp_path / "workspace"
    ws.mkdir()
    in_ws_whl = ws / "dist" / "aiflow-0.6.2-py3-none-any.whl"
    in_ws_whl.parent.mkdir()
    in_ws_whl.write_bytes(b"fake")
    ext_dir = tmp_path / "external"
    ext_dir.mkdir()
    ext_whl = ext_dir / "aiflow-0.6.2-py3-none-any.whl"
    ext_whl.write_bytes(b"fake")

    def _run_wheel(val: str | None) -> subprocess.CompletedProcess[str]:
        env = {**os.environ, "WORKSPACE_ROOT": str(ws)}
        if val is None:
            env.pop("AIFLOW_WHEEL_PATH", None)
        else:
            env["AIFLOW_WHEEL_PATH"] = val
        return subprocess.run(
            [sys.executable, "-I", "-c", wheel_py_pf],
            env=env,
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            timeout=20,
        )

    assert _run_wheel(None).stdout.strip() == "aiflow"
    assert _run_wheel("").stdout.strip() == "aiflow"
    assert _run_wheel("aiflow==0.6.2").stdout.strip() == "aiflow==0.6.2"
    https_url = "https://example.invalid/aiflow-0.6.2-py3-none-any.whl"
    assert _run_wheel(https_url).stdout.strip() == https_url
    assert Path(_run_wheel(str(ext_whl)).stdout.strip()) == ext_whl.resolve()
    for bad in (
        "   ",
        "\t\n",
        " aiflow",
        "aiflow ",
        "aiflow\n",
        "aiflow==0.6.2\n",
        "dist/aiflow-0.6.2-py3-none-any.whl",
        str(in_ws_whl),
        f"file://{ext_whl.as_posix()}",
        "--index-url=https://evil.invalid",
        "aiflow --extra",
        str(ext_dir / "missing.whl"),
        str(ext_dir),
    ):
        assert _run_wheel(bad).returncode != 0, repr(bad)
    alias = ext_dir / "alias.whl"
    try:
        alias.symlink_to(in_ws_whl)
    except OSError:
        pass
    else:
        assert _run_wheel(str(alias)).returncode != 0

    # 2. Live execution of extracted NUL-delimited task resolver (RF-006, RF-010, RF-013, RF-024).
    resolver_py = _extract_python_snippet(pf_steps[3]["run"], '"$AIFLOW_PYTHON" -I -c \'')

    def _run_resolver(raw: bytes, explicit: str = "") -> subprocess.CompletedProcess[bytes]:
        return subprocess.run(
            [sys.executable, "-I", "-c", resolver_py],
            input=raw,
            env={**os.environ, "AI_FLOW_TASK_ID": explicit},
            capture_output=True,
            check=False,
            timeout=20,
        )

    assert _run_resolver(b".ai/tasks/TASK-0001/spec.md\0").stdout.decode().strip() == "TASK-0001"
    assert (
        _run_resolver(".ai/tasks/TASK-0001/中文.md\0".encode()).stdout.decode().strip()
        == "TASK-0001"
    )
    assert _run_resolver(b".ai/tasks/TASK-0001/a\nb.md\0").stdout.decode().strip() == "TASK-0001"
    assert _run_resolver(b"", explicit="TASK-0001").stdout.decode().strip() == "TASK-0001"
    assert (
        _run_resolver(b".ai/tasks/TASK-0001/task.yaml\0", explicit="TASK-0001")
        .stdout.decode()
        .strip()
        == "TASK-0001"
    )
    for raw_bad, exp_bad in (
        (b"", ""),
        (b".ai/tasks/TASK-0001/spec.md\0.ai/tasks/TASK-0002/spec.md\0", ""),
        (b".ai/tasks/TASK-0001/spec.md\0.ai/tasks/TASK-0002/spec.md\0", "TASK-0001"),
        (b".ai/tasks/TASK-0002/spec.md\0", "TASK-0001"),
        (b".ai/tasks/TASK-ABC/spec.md\0", ""),
        (b".ai/tasks/TASK-1/spec.md\0", ""),
        (b".ai\\tasks\\TASK-0001\\other.txt\0", ""),
        (b"", "TASK-ABC"),
        (b"", "TASK-1"),
        (b"", "TASK-0001\nTASK-0002"),
    ):
        assert _run_resolver(raw_bad, exp_bad).returncode != 0, (raw_bad, exp_bad)
    # RF-048: valid .ai/tasks/TASK-0001/ prefix with literal backslash inside filename.
    bs_res = _run_resolver(b".ai/tasks/TASK-0001/foo\\bar.md\0")
    assert bs_res.returncode != 0
    assert "Ambiguous backslash" in bs_res.stderr.decode("utf-8", errors="replace")

    # 3. Live execution of Job 3 upstream verdict guard & rendered Bash resolver (RF-024/027/028).
    bash = _find_bash()
    if bash is None:
        return
    guard_sh = g_steps[0]["run"]

    def _run_guard(pf: str, vf: str, st: str) -> int:
        return subprocess.run(
            [bash, "-c", guard_sh],
            env={
                **os.environ,
                "PREFLIGHT_RESULT": pf,
                "VERIFY_RESULT": vf,
                "TASK_STATE": st,
            },
            capture_output=True,
            check=False,
            timeout=20,
        ).returncode

    assert _run_guard("success", "skipped", "MERGED") == 0
    assert _run_guard("success", "success", "APPROVED_FOR_MERGE") == 0
    for pf, vf, st in (
        ("failure", "skipped", "MERGED"),
        ("cancelled", "skipped", "MERGED"),
        ("skipped", "skipped", "MERGED"),
        ("unknown", "skipped", "MERGED"),
        ("success", "success", "MERGED"),
        ("success", "failure", "MERGED"),
        ("success", "unknown", "MERGED"),
        ("success", "", "MERGED"),
        ("success", "skipped", "APPROVED_FOR_MERGE"),
        ("success", "failure", "APPROVED_FOR_MERGE"),
        ("success", "cancelled", "APPROVED_FOR_MERGE"),
        ("success", "unknown", "APPROVED_FOR_MERGE"),
        ("success", "", "APPROVED_FOR_MERGE"),
        ("skipped", "success", "APPROVED_FOR_MERGE"),
        ("unexpected", "success", "APPROVED_FOR_MERGE"),
        ("success", "success", ""),
        ("", "skipped", "MERGED"),
    ):
        assert _run_guard(pf, vf, st) != 0, (pf, vf, st)

    # 2b. Live execution of extracted pyproject.toml PEP 735 / extra dev detector.
    mode_py = _extract_python_snippet(v_steps[3]["run"], "install_mode=$(python -I -c '")

    def _run_mode(proj_dir: Path) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, "-I", "-c", mode_py],
            cwd=proj_dir,
            env=dict(os.environ),
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            timeout=20,
        )

    for label, toml_text, expected_mode in (
        (
            "extra",
            '[project]\nname = "p"\n[project.optional-dependencies]\ndev = ["pytest"]\n',
            "extra",
        ),
        (
            "extra-case",
            '[project]\nname = "p"\n[project.optional-dependencies]\nDev = ["pytest"]\n',
            "extra",
        ),
        (
            "group-include",
            '[dependency-groups]\nlint = ["ruff"]\ndev = [{include-group = "lint"}, "pytest"]\n',
            "group",
        ),
        (
            "group-case",
            '[project]\nname = "p"\n[dependency-groups]\nDEV = ["pytest"]\n',
            "group",
        ),
        (
            "both",
            (
                '[project]\nname = "p"\n[project.optional-dependencies]\ndev = ["ruff"]\n'
                '[dependency-groups]\ndev = ["pytest"]\n'
            ),
            "both",
        ),
        ("none-with-proj", '[project]\nname = "p"\n', "none"),
        ("none-no-proj", "[tool.ruff]\nline-length = 100\n", "none"),
        ("none-other-group", '[dependency-groups]\ntest = ["pytest"]\n', "none"),
    ):
        d = tmp_path / f"mode-{label}"
        d.mkdir()
        (d / "pyproject.toml").write_text(toml_text, encoding="utf-8")
        res = _run_mode(d)
        assert res.returncode == 0 and res.stdout.strip() == expected_mode, (
            label,
            res.returncode,
            res.stdout,
            res.stderr,
        )

    missing_dir = tmp_path / "mode-missing"
    missing_dir.mkdir()
    assert _run_mode(missing_dir).returncode != 0
    dir_as_file = tmp_path / "mode-dir"
    (dir_as_file / "pyproject.toml").mkdir(parents=True)
    assert _run_mode(dir_as_file).returncode != 0
    for label, bad_bytes in (
        ("bom", b"\xef\xbb\xbf[project]\nname = 'p'\n"),
        ("bad-utf8", b"\xff\xfe"),
        ("bad-toml", b"[project\nname = 'p'\n"),
        ("proj-not-table", b'project = "bad"\n'),
        ("opt-not-table", b'[project]\noptional-dependencies = "bad"\n'),
        ("grp-not-table", b'dependency-groups = "bad"\n'),
        ("extra-not-list", b'[project.optional-dependencies]\ndev = "pytest"\n'),
        ("group-not-list", b'[dependency-groups]\ndev = "pytest"\n'),
        (
            "dup-extra",
            b'[project.optional-dependencies]\ndev = ["a"]\nDev = ["b"]\n',
        ),
        (
            "dup-group",
            b'[dependency-groups]\ndev = ["a"]\nDEV = ["b"]\n',
        ),
    ):
        bd = tmp_path / f"mode-bad-{label}"
        bd.mkdir()
        (bd / "pyproject.toml").write_bytes(bad_bytes)
        assert _run_mode(bd).returncode != 0, label
    sym_dir = tmp_path / "mode-symlink"
    sym_dir.mkdir()
    real_pp = tmp_path / "real-pyproject.toml"
    real_pp.write_text('[project]\nname = "p"\n', encoding="utf-8")
    try:
        (sym_dir / "pyproject.toml").symlink_to(real_pp)
    except OSError:
        pass
    else:
        assert _run_mode(sym_dir).returncode != 0

    # RF-020 / RF-036: execute rendered Job 2 install step delegating -I -c to real python and
    # recording -m pip calls (with cwd) across all 4 dependency modes and error rejections.
    rec_bin = tmp_path / "rec-bin"
    rec_bin.mkdir()
    rec_log = tmp_path / "pip-calls.log"
    rec_py = rec_bin / "python"
    real_py_posix = Path(sys.executable).as_posix()
    rec_py.write_text(
        (
            "#!/usr/bin/env bash\n"
            f'if [ "${{1:-}}" = "-I" ] && [ "${{2:-}}" = "-c" ]; then\n'
            f'  exec "{real_py_posix}" "$@"\n'
            "fi\n"
            f'printf "%s|%s\\n" "$(pwd -P)" "$*" >> "{rec_log.as_posix()}"\n'
        ),
        encoding="utf-8",
    )
    os.chmod(rec_py, 0o755)
    install_tmp = tmp_path / "inst-runner-temp"
    install_tmp.mkdir()
    mode_cases = (
        (
            "extra",
            '[project]\nname = "p"\n[project.optional-dependencies]\ndev = ["pytest"]\n',
            "-m pip install -e .[dev]",
            str(ext_whl.resolve()),
        ),
        (
            "group",
            '[project]\nname = "p"\n[dependency-groups]\ndev = ["pytest"]\n',
            "-m pip install -e . --group dev",
            "aiflow",
        ),
        (
            "both",
            (
                '[project]\nname = "p"\n[project.optional-dependencies]\ndev = ["ruff"]\n'
                '[dependency-groups]\ndev = ["pytest"]\n'
            ),
            "-m pip install -e .[dev] --group dev",
            "aiflow",
        ),
        ("none", '[project]\nname = "p"\n', "-m pip install -e .", "aiflow"),
    )
    for label, pp_text, exp_dep_cmd, spec_val in mode_cases:
        wcase = tmp_path / f"ws-inst-{label}"
        wcase.mkdir()
        (wcase / "pyproject.toml").write_text(pp_text, encoding="utf-8")
        rec_log.write_text("", encoding="utf-8")
        inst_res = subprocess.run(
            [bash, "-c", v_steps[3]["run"]],
            cwd=wcase,
            env={
                **os.environ,
                "PATH": f"{rec_bin}{os.pathsep}{os.environ.get('PATH', '')}",
                "RUNNER_TEMP": install_tmp.as_posix(),
                "AIFLOW_INSTALL_SPEC": spec_val,
                "AIFLOW_PYTHON_VERSION": cur_mm,
            },
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            timeout=20,
        )
        assert inst_res.returncode == 0, (label, inst_res.stderr)
        lines = rec_log.read_text("utf-8").splitlines()
        cmds = [ln.split("|", 1)[1] for ln in lines]
        assert cmds == [
            "-m pip install --upgrade pip",
            exp_dep_cmd,
            f"-m pip install -- {spec_val}",
        ], (label, lines)
        assert lines[2].split("|", 1)[0].endswith(install_tmp.name), lines[2]

    # Bad AIFLOW_PYTHON_VERSION must fail BEFORE any pip call.
    rec_log.write_text("", encoding="utf-8")
    bad_ver_res = subprocess.run(
        [bash, "-c", v_steps[3]["run"]],
        cwd=tmp_path / "ws-inst-extra",
        env={
            **os.environ,
            "PATH": f"{rec_bin}{os.pathsep}{os.environ.get('PATH', '')}",
            "RUNNER_TEMP": install_tmp.as_posix(),
            "AIFLOW_INSTALL_SPEC": "aiflow",
            "AIFLOW_PYTHON_VERSION": "3.10",
        },
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        check=False,
        timeout=20,
    )
    assert bad_ver_res.returncode != 0 and rec_log.read_text("utf-8") == ""

    # Missing pyproject.toml must fail BEFORE target repo pip install.
    rec_log.write_text("", encoding="utf-8")
    bad_pp_res = subprocess.run(
        [bash, "-c", v_steps[3]["run"]],
        cwd=missing_dir,
        env={
            **os.environ,
            "PATH": f"{rec_bin}{os.pathsep}{os.environ.get('PATH', '')}",
            "RUNNER_TEMP": install_tmp.as_posix(),
            "AIFLOW_INSTALL_SPEC": "aiflow",
            "AIFLOW_PYTHON_VERSION": "",
        },
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        check=False,
        timeout=20,
    )
    assert bad_pp_res.returncode != 0
    assert [ln.split("|", 1)[1] for ln in rec_log.read_text("utf-8").splitlines()] == [
        "-m pip install --upgrade pip"
    ]

    # RF-024 / RF-027 / RF-035: rendered Bash resolver with REAL trusted python -I and decoy pkg.
    rdir = _make_python_repo(tmp_path / "bash-repo")
    _im.install_initialization(rdir, bundle_root=seed_bundle)
    git_id = ["-c", "user.name=Test", "-c", "user.email=test@example.invalid"]
    _g = lambda *a: subprocess.run(  # noqa: E731
        ["git", *a],
        cwd=rdir,
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        check=True,
        timeout=20,
    ).stdout.strip()
    (rdir / "aiflow").mkdir()
    (rdir / "aiflow/__init__.py").write_text(
        "raise RuntimeError('decoy imported!')\n", encoding="utf-8"
    )
    _g("add", ".")
    _g(*git_id, "commit", "-m", "init with managed ai-flow and decoy aiflow package")
    base_sha = _g("rev-parse", "HEAD")

    _g("switch", "-c", "feat/bash-test")
    start_res = subprocess.run(
        [
            sys.executable,
            "-I",
            "-m",
            "aiflow",
            "start",
            "--objective",
            "bash resolver test",
            "--allow",
            "src/**",
        ],
        cwd=rdir,
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        check=False,
        timeout=30,
    )
    assert start_res.returncode == 0, start_res.stderr
    (rdir / ".ai/tasks/TASK-0001/中文笔记.md").write_text("ok\n", encoding="utf-8")
    if os.name != "nt":
        (rdir / ".ai/tasks/TASK-0001/line1\nline2.md").write_text("ok\n", encoding="utf-8")
    _g("add", ".")
    _g(*git_id, "commit", "-m", "add task artifacts and non-ascii path")
    head_sha = _g("rev-parse", "HEAD")
    _g("switch", "--detach", head_sha)

    gh_out = tmp_path / "github_output.txt"
    gh_out.write_text("", encoding="utf-8")
    res_bash = subprocess.run(
        [bash, "-c", pf_steps[3]["run"]],
        cwd=rdir,
        env={
            **os.environ,
            "AI_FLOW_TASK_ID": "",
            "AIFLOW_PYTHON": Path(sys.executable).as_posix(),
            "BASE_SHA": base_sha,
            "HEAD_SHA": head_sha,
            "PR_HEAD_REF": "feat/bash-test",
            "GITHUB_OUTPUT": gh_out.as_posix(),
        },
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        check=False,
        timeout=30,
    )
    assert res_bash.returncode == 0, res_bash.stderr
    out_text = gh_out.read_text("utf-8")
    assert "task_id=TASK-0001" in out_text and "task_state=NEW" in out_text

    # RF-009 / RF-035: symlinked evidence rejected & Job 2 mutation does not affect Job 3 eval.
    art_dir = tmp_path / "runner-temp" / "aiflow-artifact"
    art_dir.mkdir(parents=True)
    real_ev = tmp_path / "other.json"
    real_ev.write_text("{}\n", encoding="utf-8")
    sym_ev = art_dir / "evidence.json"
    try:
        sym_ev.symlink_to(real_ev)
    except OSError:
        pass
    else:
        gate_bad = subprocess.run(
            [bash, "-c", g_steps[6]["run"]],
            cwd=rdir,
            env={
                **os.environ,
                "AIFLOW_PYTHON": Path(sys.executable).as_posix(),
                "TASK_ID": "TASK-0001",
                "RUNNER_TEMP": (tmp_path / "runner-temp").as_posix(),
            },
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            timeout=20,
        )
        assert gate_bad.returncode != 0

    j2_copy = tmp_path / "j2-copy"
    j3_copy = tmp_path / "j3-copy"
    shutil.copytree(rdir, j2_copy)
    shutil.copytree(rdir, j3_copy)
    (j2_copy / ".ai/repository-id").write_text("tampered-in-job2\n", encoding="utf-8")
    (j2_copy / "aiflow/__init__.py").write_text("tampered = True\n", encoding="utf-8")
    j3_validate = subprocess.run(
        [bash, "-c", pf_steps[4]["run"]],
        cwd=j3_copy,
        env={
            **os.environ,
            "AIFLOW_PYTHON": Path(sys.executable).as_posix(),
            "TASK_ID": "TASK-0001",
        },
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        check=False,
        timeout=30,
    )
    assert j3_validate.returncode == 0, j3_validate.stderr


def test_upgrade_validation_preservation_deltas_and_node(
    repo: Path, seed_bundle: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert (
        _err(_im.upgrade_initialization, repo, bundle_root=seed_bundle)
        == "INITIALIZATION_NOT_INSTALLED"
    )
    for sub in ("policy", "schemas", "templates"):
        (repo / ".ai" / sub).mkdir(parents=True)
    _wt(repo / ".ai/repository-id", "legacy\n")
    assert (
        _err(_im.upgrade_initialization, repo, bundle_root=seed_bundle, dry_run=True)
        == "INITIALIZATION_UNMANAGED_INSTALLATION"
    )
    shutil.rmtree(repo / ".ai")

    for kw, code in (
        ({"reviewer": "bad:rev"}, "INITIALIZATION_POLICY_REVIEW_INVALID"),
        ({"profile": "unknown-v1"}, "INITIALIZATION_PROFILE_UNSUPPORTED"),
        (
            {"policy_directory": seed_bundle / "policy", "cov_target": "demo_pkg"},
            "INITIALIZATION_OPTIONS_CONFLICT",
        ),
    ):
        assert _err(_im.upgrade_initialization, repo, bundle_root=seed_bundle, **kw) == code

    inst = _im.install_initialization(repo, bundle_root=seed_bundle, with_agents=True, with_ci=True)
    orig_uuid = inst["repository_id"]
    assert (
        _err(
            _im.upgrade_initialization,
            repo,
            bundle_root=seed_bundle,
            profile="agent-bridge-node@1",
            policy_directory=seed_bundle / "policy",
        )
        == "INITIALIZATION_PROFILE_MISMATCH"
    )

    for rel in (".ai/init-complete.json", ".ai/templates/spec.md"):
        p = repo / rel
        saved = p.read_bytes()
        p.unlink()
        assert (
            _err(_im.upgrade_initialization, repo, bundle_root=seed_bundle, force=True)
            == "INITIALIZATION_INSTALLATION_INCOMPLETE"
        )
        p.write_bytes(saved)

    sp, cp = repo / ".ai/init-state.json", repo / ".ai/init-complete.json"
    ss, sc = sp.read_bytes(), cp.read_bytes()
    orig_st = json.loads(ss)
    cp.write_bytes(
        _cbytes({**json.loads(sc), "repository_id": "00000000-0000-4000-8000-000000000000"})
    )
    assert (
        _err(_im.upgrade_initialization, repo, bundle_root=seed_bundle, force=True)
        == "INITIALIZATION_INSTALLATION_STATE_INVALID"
    )
    cp.write_bytes(sc)
    for mut in (
        {**orig_st, "repository_id": "not-a-uuid"},
        {**orig_st, "bundle": {"cli_version": ""}},
        {**orig_st, "objects": [{"path": "pyproject.toml", "type": "file"}]},
        {**orig_st, "objects": []},
    ):
        sp.write_bytes(_cbytes(mut))
        assert (
            _err(_im.upgrade_initialization, repo, bundle_root=seed_bundle, force=True)
            == "INITIALIZATION_INSTALLATION_STATE_INVALID"
        )
    sp.write_bytes(ss)

    _wt(repo / ".ai/tasks/TASK-0001/task.yaml", "task_id: TASK-0001\n")
    _wt(repo / ".ai/custom-note.txt", "keep me\n")
    assert _im.upgrade_initialization(repo, bundle_root=seed_bundle)["status"] == "up_to_date"

    _wt(repo / ".ai/templates/spec.md", "# Old Spec\n")
    _rewrite_installed_state(repo, cli_version="0.3.3", bundle_version="0.9.0")
    old_ag_sha = _sha256(b"## Old AI Flow Rules\n")
    (repo / "AGENTS.md").write_bytes(
        (
            f"# Owner Header\r\n\r\n<!-- BEGIN AIFLOW:MANAGED-RULES v1 sha256={old_ag_sha} -->\r\n"
            "## Old AI Flow Rules\r\n<!-- END AIFLOW:MANAGED-RULES -->\r\n\r\n"
            "# Owner Footer\r\n"
        ).encode("utf-8")
    )
    old_ci_sha = _sha256(b"name: ai-flow-python-gate\njobs: {}\n")
    (repo / ".github/workflows/ai-flow-python-gate.yml").write_bytes(
        (
            f"# Managed by aiflow init install "
            f"(template: external-python-ci-v1, sha256: {old_ci_sha})\r\n"
            "name: ai-flow-python-gate\r\njobs: {}\r\n"
        ).encode("utf-8")
    )

    plan = _im.upgrade_initialization(repo, bundle_root=seed_bundle, dry_run=True)
    assert plan["status"] == "ready" and {
        ".ai/templates/spec.md",
        "AGENTS.md",
        ".github/workflows/ai-flow-python-gate.yml",
    } <= set(plan["updated_files"])
    up = _im.upgrade_initialization(repo, bundle_root=seed_bundle)
    assert (
        up["status"] == "upgraded"
        and (repo / ".ai/repository-id").read_text("utf-8") == orig_uuid + "\n"
    )
    assert (repo / "AGENTS.md").read_bytes().startswith(b"# Owner Header\r\n") and (
        repo / "AGENTS.md"
    ).read_bytes().endswith(b"# Owner Footer\r\n")
    assert (
        repo / ".github/workflows/ai-flow-python-gate.yml"
    ).read_bytes() == _im.render_managed_ci_workflow()

    tgt_sch = ".ai/schemas/observation.schema.json"
    sp_sch = repo / tgt_sch
    exp_sch = sp_sch.read_bytes()
    sp_sch.unlink()
    _rewrite_installed_state(repo, cli_version="0.3.3", drop_resource=tgt_sch)
    _wt(sp_sch, '{"owner":"c"}\n')
    assert (
        _err(_im.upgrade_initialization, repo, bundle_root=seed_bundle, force=True)
        == "INITIALIZATION_UPGRADE_BLOCKED"
    )
    sp_sch.unlink()
    assert (
        _im.upgrade_initialization(repo, bundle_root=seed_bundle)["added_files"] == [tgt_sch]
        and sp_sch.read_bytes() == exp_sch
    )

    _wt(
        repo / ".ai/policy/hard-rules.yaml",
        (repo / ".ai/policy/hard-rules.yaml").read_text("utf-8") + "# l\n",
    )
    assert (
        _err(_im.upgrade_initialization, repo, bundle_root=seed_bundle)
        == "INITIALIZATION_UPGRADE_BLOCKED"
    )
    assert (
        _im.upgrade_initialization(repo, bundle_root=seed_bundle, force=True)["status"]
        == "upgraded"
    )
    _wt(repo / "AGENTS.md", "<!-- BEGIN AIFLOW:MANAGED-RULES v1 sha256=bad -->\nb\n")
    assert (
        _err(_im.upgrade_initialization, repo, bundle_root=seed_bundle, force=True)
        == "INITIALIZATION_UPGRADE_BLOCKED"
    )

    r_pre = _make_python_repo(tmp_path / "r-pre")
    _im.install_initialization(r_pre, bundle_root=seed_bundle, with_agents=True)
    _wt(r_pre / ".ai/templates/spec.md", "# Old\n")
    _rewrite_installed_state(r_pre, cli_version="0.3.3")
    (r_pre / ".ai/TASKS").mkdir()
    assert (
        _err(_im.upgrade_initialization, r_pre, bundle_root=seed_bundle)
        == "INITIALIZATION_INSTALLATION_CASE_CONFLICT"
    )
    (r_pre / ".ai/TASKS").rmdir()

    sp_p = r_pre / ".ai/templates/spec.md"
    rv_fn = _im.validate_plain_path
    calls_sp = {"n": 0}
    monkeypatch.setattr(
        _im,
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
    assert _err(
        _im._atomic_replace_file, sp_p, b"new\n"
    ) == "INITIALIZATION_PATH_LINK" and not list((r_pre / ".ai/templates").glob(".aiflow-tmp-*"))
    monkeypatch.setattr(_im, "validate_plain_path", rv_fn)

    rr_fn = _im._atomic_replace_file
    monkeypatch.setattr(
        _im,
        "_atomic_replace_file",
        lambda p, d: (
            rr_fn(p, d),
            _wt(r_pre / ".ai/policy-review.json", '{"c":true}') if p.name == "spec.md" else None,
        ),
    )
    assert (
        _err(_im.upgrade_initialization, r_pre, bundle_root=seed_bundle)
        == "INITIALIZATION_READ_CHANGED"
    )
    monkeypatch.setattr(_im, "_atomic_replace_file", rr_fn)

    node_repo = tmp_path / "node-repo"
    _init_git(node_repo)
    _wt(
        node_repo / "package.json",
        json.dumps(
            {
                "name": "demo-node",
                "version": "1.0.0",
                "scripts": {"check": "echo ok", "build": "echo ok", "test": "echo ok"},
            }
        )
        + "\n",
    )
    fixture_git(node_repo, "add", ".")
    fixture_git(node_repo, "commit", "-m", "node")
    nv1, nv2 = _node_policy_dir(tmp_path / "nv1", 1), _node_policy_dir(tmp_path / "nv2", 2)
    n_inst = _im.install_initialization(
        node_repo, profile="agent-bridge-node@1", bundle_root=seed_bundle, policy_directory=nv1
    )
    assert (
        _err(_im.upgrade_initialization, node_repo, bundle_root=seed_bundle)
        == "INITIALIZATION_NODE_POLICY_REQUIRED"
    )
    upn = _im.upgrade_initialization(
        node_repo, profile="agent-bridge-node@2", bundle_root=seed_bundle, policy_directory=nv2
    )
    assert (
        upn["status"] == "upgraded"
        and upn["profile"] == "agent-bridge-node@2"
        and upn["repository_id"] == n_inst["repository_id"]
    )
    assert initialization.inspect_initialization(node_repo)["status"] == "complete"
