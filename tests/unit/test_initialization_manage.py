"""Unit tests for one-step init install, safe upgrade, layout detection, and staged uninstall."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import tempfile
from pathlib import Path
from typing import Any

import pytest
import yaml

from aiflow import cli, initialization, initialization_manage
from aiflow.errors import AiflowError
from aiflow.resource_bundle import CLI_VERSION, build_bundle
from tests.unit.initialization_helpers import PortableFilesystem, fixture_git, snapshot_tree
from tests.unit.test_node_v2_contract import node_documents

ROOT = Path(__file__).resolve().parents[2]


def _make_bundle(target: Path) -> Path:
    manifest, resources = build_bundle(ROOT)
    for relative, data in resources.items():
        path = target / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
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
    if layout == "src":
        pkg_dir = repo / "src" / pkg_name
    elif layout == "lib":
        pkg_dir = repo / "lib" / pkg_name
    else:
        pkg_dir = repo / pkg_name
    pkg_dir.mkdir(parents=True, exist_ok=True)
    (pkg_dir / "__init__.py").write_text("VALUE = 1\n", encoding="utf-8")
    if pyproject_text is None:
        pyproject_text = f'[project]\nname = "{pkg_name.replace("_", "-")}"\nversion = "0.1.0"\n'
    (repo / "pyproject.toml").write_text(pyproject_text, encoding="utf-8")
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


# --- detect_python_layout ---


def test_detect_python_layout_all_priorities(tmp_path: Path) -> None:
    # 1. Explicit cov_target + sources (deduplicated)
    r1 = _make_python_repo(tmp_path / "r1")
    explicit = initialization_manage.detect_python_layout(
        r1, cov_target="demo_pkg", sources=["src/demo_pkg", "src/demo_pkg"]
    )
    assert explicit == {
        "cov_target": "demo_pkg",
        "sources": ["src/demo_pkg"],
        "detection_source": "explicit",
    }

    # 2. Semi-explicit: only single source
    only_src = initialization_manage.detect_python_layout(r1, sources=["src/demo_pkg"])
    assert only_src == {
        "cov_target": "src/demo_pkg",
        "sources": ["src/demo_pkg"],
        "detection_source": "explicit_sources",
    }

    # 3. Semi-explicit: only cov_target mapped by package name
    only_cov = initialization_manage.detect_python_layout(r1, cov_target="demo_pkg")
    assert only_cov == {
        "cov_target": "demo_pkg",
        "sources": ["src/demo_pkg"],
        "detection_source": "explicit_cov_target",
    }

    # 4. Auto via [tool.coverage.run].source (package name -> src/<pkg>)
    r_cov = _make_python_repo(
        tmp_path / "r_cov",
        pyproject_text=(
            '[project]\nname = "other-name"\nversion = "0.1.0"\n'
            '[tool.coverage.run]\nsource = ["demo_pkg"]\n'
        ),
    )
    by_cov = initialization_manage.detect_python_layout(r_cov)
    assert by_cov == {
        "cov_target": "demo_pkg",
        "sources": ["src/demo_pkg"],
        "detection_source": "coverage_config",
    }

    # 5. Auto via [project].name (lib layout)
    r_lib = _make_python_repo(tmp_path / "r_lib", layout="lib", pkg_name="my_lib")
    by_name = initialization_manage.detect_python_layout(r_lib)
    assert by_name == {
        "cov_target": "lib/my_lib",
        "sources": ["lib/my_lib"],
        "detection_source": "project_name",
    }

    # 6. Auto via src/ single package fallback (ignoring .egg-info & __pycache__)
    r_src = _make_python_repo(
        tmp_path / "r_src",
        pyproject_text='[project]\nname = "unrelated-dist"\nversion = "0.1.0"\n',
        pkg_name="actual_pkg",
    )
    (r_src / "src" / "unrelated.egg-info").mkdir()
    (r_src / "src" / "__pycache__").mkdir()
    (r_src / "src" / ".hidden").mkdir()
    by_src = initialization_manage.detect_python_layout(r_src)
    assert by_src == {
        "cov_target": "src/actual_pkg",
        "sources": ["src/actual_pkg"],
        "detection_source": "src_single_package",
    }


def test_detect_python_layout_error_and_ambiguity_cases(tmp_path: Path) -> None:
    r = _make_python_repo(tmp_path / "r")
    (r / "src" / "second_pkg").mkdir(parents=True)
    (r / "src" / "second_pkg" / "__init__.py").write_text("X = 2\n", encoding="utf-8")

    # Invalid explicit cov_target / source
    with pytest.raises(AiflowError) as bad_cov:
        initialization_manage.detect_python_layout(r, cov_target="../escape")
    assert bad_cov.value.code == "INITIALIZATION_PYTHON_COV_TARGET_INVALID"

    with pytest.raises(AiflowError) as bad_src:
        initialization_manage.detect_python_layout(r, sources=["../escape"])
    assert bad_src.value.code == "INITIALIZATION_PYTHON_SOURCE_INVALID"

    with pytest.raises(AiflowError) as missing_src:
        initialization_manage.detect_python_layout(r, sources=["src/missing"])
    assert missing_src.value.code == "INITIALIZATION_PYTHON_SOURCE_INVALID"

    # Multiple explicit sources without cov_target -> ambiguous
    with pytest.raises(AiflowError) as multi_src:
        initialization_manage.detect_python_layout(r, sources=["src/demo_pkg", "src/second_pkg"])
    assert multi_src.value.code == "INITIALIZATION_PYTHON_LAYOUT_AMBIGUOUS"

    # Explicit cov_target that matches nothing -> ambiguous
    with pytest.raises(AiflowError) as unknown_cov:
        initialization_manage.detect_python_layout(r, cov_target="nonexistent")
    assert unknown_cov.value.code == "INITIALIZATION_PYTHON_LAYOUT_AMBIGUOUS"

    # Duplicate package location (src/demo_pkg AND demo_pkg) -> ambiguous
    (r / "demo_pkg").mkdir()
    (r / "demo_pkg" / "__init__.py").write_text("DUP = 1\n", encoding="utf-8")
    with pytest.raises(AiflowError) as dup_pkg:
        initialization_manage.detect_python_layout(r, cov_target="demo_pkg")
    assert dup_pkg.value.code == "INITIALIZATION_PYTHON_LAYOUT_AMBIGUOUS"
    assert dup_pkg.value.details["candidates"] == ["src/demo_pkg", "demo_pkg"]

    # Multiple [tool.coverage.run].source entries -> ambiguous
    r_multi = _make_python_repo(
        tmp_path / "r_multi",
        pyproject_text=(
            '[project]\nname = "multi"\nversion = "0.1.0"\n'
            '[tool.coverage.run]\nsource = ["pkg_a", "pkg_b"]\n'
        ),
        pkg_name="pkg_a",
    )
    (r_multi / "src" / "pkg_b").mkdir()
    (r_multi / "src" / "pkg_b" / "__init__.py").write_text("B = 1\n", encoding="utf-8")
    with pytest.raises(AiflowError) as cov_multi:
        initialization_manage.detect_python_layout(r_multi)
    assert cov_multi.value.code == "INITIALIZATION_PYTHON_LAYOUT_AMBIGUOUS"

    # Invalid [tool.coverage.run].source entries
    (r_multi / "pyproject.toml").write_text(
        '[project]\nname = "multi"\nversion = "0.1.0"\n[tool.coverage.run]\nsource = [123]\n',
        encoding="utf-8",
    )
    with pytest.raises(AiflowError) as cov_bad:
        initialization_manage.detect_python_layout(r_multi)
    assert cov_bad.value.code == "INITIALIZATION_PYTHON_LAYOUT_AMBIGUOUS"

    # Missing coverage source mapping
    (r_multi / "pyproject.toml").write_text(
        '[project]\nname = "multi"\nversion = "0.1.0"\n'
        '[tool.coverage.run]\nsource = ["no_such_pkg"]\n',
        encoding="utf-8",
    )
    with pytest.raises(AiflowError) as cov_miss:
        initialization_manage.detect_python_layout(r_multi)
    assert cov_miss.value.code == "INITIALIZATION_PYTHON_LAYOUT_AMBIGUOUS"

    # Multiple packages under src/ with unrelated project name -> ambiguous
    (r_multi / "pyproject.toml").write_text(
        '[project]\nname = "unrelated"\nversion = "0.1.0"\n',
        encoding="utf-8",
    )
    with pytest.raises(AiflowError) as src_multi:
        initialization_manage.detect_python_layout(r_multi)
    assert src_multi.value.code == "INITIALIZATION_PYTHON_LAYOUT_AMBIGUOUS"
    assert src_multi.value.details["candidates"] == ["src/pkg_a", "src/pkg_b"]

    # Missing / invalid pyproject.toml
    (r_multi / "pyproject.toml").write_text("[invalid toml", encoding="utf-8")
    with pytest.raises(AiflowError) as bad_toml:
        initialization_manage.detect_python_layout(r_multi)
    assert bad_toml.value.code == "INITIALIZATION_TARGET_PROFILE_UNSUPPORTED"
    (r_multi / "pyproject.toml").unlink()
    with pytest.raises(AiflowError) as miss_toml:
        initialization_manage.detect_python_layout(r_multi)
    assert miss_toml.value.code == "INITIALIZATION_TARGET_PROFILE_UNSUPPORTED"


# --- install_initialization ---


def test_install_dry_run_is_zero_write_and_full_install_passes_inspect(
    repo: Path, seed_bundle: Path
) -> None:
    before = snapshot_tree(repo)
    plan = initialization_manage.install_initialization(
        repo,
        bundle_root=seed_bundle,
        with_agents=True,
        with_ci=True,
        dry_run=True,
    )
    assert snapshot_tree(repo) == before
    assert plan["dry_run"] is True
    assert plan["phase"] == "dry_run"
    assert plan["python_layout"]["sources"] == ["src/demo_pkg"]
    assert plan["review_attestation"] == {
        "reviewer": "self-install",
        "self_generated": True,
        "independent_approval": False,
    }
    assert plan["managed_extras"] == [
        {"path": "AGENTS.md", "action": "create"},
        {"path": ".github/workflows/ai-flow-python-gate.yml", "action": "create"},
    ]

    installed = initialization_manage.install_initialization(
        repo,
        bundle_root=seed_bundle,
        reviewer="owner-local",
        with_agents=True,
        with_ci=True,
    )
    assert installed["dry_run"] is False
    assert installed["phase"] == "installed"
    assert installed["review_attestation"]["reviewer"] == "owner-local"
    assert installed["managed_extras"] == [
        {"path": "AGENTS.md", "action": "created"},
        {"path": ".github/workflows/ai-flow-python-gate.yml", "action": "created"},
    ]

    inspected = initialization.inspect_initialization(repo)
    assert inspected["status"] == "complete"
    assert inspected["repository_id"] == installed["repository_id"]
    initialization.require_initialization_ready(repo)


def test_install_appends_to_existing_agents_preserving_crlf_and_uninstall_restores_exact_bytes(
    tmp_path: Path, seed_bundle: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(initialization, "WindowsFilesystem", PortableFilesystem)
    original_agents = b"# Existing Team Rules\r\n\r\n- Keep existing tests green.\r\n"
    target = _make_python_repo(tmp_path / "crlf-repo", agents_content=original_agents)
    before = snapshot_tree(target)

    installed = initialization_manage.install_initialization(
        target,
        bundle_root=seed_bundle,
        with_agents=True,
        with_ci=True,
    )
    assert installed["managed_extras"] == [
        {"path": "AGENTS.md", "action": "appended"},
        {"path": ".github/workflows/ai-flow-python-gate.yml", "action": "created"},
    ]
    agents_bytes = (target / "AGENTS.md").read_bytes()
    assert agents_bytes.startswith(original_agents)
    assert b"\r\n<!-- BEGIN AIFLOW:MANAGED-RULES v1 sha256=" in agents_bytes
    assert (target / ".github/workflows/ai-flow-python-gate.yml").is_file()

    # Clean uninstall restores repo back to exact pre-install state.
    uninstalled = initialization_manage.uninstall_initialization(target)
    assert uninstalled["status"] == "uninstalled"
    assert uninstalled["updated_files"] == ["AGENTS.md"]
    assert ".github/workflows/ai-flow-python-gate.yml" in uninstalled["removed_files"]
    assert ".ai" in uninstalled["removed_directories"]
    assert ".github" in uninstalled["removed_directories"]
    assert (target / "AGENTS.md").read_bytes() == original_agents
    assert not (target / ".ai").exists()
    assert not (target / ".github").exists()
    assert set(snapshot_tree(target)) == set(before)


def test_install_precheck_conflicts_leave_zero_partial_files(
    repo: Path, seed_bundle: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Existing CI workflow blocks before touching .ai/
    wf_dir = repo / ".github" / "workflows"
    wf_dir.mkdir(parents=True)
    (wf_dir / "ai-flow-python-gate.yml").write_text("name: custom\n", encoding="utf-8")
    before = snapshot_tree(repo)
    with pytest.raises(AiflowError) as ci_conflict:
        initialization_manage.install_initialization(repo, bundle_root=seed_bundle, with_ci=True)
    assert ci_conflict.value.code == "INITIALIZATION_MANAGED_FILE_CONFLICT"
    assert snapshot_tree(repo) == before
    assert not (repo / ".ai").exists()

    # Existing AGENTS managed block conflicts before touching .ai/
    (repo / "AGENTS.md").write_text(
        initialization_manage.render_managed_agents_block(), encoding="utf-8"
    )
    before2 = snapshot_tree(repo)
    with pytest.raises(AiflowError) as agents_conflict:
        initialization_manage.install_initialization(
            repo, bundle_root=seed_bundle, with_agents=True
        )
    assert agents_conflict.value.code == "INITIALIZATION_MANAGED_FILE_CONFLICT"
    assert snapshot_tree(repo) == before2
    assert not (repo / ".ai").exists()

    # Parameter validation guards
    with pytest.raises(AiflowError) as bad_rev:
        initialization_manage.install_initialization(
            repo, bundle_root=seed_bundle, reviewer="bad:label"
        )
    assert bad_rev.value.code == "INITIALIZATION_POLICY_REVIEW_INVALID"

    with pytest.raises(AiflowError) as bad_prof:
        initialization_manage.install_initialization(
            repo, bundle_root=seed_bundle, profile="unknown-v1"
        )
    assert bad_prof.value.code == "INITIALIZATION_PROFILE_UNSUPPORTED"

    with pytest.raises(AiflowError) as node_ci:
        initialization_manage.install_initialization(
            repo,
            bundle_root=seed_bundle,
            profile="agent-bridge-node@1",
            with_ci=True,
        )
    assert node_ci.value.code == "INITIALIZATION_CI_PROFILE_UNSUPPORTED"

    with pytest.raises(AiflowError) as opt_conflict:
        initialization_manage.install_initialization(
            repo,
            bundle_root=seed_bundle,
            profile="agent-bridge-node@1",
            cov_target="demo_pkg",
        )
    assert opt_conflict.value.code == "INITIALIZATION_OPTIONS_CONFLICT"

    with pytest.raises(AiflowError) as node_no_policy:
        initialization_manage.install_initialization(
            repo,
            bundle_root=seed_bundle,
            profile="agent-bridge-node@1",
        )
    assert node_no_policy.value.code == "INITIALIZATION_NODE_POLICY_REQUIRED"

    # Temp directory resolving inside target repository is rejected
    inside_tmp = repo / ".tmp_inside"
    inside_tmp.mkdir()
    real_tempdir = tempfile.TemporaryDirectory

    def fake_tempdir(*_args: Any, **_kwargs: Any) -> tempfile.TemporaryDirectory[str]:
        return real_tempdir(dir=inside_tmp)

    monkeypatch.setattr(initialization_manage.tempfile, "TemporaryDirectory", fake_tempdir)
    with pytest.raises(AiflowError) as tmp_inside:
        initialization_manage.install_initialization(repo, bundle_root=seed_bundle)
    assert tmp_inside.value.code == "INITIALIZATION_TEMP_DIR_INSIDE_TARGET"
    assert not (repo / ".ai").exists()


# --- uninstall_initialization ---


def test_uninstall_absent_and_unmanaged_guards(repo: Path) -> None:
    absent = initialization_manage.uninstall_initialization(repo)
    assert absent["status"] == "absent"
    assert absent["removed_files"] == []

    # Unmanaged .ai/ (no init-state/init-complete markers) is strictly refused
    (repo / ".ai").mkdir()
    (repo / ".ai" / "repository-id").write_text("legacy\n", encoding="utf-8")
    before = snapshot_tree(repo)
    with pytest.raises(AiflowError) as unmanaged:
        initialization_manage.uninstall_initialization(repo, force=True, purge_history=True)
    assert unmanaged.value.code == "INITIALIZATION_UNMANAGED_INSTALLATION"
    assert snapshot_tree(repo) == before

    # Mutually exclusive history flags
    with pytest.raises(AiflowError) as conflict:
        initialization_manage.uninstall_initialization(repo, keep_history=True, purge_history=True)
    assert conflict.value.code == "INITIALIZATION_OPTIONS_CONFLICT"


def test_uninstall_orthogonal_matrix_history_modified_unknown(
    repo: Path, seed_bundle: Path
) -> None:
    initialization_manage.install_initialization(
        repo, bundle_root=seed_bundle, with_agents=True, with_ci=True
    )
    # Create history, modified managed file, and unknown file inside .ai/
    task_file = repo / ".ai" / "tasks" / "TASK-0001" / "events.jsonl"
    task_file.parent.mkdir(parents=True)
    task_file.write_text('{"event":"created"}\n', encoding="utf-8")
    (repo / ".ai" / "templates" / "spec.md").write_text("# owner edited\n", encoding="utf-8")
    unknown_file = repo / ".ai" / "owner-note.txt"
    unknown_file.write_text("keep me\n", encoding="utf-8")
    other_wf = repo / ".github" / "workflows" / "other.yml"
    other_wf.write_text("name: other\n", encoding="utf-8")
    before = snapshot_tree(repo)

    # Dry-run reports all three block reasons without mutating anything.
    dry = initialization_manage.uninstall_initialization(repo, dry_run=True)
    assert dry["status"] == "blocked"
    assert {item["code"] for item in dry["blocked_reasons"]} == {
        "history_present",
        "modified_managed_files",
        "unknown_ai_objects",
    }
    assert snapshot_tree(repo) == before

    # Default refuses
    with pytest.raises(AiflowError) as blocked:
        initialization_manage.uninstall_initialization(repo)
    assert blocked.value.code == "INITIALIZATION_UNINSTALL_BLOCKED"
    assert snapshot_tree(repo) == before

    # --keep-history alone still refuses because managed file was modified
    with pytest.raises(AiflowError) as need_force:
        initialization_manage.uninstall_initialization(repo, keep_history=True)
    assert need_force.value.code == "INITIALIZATION_UNINSTALL_BLOCKED"
    assert snapshot_tree(repo) == before

    # --keep-history + --force removes managed files and preserves history, unknown, and other CI
    kept = initialization_manage.uninstall_initialization(repo, keep_history=True, force=True)
    assert kept["status"] == "uninstalled_history_preserved"
    assert kept["has_history"] is True
    assert kept["purged_history"] is False
    assert ".ai/tasks" in kept["preserved"]
    assert ".ai/owner-note.txt" in kept["preserved"]
    assert task_file.is_file()
    assert unknown_file.is_file()
    assert other_wf.is_file()
    assert not (repo / ".github" / "workflows" / "ai-flow-python-gate.yml").exists()
    assert not (repo / "AGENTS.md").exists()
    assert not (repo / ".ai" / "init-state.json").exists()

    # Second uninstall after --keep-history is rejected as unmanaged
    with pytest.raises(AiflowError) as second:
        initialization_manage.uninstall_initialization(repo, purge_history=True, force=True)
    assert second.value.code == "INITIALIZATION_UNMANAGED_INSTALLATION"


def test_uninstall_purge_history_and_unknown_object_guard(repo: Path, seed_bundle: Path) -> None:
    initialization_manage.install_initialization(
        repo, bundle_root=seed_bundle, with_agents=True, with_ci=True
    )
    task_file = repo / ".ai" / "tasks" / "TASK-0001" / "task.yaml"
    task_file.parent.mkdir(parents=True)
    task_file.write_text("task_id: TASK-0001\n", encoding="utf-8")
    mut_file = repo / ".ai" / "mutations" / "m.json"
    mut_file.parent.mkdir(parents=True)
    mut_file.write_text("{}\n", encoding="utf-8")
    unknown_file = repo / ".ai" / "extra.txt"
    unknown_file.write_text("preserve\n", encoding="utf-8")

    # --purge-history without --force is blocked by unknown object in .ai/
    with pytest.raises(AiflowError) as blocked_unknown:
        initialization_manage.uninstall_initialization(repo, purge_history=True)
    assert blocked_unknown.value.code == "INITIALIZATION_UNINSTALL_BLOCKED"
    assert task_file.is_file()

    # --purge-history + --force purges history trees, STILL preserves unknown object
    purged = initialization_manage.uninstall_initialization(repo, purge_history=True, force=True)
    assert purged["status"] == "uninstalled"
    assert purged["purged_history"] is True
    assert not (repo / ".ai" / "tasks").exists()
    assert not (repo / ".ai" / "mutations").exists()
    assert unknown_file.is_file()
    assert ".ai/extra.txt" in purged["preserved"]


def test_uninstall_preserves_unmanaged_extras_and_blocks_corrupted_markers_even_with_force(
    repo: Path, seed_bundle: Path
) -> None:
    initialization_manage.install_initialization(repo, bundle_root=seed_bundle)

    # Unmanaged AGENTS.md and unmanaged CI workflow with same filename
    (repo / "AGENTS.md").write_text("# User-owned AGENTS\n", encoding="utf-8")
    wf_path = repo / ".github" / "workflows" / "ai-flow-python-gate.yml"
    wf_path.parent.mkdir(parents=True)
    wf_path.write_text("name: user-owned-ci\n", encoding="utf-8")

    result = initialization_manage.uninstall_initialization(repo, force=True)
    assert result["status"] == "uninstalled"
    assert "AGENTS.md" in result["preserved"]
    assert ".github/workflows/ai-flow-python-gate.yml" in result["preserved"]
    assert (repo / "AGENTS.md").read_text(encoding="utf-8") == "# User-owned AGENTS\n"
    assert wf_path.read_text(encoding="utf-8") == "name: user-owned-ci\n"

    # Reinstall and corrupt AGENTS marker & CI header -> blocked EVEN with --force
    initialization_manage.install_initialization(repo, bundle_root=seed_bundle)
    (repo / "AGENTS.md").write_text(
        "<!-- BEGIN AIFLOW:MANAGED-RULES v1 sha256=bad -->\nbroken\n", encoding="utf-8"
    )
    wf_path.write_text("# Managed by aiflow init install (corrupted)\nname: x\n", encoding="utf-8")
    before = snapshot_tree(repo)

    with pytest.raises(AiflowError) as corrupted:
        initialization_manage.uninstall_initialization(repo, force=True)
    assert corrupted.value.code == "INITIALIZATION_UNINSTALL_BLOCKED"
    codes = {item["code"] for item in corrupted.value.details["blocked_reasons"]}
    assert codes == {"agents_markers_corrupted", "ci_header_corrupted"}
    assert snapshot_tree(repo) == before


def test_uninstall_modified_managed_extras_and_corrupted_init_state(
    repo: Path, seed_bundle: Path
) -> None:
    initialization_manage.install_initialization(
        repo, bundle_root=seed_bundle, with_agents=True, with_ci=True
    )
    # Tamper managed AGENTS block body, managed CI body, and init-state.json
    agents_path = repo / "AGENTS.md"
    agents_path.write_text(
        agents_path.read_text(encoding="utf-8").replace("AI Flow Governance", "Edited Title"),
        encoding="utf-8",
    )
    ci_path = repo / ".github" / "workflows" / "ai-flow-python-gate.yml"
    ci_path.write_text(
        ci_path.read_text(encoding="utf-8") + "# user tweak\n",
        encoding="utf-8",
    )
    (repo / ".ai" / "init-state.json").write_text("{corrupt json", encoding="utf-8")

    with pytest.raises(AiflowError) as blocked:
        initialization_manage.uninstall_initialization(repo)
    assert blocked.value.code == "INITIALIZATION_UNINSTALL_BLOCKED"

    forced = initialization_manage.uninstall_initialization(repo, force=True)
    assert forced["status"] == "uninstalled"
    assert not (repo / ".ai").exists()
    assert not agents_path.exists()
    assert not ci_path.exists()


def test_uninstall_preflight_blocks_hardlink_before_any_deletion_and_deletes_state_last(
    repo: Path, seed_bundle: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    initialization_manage.install_initialization(repo, bundle_root=seed_bundle)

    # Hardlink inside .ai/tasks/ fails preflight BEFORE removing any managed file.
    outside_target = repo / "outside.txt"
    outside_target.write_text("linked\n", encoding="utf-8")
    task_dir = repo / ".ai" / "tasks" / "TASK-0001"
    task_dir.mkdir(parents=True)
    os.link(outside_target, task_dir / "linked.txt")
    before = snapshot_tree(repo)

    with pytest.raises(AiflowError) as hardlink_err:
        initialization_manage.uninstall_initialization(repo, purge_history=True)
    assert hardlink_err.value.code == "INITIALIZATION_PATH_TYPE"
    assert snapshot_tree(repo) == before
    (task_dir / "linked.txt").unlink()
    task_dir.rmdir()
    (repo / ".ai" / "tasks").rmdir()
    outside_target.unlink()

    # Simulated mid-delete failure keeps init-state.json intact so .ai/ remains managed.
    real_unlink = os.unlink

    def fail_on_policy(path: Path) -> None:
        if Path(path).name == "routing.yaml":
            raise OSError("injected unlink failure")
        real_unlink(path)

    monkeypatch.setattr(initialization_manage.os, "unlink", fail_on_policy)
    with pytest.raises(AiflowError) as del_err:
        initialization_manage.uninstall_initialization(repo)
    assert del_err.value.code == "INITIALIZATION_DELETE_FAILED"
    assert (repo / ".ai" / "init-state.json").is_file()
    assert not (repo / ".ai" / "repository-id").exists()

    # Retrying with real os.unlink cleanly finishes removal!
    monkeypatch.setattr(initialization_manage.os, "unlink", real_unlink)
    retried = initialization_manage.uninstall_initialization(repo)
    assert retried["status"] == "uninstalled"
    assert not (repo / ".ai").exists()


def test_cli_init_install_and_uninstall_dispatch(
    repo: Path, seed_bundle: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    exit_code = cli.main(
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
    assert exit_code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["kind"] == "aiflow-init-install"
    assert payload["dry_run"] is True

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
    installed = json.loads(capsys.readouterr().out)
    assert installed["phase"] == "installed"

    # Mutually exclusive flags rejected by argparse with exit 2
    with pytest.raises(SystemExit) as bad_flags:
        cli.main(
            [
                "init",
                "uninstall",
                "--target",
                str(repo),
                "--keep-history",
                "--purge-history",
            ]
        )
    assert bad_flags.value.code == 2
    capsys.readouterr()

    assert cli.main(["init", "uninstall", "--target", str(repo)]) == 0
    uninstalled = json.loads(capsys.readouterr().out)
    assert uninstalled["status"] == "uninstalled"
    assert not (repo / ".ai").exists()


def test_install_with_explicit_policy_dir_and_agents_edge_formatting(
    tmp_path: Path, seed_bundle: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(initialization, "WindowsFilesystem", PortableFilesystem)

    # 1. Explicit --policy-candidate-root skips layout detection
    target = _make_python_repo(tmp_path / "explicit-policy-repo")
    policy_dir = tmp_path / "custom-policy"
    initialization.render_python_policy(
        policy_dir,
        cov_target="demo_pkg",
        sources=["src/demo_pkg"],
        bundle_root=seed_bundle,
    )
    res = initialization_manage.install_initialization(
        target,
        bundle_root=seed_bundle,
        policy_directory=policy_dir,
    )
    assert res["python_layout"] is None
    assert res["phase"] == "installed"

    # 2. Existing AGENTS.md variants: empty, no newline, double newline, middle block
    for idx, initial in enumerate((b"", b"# Header no newline", b"# Header\n\n")):
        r = _make_python_repo(tmp_path / f"agents-variant-{idx}", agents_content=initial)
        initialization_manage.install_initialization(r, bundle_root=seed_bundle, with_agents=True)
        un = initialization_manage.uninstall_initialization(r)
        assert un["status"] == "uninstalled"
        if initial == b"":
            assert not (r / "AGENTS.md").exists()
        else:
            assert (r / "AGENTS.md").is_file()

    # Middle-of-file managed block keeps both leading and trailing owner sections intact
    r_mid = _make_python_repo(
        tmp_path / "agents-middle",
        agents_content=(
            "# Top\n\n" + initialization_manage.render_managed_agents_block() + "\n# Bottom\n"
        ).encode("utf-8"),
    )
    un_mid = initialization_manage.uninstall_initialization(r_mid)
    assert un_mid["status"] == "uninstalled"
    assert un_mid["updated_files"] == ["AGENTS.md"]
    assert (r_mid / "AGENTS.md").read_text(encoding="utf-8") == "# Top\n\n# Bottom\n"

    # Non-UTF-8 AGENTS.md fails cleanly
    r_bad = _make_python_repo(tmp_path / "agents-nonutf8", agents_content=b"\xff\xfeinvalid")
    with pytest.raises(AiflowError) as bad_utf8:
        initialization_manage.install_initialization(
            r_bad, bundle_root=seed_bundle, with_agents=True
        )
    assert bad_utf8.value.code == "INITIALIZATION_MANAGED_FILE_INVALID"


def test_uninstall_init_state_variants_unknown_subdir_and_scan_limits(
    repo: Path, seed_bundle: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    initialization_manage.install_initialization(repo, bundle_root=seed_bundle)

    # Case-conflicting AGENTS.md filename when uninstalling / installing
    (repo / "agents.md").write_text("# wrong case\n", encoding="utf-8")
    with pytest.raises(AiflowError) as case_err:
        initialization_manage.uninstall_initialization(repo)
    assert case_err.value.code == "INITIALIZATION_INSTALLATION_CASE_CONFLICT"
    (repo / "agents.md").unlink()

    # Non-UTF-8 CI file is treated as unmanaged and preserved; header-only CI is corrupted
    wf = repo / ".github" / "workflows" / "ai-flow-python-gate.yml"
    wf.parent.mkdir(parents=True)
    wf.write_bytes(b"\xff\xfe")
    dry_bin = initialization_manage.uninstall_initialization(repo, dry_run=True)
    assert dry_bin["status"] == "ready"
    assert ".github/workflows/ai-flow-python-gate.yml" in dry_bin["preserved"]

    wf.write_text(
        f"# Managed by aiflow init install (template: external-python-ci-v1, sha256: {'0' * 64})",
        encoding="utf-8",
    )
    dry_trunc = initialization_manage.uninstall_initialization(repo, dry_run=True)
    assert dry_trunc["status"] == "blocked"
    assert dry_trunc["blocked_reasons"][0]["code"] == "ci_header_corrupted"
    wf.unlink()
    wf.parent.rmdir()
    (repo / ".github").rmdir()

    # Unknown subdirectory inside .ai/ is preserved under --force
    unknown_dir = repo / ".ai" / "custom_notes"
    unknown_dir.mkdir()
    (unknown_dir / "note.txt").write_text("keep\n", encoding="utf-8")

    # Tampered init-state.json variants: missing required key, invalid UUID, non-canonical JSON,
    # out-of-whitelist object path, missing resource entry, missing init-state.json (partial)
    state_path = repo / ".ai" / "init-state.json"
    orig_state = json.loads(state_path.read_text(encoding="utf-8"))
    for mutated in (
        {**orig_state, "repository_id": "not-a-uuid"},
        {**orig_state, "objects": ["bad-row"]},
        {**orig_state, "objects": [{"path": "pyproject.toml", "type": "file"}]},
        {**orig_state, "objects": [{"path": ".ai/policy/routing.yaml", "sha256": "bad"}]},
        {**orig_state, "objects": []},
    ):
        state_path.write_text(
            json.dumps(mutated, sort_keys=True, separators=(",", ":")), encoding="utf-8"
        )
        dry = initialization_manage.uninstall_initialization(repo, dry_run=True)
        assert dry["status"] == "blocked"
        assert any(r["code"] == "modified_managed_files" for r in dry["blocked_reasons"])

    # Non-canonical formatting of init-state.json also counts as modified
    state_path.write_text(json.dumps(orig_state, indent=2), encoding="utf-8")
    dry_fmt = initialization_manage.uninstall_initialization(repo, dry_run=True)
    assert dry_fmt["status"] == "blocked"

    # Partial installation missing init-state.json (only init-complete.json remains)
    state_path.unlink()
    dry_partial = initialization_manage.uninstall_initialization(repo, dry_run=True)
    assert dry_partial["status"] == "blocked"

    # Scan limit guard triggers INITIALIZATION_INVENTORY_TOO_LARGE
    monkeypatch.setattr(initialization_manage, "MAX_PURGE_ENTRIES", 5)
    with pytest.raises(AiflowError) as too_large:
        initialization_manage.uninstall_initialization(repo, dry_run=True)
    assert too_large.value.code == "INITIALIZATION_INVENTORY_TOO_LARGE"
    monkeypatch.setattr(initialization_manage, "MAX_PURGE_ENTRIES", 50_000)

    # --force removes managed files while keeping unknown_dir intact
    forced = initialization_manage.uninstall_initialization(repo, force=True)
    assert forced["status"] == "uninstalled"
    assert ".ai/custom_notes" in forced["preserved"]
    assert (unknown_dir / "note.txt").is_file()


def test_detect_python_layout_nested_subdir_empty_dir_and_direct_coverage_path(
    tmp_path: Path,
) -> None:
    # Nested .py file inside a subdirectory with empty/ignored siblings
    r = _make_python_repo(
        tmp_path / "nested-repo",
        pyproject_text=(
            '[project]\nname = "nested"\nversion = "0.1.0"\n'
            '[tool.coverage.run]\nsource = ["src/nested_pkg"]\n'
        ),
        pkg_name="nested_pkg",
    )
    (r / "src" / "nested_pkg" / "__init__.py").unlink()
    (r / "src" / "nested_pkg" / "__pycache__").mkdir()
    sub = r / "src" / "nested_pkg" / "sub"
    sub.mkdir()
    (sub / "mod.py").write_text("X = 1\n", encoding="utf-8")
    res = initialization_manage.detect_python_layout(r)
    assert res == {
        "cov_target": "src/nested_pkg",
        "sources": ["src/nested_pkg"],
        "detection_source": "coverage_config",
    }

    # Empty directory (no .py files) is rejected when passed as --source
    (r / "src" / "empty_dir").mkdir()
    with pytest.raises(AiflowError) as empty_err:
        initialization_manage.detect_python_layout(r, sources=["src/empty_dir"])
    assert empty_err.value.code == "INITIALIZATION_PYTHON_SOURCE_INVALID"

    # Regular file passed as --source is rejected
    (r / "src" / "plain.txt").write_text("hi\n", encoding="utf-8")
    with pytest.raises(AiflowError) as file_err:
        initialization_manage.detect_python_layout(r, sources=["src/plain.txt"])
    assert file_err.value.code == "INITIALIZATION_PYTHON_SOURCE_INVALID"


def test_detect_python_layout_uppercase_flat_dedup_hyphen_dirs_and_non_table_toml(
    tmp_path: Path,
) -> None:
    # RF-001: Uppercase flat package name must not collide with itself on case-insensitive FS
    r_upper = _make_python_repo(
        tmp_path / "upper-flat",
        pyproject_text='[project]\nname = "DemoPkg"\nversion = "0.1.0"\n',
        layout="flat",
        pkg_name="DemoPkg",
    )
    by_name = initialization_manage.detect_python_layout(r_upper)
    assert by_name == {
        "cov_target": "DemoPkg",
        "sources": ["DemoPkg"],
        "detection_source": "project_name",
    }
    by_cov = initialization_manage.detect_python_layout(r_upper, cov_target="DemoPkg")
    assert by_cov == {
        "cov_target": "DemoPkg",
        "sources": ["DemoPkg"],
        "detection_source": "explicit_cov_target",
    }

    # RF-002: Hyphenated directory in coverage_config / src_single_package fails closed cleanly
    r_hyphen = _make_python_repo(
        tmp_path / "hyphen-pkg",
        pyproject_text=(
            '[project]\nname = "other"\nversion = "0.1.0"\n'
            '[tool.coverage.run]\nsource = ["src/my-pkg"]\n'
        ),
        layout="src",
        pkg_name="my-pkg",
    )
    with pytest.raises(AiflowError) as cov_hyphen:
        initialization_manage.detect_python_layout(r_hyphen)
    assert cov_hyphen.value.code == "INITIALIZATION_PYTHON_LAYOUT_AMBIGUOUS"

    (r_hyphen / "pyproject.toml").write_text(
        '[project]\nname = "other"\nversion = "0.1.0"\n',
        encoding="utf-8",
    )
    with pytest.raises(AiflowError) as src_hyphen:
        initialization_manage.detect_python_layout(r_hyphen)
    assert src_hyphen.value.code == "INITIALIZATION_PYTHON_LAYOUT_AMBIGUOUS"

    # RF-002: Non-table tool/project entries do not raise AttributeError
    (r_hyphen / "pyproject.toml").write_text(
        'project = "not-a-table"\n',
        encoding="utf-8",
    )
    with pytest.raises(AiflowError) as bad_project:
        initialization_manage.detect_python_layout(r_hyphen)
    assert bad_project.value.code == "INITIALIZATION_TARGET_PROFILE_UNSUPPORTED"

    r_non_table_tool = _make_python_repo(
        tmp_path / "non-table-tool",
        pyproject_text='[project]\nname = "demo-pkg"\nversion = "0.1.0"\ntool = "not-a-table"\n',
    )
    resolved_tool = initialization_manage.detect_python_layout(r_non_table_tool)
    assert resolved_tool["sources"] == ["src/demo_pkg"]


def test_force_alone_still_blocks_history_and_symlink_or_concurrent_agents_edits_fail_closed(
    repo: Path, seed_bundle: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # RF-005: --force alone NEVER bypasses history guard
    (repo / "AGENTS.md").write_text("# Owner Rules\n", encoding="utf-8")
    fixture_git(repo, "add", "AGENTS.md")
    fixture_git(repo, "commit", "-m", "add owner agents")
    initialization_manage.install_initialization(repo, bundle_root=seed_bundle, with_agents=True)
    task_file = repo / ".ai" / "tasks" / "TASK-0001" / "task.yaml"
    task_file.parent.mkdir(parents=True)
    task_file.write_text("task_id: TASK-0001\n", encoding="utf-8")
    before = snapshot_tree(repo)

    with pytest.raises(AiflowError) as force_history:
        initialization_manage.uninstall_initialization(repo, force=True)
    assert force_history.value.code == "INITIALIZATION_UNINSTALL_BLOCKED"
    assert any(
        r["code"] == "history_present" for r in force_history.value.details["blocked_reasons"]
    )
    assert snapshot_tree(repo) == before

    # RF-005: Symlink/reparse point inside .ai/tasks rejected by preflight with zero deletion
    real_validate = initialization_manage.validate_plain_path

    def fake_link_on_task(path: Path, *, directory: bool | None = None) -> os.stat_result:
        if path.name == "task.yaml":
            raise AiflowError("link", code="INITIALIZATION_PATH_LINK")
        return real_validate(path, directory=directory)

    monkeypatch.setattr(initialization_manage, "validate_plain_path", fake_link_on_task)
    with pytest.raises(AiflowError) as link_err:
        initialization_manage.uninstall_initialization(repo, purge_history=True)
    assert link_err.value.code == "INITIALIZATION_PATH_LINK"
    assert snapshot_tree(repo) == before
    monkeypatch.setattr(initialization_manage, "validate_plain_path", real_validate)

    # RF-003: Concurrent edit to AGENTS.md before uninstall write-back is rejected
    real_unlink = initialization_manage._safe_unlink
    mutated_once = {"done": False}

    def mutate_agents_mid_uninstall(root: Path, relative: str) -> None:
        real_unlink(root, relative)
        if not mutated_once["done"] and relative == ".ai/init-state.json":
            mutated_once["done"] = True
            (root / "AGENTS.md").write_text("# concurrent owner edit\n", encoding="utf-8")

    monkeypatch.setattr(initialization_manage, "_safe_unlink", mutate_agents_mid_uninstall)
    with pytest.raises(AiflowError) as changed_err:
        initialization_manage.uninstall_initialization(repo, purge_history=True)
    assert changed_err.value.code == "INITIALIZATION_READ_CHANGED"
    assert (repo / "AGENTS.md").read_text(encoding="utf-8") == "# concurrent owner edit\n"
    monkeypatch.setattr(initialization_manage, "_safe_unlink", real_unlink)

    # RF-003: Concurrent edit to AGENTS.md during install append is rejected
    real_apply = initialization_manage.apply_initialization

    def mutate_agents_mid_install(*args: Any, **kwargs: Any) -> dict[str, Any]:
        res = real_apply(*args, **kwargs)
        (repo / "AGENTS.md").write_text("# changed during apply\n", encoding="utf-8")
        return res

    monkeypatch.setattr(initialization_manage, "apply_initialization", mutate_agents_mid_install)
    with pytest.raises(AiflowError) as install_changed:
        initialization_manage.install_initialization(
            repo, bundle_root=seed_bundle, with_agents=True
        )
    assert install_changed.value.code == "INITIALIZATION_READ_CHANGED"
    assert (repo / "AGENTS.md").read_text(encoding="utf-8") == "# changed during apply\n"
    monkeypatch.setattr(initialization_manage, "apply_initialization", real_apply)

    # RF-003: os.mkdir OSError in _apply_managed_ci is mapped to INITIALIZATION_WRITE_FAILED
    def failing_mkdir(_path: Path) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(initialization_manage.os, "mkdir", failing_mkdir)
    with pytest.raises(AiflowError) as mkdir_err:
        initialization_manage._apply_managed_ci(repo)
    assert mkdir_err.value.code == "INITIALIZATION_WRITE_FAILED"


@pytest.mark.contract
def test_external_python_ci_example_matches_managed_template_body() -> None:
    example_path = ROOT / "examples" / "adoption" / "external-python-ci.yml"
    normalized = example_path.read_bytes().decode("utf-8").replace("\r\n", "\n")
    lines = normalized.splitlines(keepends=True)

    body_start = 0
    while body_start < len(lines) and (
        lines[body_start].startswith("#") or lines[body_start].strip() == ""
    ):
        body_start += 1
    assert body_start > 0

    example_body = "".join(lines[body_start:])
    assert example_body == initialization_manage.EXTERNAL_PYTHON_CI_BODY

    rendered = initialization_manage.render_managed_ci_workflow().decode("utf-8")
    header, rendered_body = rendered.split("\n", 1)
    assert header.startswith("# Managed by aiflow init install (template: external-python-ci-v1,")
    assert rendered_body == example_body

    parsed = yaml.safe_load(example_body)
    assert isinstance(parsed, dict)
    assert parsed["name"] == "ai-flow-python-gate"
    assert "ai-flow-gate" in parsed["jobs"]


# --- upgrade_initialization ---


def _canonical_bytes(value: object) -> bytes:
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), allow_nan=False, ensure_ascii=False
    ).encode("utf-8")


def _sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _rewrite_consistent_installed_state(
    target: Path,
    *,
    cli_version: str | None = None,
    bundle_version: str | None = None,
    drop_resource: str | None = None,
) -> None:
    """Rewrite .ai/ metadata consistently to simulate an installation from an older CLI/bundle."""
    state_path = target / ".ai" / "init-state.json"
    review_path = target / ".ai" / "policy-review.json"
    complete_path = target / ".ai" / "init-complete.json"
    state = json.loads(state_path.read_text(encoding="utf-8"))
    review = json.loads(review_path.read_text(encoding="utf-8"))

    if cli_version is not None:
        state["bundle"]["cli_version"] = cli_version
    if bundle_version is not None:
        state["bundle"]["bundle_version"] = bundle_version

    new_objects: list[dict[str, Any]] = []
    resource_hashes: dict[str, str] = {}
    for row in state["objects"]:
        rel = row["path"]
        if drop_resource is not None and rel == drop_resource:
            continue
        if rel.startswith((".ai/policy/", ".ai/schemas/", ".ai/templates/")):
            data = (target / rel).read_bytes()
            sha = _sha256_hex(data)
            row = {**row, "size": len(data), "sha256": sha}
            resource_hashes[rel.removeprefix(".ai/")] = sha
        new_objects.append(row)
    state["objects"] = new_objects
    state["policy"]["files"] = [
        {
            "path": row["path"].removeprefix(".ai/"),
            "size": row["size"],
            "sha256": row["sha256"],
        }
        for row in new_objects
        if row["path"].startswith(".ai/policy/")
    ]
    review["policies"] = [
        {"path": item["path"], "sha256": item["sha256"]} for item in state["policy"]["files"]
    ]
    review_bytes = _canonical_bytes(review)
    state["policy_review_sha256"] = _sha256_hex(review_bytes)
    state_bytes = _canonical_bytes(state)
    complete_bytes = _canonical_bytes(
        {
            "schema_version": "1.0",
            "kind": "aiflow-init-complete",
            "repository_id": state["repository_id"],
            "preview_sha256": state["preview_sha256"],
            "state_sha256": _sha256_hex(state_bytes),
            "policy_review_sha256": _sha256_hex(review_bytes),
            "resources_sha256": _sha256_hex(_canonical_bytes(resource_hashes)),
        }
    )
    review_path.write_bytes(review_bytes)
    state_path.write_bytes(state_bytes)
    complete_path.write_bytes(complete_bytes)


def _write_node_policy_dir(directory: Path, revision: int) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    for filename, document in node_documents(revision).items():
        (directory / filename).write_text(
            yaml.safe_dump(document, sort_keys=False), encoding="utf-8", newline="\n"
        )
    return directory


def test_upgrade_rejects_missing_unmanaged_partial_corrupted_and_invalid_options(
    repo: Path, seed_bundle: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Missing .ai/ -> NOT_INSTALLED with zero writes
    before = snapshot_tree(repo)
    with pytest.raises(AiflowError) as not_installed:
        initialization_manage.upgrade_initialization(repo, bundle_root=seed_bundle)
    assert not_installed.value.code == "INITIALIZATION_NOT_INSTALLED"
    assert snapshot_tree(repo) == before

    # Unmanaged .ai/ (including a harness-model-style .ai/ layout without init markers)
    # is rejected even with --force / --dry-run
    (repo / ".ai" / "policy").mkdir(parents=True)
    (repo / ".ai" / "schemas").mkdir(parents=True)
    (repo / ".ai" / "templates").mkdir(parents=True)
    (repo / ".ai" / "repository-id").write_text("legacy\n", encoding="utf-8")
    for kwargs in ({"dry_run": True}, {"force": True}):
        with pytest.raises(AiflowError) as unmanaged:
            initialization_manage.upgrade_initialization(repo, bundle_root=seed_bundle, **kwargs)
        assert unmanaged.value.code == "INITIALIZATION_UNMANAGED_INSTALLATION"
        # Source checkout ROOT is also rejected fail-closed (either unmanaged .ai/ locally
        # or INIT_GIT_CONFIG_UNSUPPORTED when CI actions/checkout writes extra git config headers)
        with pytest.raises(AiflowError) as self_repo:
            initialization_manage.upgrade_initialization(ROOT, bundle_root=seed_bundle, **kwargs)
        assert self_repo.value.code in {
            "INITIALIZATION_UNMANAGED_INSTALLATION",
            "INIT_GIT_CONFIG_UNSUPPORTED",
        }
    shutil.rmtree(repo / ".ai")

    # Option validation errors
    with pytest.raises(AiflowError) as bad_rev:
        initialization_manage.upgrade_initialization(
            repo, bundle_root=seed_bundle, reviewer="bad:rev"
        )
    assert bad_rev.value.code == "INITIALIZATION_POLICY_REVIEW_INVALID"
    with pytest.raises(AiflowError) as bad_prof:
        initialization_manage.upgrade_initialization(
            repo, bundle_root=seed_bundle, profile="unknown-v1"
        )
    assert bad_prof.value.code == "INITIALIZATION_PROFILE_UNSUPPORTED"
    with pytest.raises(AiflowError) as opt_conflict:
        initialization_manage.upgrade_initialization(
            repo,
            bundle_root=seed_bundle,
            policy_directory=seed_bundle / "policy",
            cov_target="demo_pkg",
        )
    assert opt_conflict.value.code == "INITIALIZATION_OPTIONS_CONFLICT"

    # Install cleanly, then test partial & corrupted rejections (never bypassed by --force)
    initialization_manage.install_initialization(repo, bundle_root=seed_bundle)
    original_uuid = (repo / ".ai" / "repository-id").read_text(encoding="utf-8").strip()

    # Cross-ecosystem profile switch rejected
    with pytest.raises(AiflowError) as mismatch:
        initialization_manage.upgrade_initialization(
            repo,
            bundle_root=seed_bundle,
            profile="agent-bridge-node@1",
            policy_directory=seed_bundle / "policy",
        )
    assert mismatch.value.code == "INITIALIZATION_PROFILE_MISMATCH"

    # Pending marker present -> INSTALLATION_INCOMPLETE even with --force
    pending_path = repo / ".ai" / ".repository-id.pending"
    pending_path.write_text(original_uuid + "\n", encoding="utf-8")
    with pytest.raises(AiflowError) as pending_err:
        initialization_manage.upgrade_initialization(repo, bundle_root=seed_bundle, force=True)
    assert pending_err.value.code == "INITIALIZATION_INSTALLATION_INCOMPLETE"
    pending_path.unlink()

    # Missing init-complete.json -> INSTALLATION_INCOMPLETE
    complete_path = repo / ".ai" / "init-complete.json"
    saved_complete = complete_path.read_bytes()
    complete_path.unlink()
    with pytest.raises(AiflowError) as missing_complete:
        initialization_manage.upgrade_initialization(repo, bundle_root=seed_bundle, force=True)
    assert missing_complete.value.code == "INITIALIZATION_INSTALLATION_INCOMPLETE"
    complete_path.write_bytes(saved_complete)

    # Missing recorded resource file -> INSTALLATION_INCOMPLETE
    spec_path = repo / ".ai" / "templates" / "spec.md"
    saved_spec = spec_path.read_bytes()
    spec_path.unlink()
    with pytest.raises(AiflowError) as missing_res:
        initialization_manage.upgrade_initialization(repo, bundle_root=seed_bundle, force=True)
    assert missing_res.value.code == "INITIALIZATION_INSTALLATION_INCOMPLETE"
    spec_path.write_bytes(saved_spec)

    # Identity mismatch -> IDENTITY_INVALID
    id_path = repo / ".ai" / "repository-id"
    saved_id = id_path.read_bytes()
    id_path.write_text("00000000-0000-4000-8000-000000000000\n", encoding="utf-8")
    with pytest.raises(AiflowError) as id_err:
        initialization_manage.upgrade_initialization(repo, bundle_root=seed_bundle, force=True)
    assert id_err.value.code == "INITIALIZATION_IDENTITY_INVALID"
    id_path.write_bytes(saved_id)

    # Corrupt init-complete.json JSON & schema variants -> INSTALLATION_STATE_INVALID
    complete_path.write_text("{corrupt", encoding="utf-8")
    with pytest.raises(AiflowError) as bad_comp_json:
        initialization_manage.upgrade_initialization(repo, bundle_root=seed_bundle, force=True)
    assert bad_comp_json.value.code == "INITIALIZATION_INSTALLATION_STATE_INVALID"
    complete_obj = json.loads(saved_complete.decode("utf-8"))
    complete_path.write_bytes(
        _canonical_bytes({**complete_obj, "repository_id": "00000000-0000-4000-8000-000000000000"})
    )
    with pytest.raises(AiflowError) as bad_comp_id:
        initialization_manage.upgrade_initialization(repo, bundle_root=seed_bundle, force=True)
    assert bad_comp_id.value.code == "INITIALIZATION_INSTALLATION_STATE_INVALID"
    complete_path.write_bytes(saved_complete)

    # Corrupt init-state.json variants -> INSTALLATION_STATE_INVALID
    state_path = repo / ".ai" / "init-state.json"
    saved_state = state_path.read_bytes()
    orig_state = json.loads(saved_state.decode("utf-8"))
    state_path.write_text("{corrupt", encoding="utf-8")
    with pytest.raises(AiflowError) as bad_state_json:
        initialization_manage.upgrade_initialization(repo, bundle_root=seed_bundle, force=True)
    assert bad_state_json.value.code == "INITIALIZATION_INSTALLATION_STATE_INVALID"

    for mutated in (
        {**orig_state, "kind": "wrong"},
        {**orig_state, "repository_id": "not-a-uuid"},
        {**orig_state, "repository_id": "00000000-0000-1000-8000-000000000000"},
        {**orig_state, "bundle": {"cli_version": ""}},
        {**orig_state, "policy": {"policy_version": ""}},
        {**orig_state, "objects": ["bad"]},
        {**orig_state, "objects": [{"path": "pyproject.toml", "type": "file"}]},
        {**orig_state, "objects": [{"path": ".ai", "type": "file"}]},
        {**orig_state, "objects": [{"path": ".ai/policy/routing.yaml", "type": "file"}]},
        {**orig_state, "objects": [{"path": ".ai/init-state.json", "type": "directory"}]},
        {**orig_state, "objects": []},
        {**orig_state, "policy": {**orig_state["policy"], "files": []}},
    ):
        state_path.write_bytes(_canonical_bytes(mutated))
        with pytest.raises(AiflowError) as state_err:
            initialization_manage.upgrade_initialization(repo, bundle_root=seed_bundle, force=True)
        assert state_err.value.code == "INITIALIZATION_INSTALLATION_STATE_INVALID"
    state_path.write_bytes(saved_state)

    # Temp directory resolving inside target repository is rejected
    inside_tmp = repo / ".tmp_upgrade"
    inside_tmp.mkdir()
    real_tempdir = tempfile.TemporaryDirectory

    def fake_tempdir(*_args: Any, **_kwargs: Any) -> tempfile.TemporaryDirectory[str]:
        return real_tempdir(dir=inside_tmp)

    monkeypatch.setattr(initialization_manage.tempfile, "TemporaryDirectory", fake_tempdir)
    with pytest.raises(AiflowError) as tmp_inside:
        initialization_manage.upgrade_initialization(repo, bundle_root=seed_bundle)
    assert tmp_inside.value.code == "INITIALIZATION_TEMP_DIR_INSIDE_TARGET"


def test_upgrade_idempotent_up_to_date_and_older_version_preserves_uuid_history_unknown_and_crlf(
    repo: Path, seed_bundle: Path
) -> None:
    installed = initialization_manage.install_initialization(
        repo, bundle_root=seed_bundle, with_agents=True, with_ci=True
    )
    original_uuid = installed["repository_id"]

    # Create task history, mutation history, and unknown files/dirs inside .ai/
    task_file = repo / ".ai" / "tasks" / "TASK-0001" / "task.yaml"
    task_file.parent.mkdir(parents=True)
    task_file.write_text("task_id: TASK-0001\n", encoding="utf-8")
    mut_file = repo / ".ai" / "mutations" / "MUT-0001" / "meta.json"
    mut_file.parent.mkdir(parents=True)
    mut_file.write_text('{"id":"MUT-0001"}\n', encoding="utf-8")
    unknown_file = repo / ".ai" / "custom-note.txt"
    unknown_file.write_text("keep me\n", encoding="utf-8")
    unknown_dir = repo / ".ai" / "custom_dir"
    unknown_dir.mkdir()
    (unknown_dir / "data.txt").write_text("preserve dir\n", encoding="utf-8")

    # Already current -> up_to_date with zero writes for both dry_run and real run
    before_current = snapshot_tree(repo)
    for dry in (True, False):
        up_to_date = initialization_manage.upgrade_initialization(
            repo, bundle_root=seed_bundle, dry_run=dry
        )
        assert up_to_date["status"] == "up_to_date"
        assert up_to_date["dry_run"] is dry
        assert up_to_date["repository_id"] == original_uuid
        assert up_to_date["updated_files"] == []
        assert up_to_date["added_files"] == []
        assert up_to_date["modified_managed_files"] == []
        assert up_to_date["blocked_reasons"] == []
        assert up_to_date["self_generated"] is True
        assert up_to_date["independent_approval"] is False
        assert ".ai/repository-id" in up_to_date["preserved"]
        assert ".ai/tasks" in up_to_date["preserved"]
        assert ".ai/mutations" in up_to_date["preserved"]
        assert ".ai/custom-note.txt" in up_to_date["preserved"]
        assert ".ai/custom_dir" in up_to_date["preserved"]
        assert snapshot_tree(repo) == before_current

    # Simulate an older self-consistent installation (old CLI/bundle, old spec.md,
    # old managed AGENTS.md block with CRLF + owner header/footer, old managed CI with CRLF)
    (repo / ".ai" / "templates" / "spec.md").write_text("# Old Spec Template\n", encoding="utf-8")
    _rewrite_consistent_installed_state(repo, cli_version="0.3.3", bundle_version="0.9.0")

    old_agents_body = "## Old AI Flow Rules\n- Old bullet.\n"
    old_agents_sha = _sha256_hex(old_agents_body.encode("utf-8"))
    (repo / "AGENTS.md").write_bytes(
        (
            "# Owner Header\r\n\r\n"
            f"<!-- BEGIN AIFLOW:MANAGED-RULES v1 sha256={old_agents_sha} -->\r\n"
            "## Old AI Flow Rules\r\n- Old bullet.\r\n"
            "<!-- END AIFLOW:MANAGED-RULES -->\r\n\r\n"
            "# Owner Footer\r\n"
        ).encode("utf-8")
    )
    old_ci_body = "name: ai-flow-python-gate\njobs: {}\n"
    old_ci_sha = _sha256_hex(old_ci_body.encode("utf-8"))
    (repo / ".github" / "workflows" / "ai-flow-python-gate.yml").write_bytes(
        (
            f"# Managed by aiflow init install "
            f"(template: external-python-ci-v1, sha256: {old_ci_sha})\r\n"
            "name: ai-flow-python-gate\r\njobs: {}\r\n"
        ).encode("utf-8")
    )

    before_upgrade = snapshot_tree(repo)
    plan = initialization_manage.upgrade_initialization(repo, bundle_root=seed_bundle, dry_run=True)
    assert snapshot_tree(repo) == before_upgrade
    assert plan["status"] == "ready"
    assert plan["dry_run"] is True
    assert plan["repository_id"] == original_uuid
    assert plan["previous_bundle"]["cli_version"] == "0.3.3"
    assert plan["target_bundle"]["cli_version"] == CLI_VERSION
    assert plan["added_files"] == []
    assert plan["modified_managed_files"] == []
    assert set(plan["updated_files"]) == {
        ".ai/init-complete.json",
        ".ai/init-state.json",
        ".ai/policy-review.json",
        ".ai/templates/spec.md",
        "AGENTS.md",
        ".github/workflows/ai-flow-python-gate.yml",
    }

    upgraded = initialization_manage.upgrade_initialization(repo, bundle_root=seed_bundle)
    assert upgraded["status"] == "upgraded"
    assert upgraded["dry_run"] is False
    assert upgraded["repository_id"] == original_uuid
    assert upgraded["updated_files"] == plan["updated_files"]
    assert (repo / ".ai" / "repository-id").read_text(encoding="utf-8") == original_uuid + "\n"
    assert task_file.read_text(encoding="utf-8") == "task_id: TASK-0001\n"
    assert mut_file.read_text(encoding="utf-8") == '{"id":"MUT-0001"}\n'
    assert unknown_file.read_text(encoding="utf-8") == "keep me\n"
    assert (unknown_dir / "data.txt").read_text(encoding="utf-8") == "preserve dir\n"

    # AGENTS.md preserves CRLF and owner header/footer verbatim while updating managed block
    upgraded_agents = (repo / "AGENTS.md").read_bytes()
    assert upgraded_agents.startswith(b"# Owner Header\r\n\r\n<!-- BEGIN AIFLOW:MANAGED-RULES v1 ")
    assert upgraded_agents.endswith(b"<!-- END AIFLOW:MANAGED-RULES -->\r\n\r\n# Owner Footer\r\n")
    assert b"## AI Flow Governance\r\n" in upgraded_agents
    assert (
        repo / ".github" / "workflows" / "ai-flow-python-gate.yml"
    ).read_bytes() == initialization_manage.render_managed_ci_workflow()

    # Second run is strictly idempotent up_to_date with zero writes
    after_first = snapshot_tree(repo)
    second = initialization_manage.upgrade_initialization(repo, bundle_root=seed_bundle)
    assert second["status"] == "up_to_date"
    assert snapshot_tree(repo) == after_first

    # Removing the extra unknown objects leaves an installation that passes inspect_initialization
    unknown_file.unlink()
    shutil.rmtree(unknown_dir)
    inspected = initialization.inspect_initialization(repo)
    assert inspected["status"] == "complete"
    assert inspected["repository_id"] == original_uuid
    initialization.require_initialization_ready(repo)


def test_upgrade_only_extras_changed_skips_ai_metadata_churn_and_preserves_unmanaged_extras(
    repo: Path, seed_bundle: Path
) -> None:
    initialization_manage.install_initialization(repo, bundle_root=seed_bundle)

    # Unmanaged AGENTS.md & CI workflow are preserved untouched and do not block upgrade
    (repo / "AGENTS.md").write_text("# Custom Owner Agents\n", encoding="utf-8")
    ci_path = repo / ".github" / "workflows" / "ai-flow-python-gate.yml"
    ci_path.parent.mkdir(parents=True)
    ci_path.write_text("name: custom-ci\n", encoding="utf-8")
    before = snapshot_tree(repo)
    res = initialization_manage.upgrade_initialization(repo, bundle_root=seed_bundle)
    assert res["status"] == "up_to_date"
    assert "AGENTS.md" in res["preserved"]
    assert ".github/workflows/ai-flow-python-gate.yml" in res["preserved"]
    assert snapshot_tree(repo) == before

    # Replace AGENTS.md with an older valid managed block while .ai/ is already current
    old_body = "## Legacy Managed Block\n"
    old_sha = _sha256_hex(old_body.encode("utf-8"))
    (repo / "AGENTS.md").write_text(
        f"<!-- BEGIN AIFLOW:MANAGED-RULES v1 sha256={old_sha} -->\n"
        f"{old_body}"
        "<!-- END AIFLOW:MANAGED-RULES -->\n",
        encoding="utf-8",
    )
    meta_before = {
        rel: (repo / rel).read_bytes()
        for rel in (".ai/init-state.json", ".ai/policy-review.json", ".ai/init-complete.json")
    }
    upgraded = initialization_manage.upgrade_initialization(repo, bundle_root=seed_bundle)
    assert upgraded["status"] == "upgraded"
    assert upgraded["updated_files"] == ["AGENTS.md"]
    for rel, expected_bytes in meta_before.items():
        assert (repo / rel).read_bytes() == expected_bytes
        assert rel in upgraded["unchanged_files"]


def test_upgrade_subset_older_install_adds_new_schema_and_blocks_unknown_target_conflict(
    repo: Path, seed_bundle: Path
) -> None:
    initialization_manage.install_initialization(repo, bundle_root=seed_bundle)
    target_schema = ".ai/schemas/observation.schema.json"
    schema_path = repo / target_schema
    expected_schema_bytes = schema_path.read_bytes()

    # Simulate an older installation that never had observation.schema.json
    schema_path.unlink()
    _rewrite_consistent_installed_state(repo, cli_version="0.3.3", drop_resource=target_schema)

    # Unknown user file occupying the new managed target path blocks EVEN under --force
    schema_path.write_text('{"owner":"custom"}\n', encoding="utf-8")
    before_conflict = snapshot_tree(repo)
    dry_conflict = initialization_manage.upgrade_initialization(
        repo, bundle_root=seed_bundle, dry_run=True, force=True
    )
    assert dry_conflict["status"] == "blocked"
    assert dry_conflict["blocked_reasons"][0]["code"] == "unknown_target_conflict"
    assert target_schema in dry_conflict["preserved"]
    assert snapshot_tree(repo) == before_conflict

    with pytest.raises(AiflowError) as hard_conflict:
        initialization_manage.upgrade_initialization(repo, bundle_root=seed_bundle, force=True)
    assert hard_conflict.value.code == "INITIALIZATION_UPGRADE_BLOCKED"
    assert snapshot_tree(repo) == before_conflict

    # Removing the colliding user file allows clean upgrade adding the new schema
    schema_path.unlink()
    upgraded = initialization_manage.upgrade_initialization(repo, bundle_root=seed_bundle)
    assert upgraded["status"] == "upgraded"
    assert upgraded["added_files"] == [target_schema]
    assert upgraded["modified_managed_files"] == []
    assert schema_path.read_bytes() == expected_schema_bytes
    assert initialization.inspect_initialization(repo)["status"] == "complete"


def test_upgrade_blocks_local_modifications_allows_force_and_hard_blocks_corrupted_markers(
    repo: Path, seed_bundle: Path
) -> None:
    installed = initialization_manage.install_initialization(
        repo, bundle_root=seed_bundle, with_agents=True, with_ci=True
    )
    original_uuid = installed["repository_id"]

    # Locally modify a policy file, all 3 metadata files (valid schema, modified bytes/hashes),
    # managed AGENTS.md block body, and managed CI body
    policy_path = repo / ".ai" / "policy" / "hard-rules.yaml"
    policy_path.write_text(policy_path.read_text(encoding="utf-8") + "# local\n", encoding="utf-8")
    state_path = repo / ".ai" / "init-state.json"
    state_path.write_text(
        json.dumps(json.loads(state_path.read_text(encoding="utf-8")), indent=2), encoding="utf-8"
    )
    review_path = repo / ".ai" / "policy-review.json"
    review_obj = json.loads(review_path.read_text(encoding="utf-8"))
    review_obj["reviewer"] = "local-edit"
    review_path.write_bytes(_canonical_bytes(review_obj))
    complete_path = repo / ".ai" / "init-complete.json"
    complete_path.write_text(
        json.dumps(json.loads(complete_path.read_text(encoding="utf-8")), indent=2),
        encoding="utf-8",
    )
    agents_path = repo / "AGENTS.md"
    agents_path.write_text(
        agents_path.read_text(encoding="utf-8").replace("AI Flow Governance", "Local Edit"),
        encoding="utf-8",
    )
    ci_path = repo / ".github" / "workflows" / "ai-flow-python-gate.yml"
    ci_path.write_text(ci_path.read_text(encoding="utf-8") + "# tweak\n", encoding="utf-8")

    expected_modified = {
        ".ai/init-complete.json",
        ".ai/init-state.json",
        ".ai/policy-review.json",
        ".ai/policy/hard-rules.yaml",
        "AGENTS.md",
        ".github/workflows/ai-flow-python-gate.yml",
    }
    before = snapshot_tree(repo)
    dry_blocked = initialization_manage.upgrade_initialization(
        repo, bundle_root=seed_bundle, dry_run=True
    )
    assert dry_blocked["status"] == "blocked"
    assert set(dry_blocked["modified_managed_files"]) == expected_modified
    assert dry_blocked["blocked_reasons"][0]["code"] == "modified_managed_files"
    assert snapshot_tree(repo) == before

    with pytest.raises(AiflowError) as blocked:
        initialization_manage.upgrade_initialization(repo, bundle_root=seed_bundle)
    assert blocked.value.code == "INITIALIZATION_UPGRADE_BLOCKED"
    assert set(blocked.value.details["modified_managed_files"]) == expected_modified
    assert snapshot_tree(repo) == before

    # --force overwrites locally modified managed files cleanly and preserves UUID
    forced = initialization_manage.upgrade_initialization(repo, bundle_root=seed_bundle, force=True)
    assert forced["status"] == "upgraded"
    assert forced["force"] is True
    assert forced["repository_id"] == original_uuid
    assert initialization.inspect_initialization(repo)["status"] == "complete"
    assert agents_path.read_text(encoding="utf-8") == (
        initialization_manage.render_managed_agents_block()
    )
    assert ci_path.read_bytes() == initialization_manage.render_managed_ci_workflow()

    # Corrupted AGENTS markers & corrupted CI header block EVEN with --force (zero writes)
    agents_path.write_text(
        "<!-- BEGIN AIFLOW:MANAGED-RULES v1 sha256=bad -->\nbroken\n", encoding="utf-8"
    )
    ci_path.write_text("# Managed by aiflow init install (corrupted)\nname: x\n", encoding="utf-8")
    before_corrupt = snapshot_tree(repo)

    dry_corrupt = initialization_manage.upgrade_initialization(
        repo, bundle_root=seed_bundle, dry_run=True, force=True
    )
    assert dry_corrupt["status"] == "blocked"
    assert {item["code"] for item in dry_corrupt["blocked_reasons"]} == {
        "agents_markers_corrupted",
        "ci_header_corrupted",
    }
    assert snapshot_tree(repo) == before_corrupt

    with pytest.raises(AiflowError) as corrupt_err:
        initialization_manage.upgrade_initialization(repo, bundle_root=seed_bundle, force=True)
    assert corrupt_err.value.code == "INITIALIZATION_UPGRADE_BLOCKED"
    assert snapshot_tree(repo) == before_corrupt


def test_upgrade_preflight_links_case_conflicts_scan_limits_and_concurrent_races(
    repo: Path, seed_bundle: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    initialization_manage.install_initialization(repo, bundle_root=seed_bundle, with_agents=True)
    (repo / ".ai" / "templates" / "spec.md").write_text("# Old\n", encoding="utf-8")
    _rewrite_consistent_installed_state(repo, cli_version="0.3.3")

    # Hardlink inside .ai/ rejected before any write even with --force
    outside = repo / "outside.txt"
    outside.write_text("hardlink\n", encoding="utf-8")
    linked = repo / ".ai" / "hardlinked.txt"
    os.link(outside, linked)
    before = snapshot_tree(repo)
    with pytest.raises(AiflowError) as hl_err:
        initialization_manage.upgrade_initialization(repo, bundle_root=seed_bundle, force=True)
    assert hl_err.value.code == "INITIALIZATION_PATH_TYPE"
    assert snapshot_tree(repo) == before
    linked.unlink()
    outside.unlink()

    # Runtime directory case-variant (.ai/TASKS) triggers INSTALLATION_CASE_CONFLICT
    tasks_upper = repo / ".ai" / "TASKS"
    tasks_upper.mkdir()
    with pytest.raises(AiflowError) as case_err:
        initialization_manage.upgrade_initialization(repo, bundle_root=seed_bundle)
    assert case_err.value.code == "INITIALIZATION_INSTALLATION_CASE_CONFLICT"
    tasks_upper.rmdir()

    # Managed file replaced by directory -> PATH_TYPE
    spec_path = repo / ".ai" / "templates" / "spec.md"
    saved_spec = spec_path.read_bytes()
    spec_path.unlink()
    spec_path.mkdir()
    with pytest.raises(AiflowError) as dir_as_file:
        initialization_manage.upgrade_initialization(repo, bundle_root=seed_bundle, force=True)
    assert dir_as_file.value.code == "INITIALIZATION_PATH_TYPE"
    spec_path.rmdir()
    spec_path.write_bytes(saved_spec)

    # Managed directory replaced by regular file -> PATH_TYPE
    templates_dir = repo / ".ai" / "templates"
    shutil.rmtree(templates_dir)
    templates_dir.write_text("not a dir\n", encoding="utf-8")
    with pytest.raises(AiflowError) as file_as_dir:
        initialization_manage.upgrade_initialization(repo, bundle_root=seed_bundle, force=True)
    assert file_as_dir.value.code == "INITIALIZATION_PATH_TYPE"
    templates_dir.unlink()
    templates_dir.mkdir()
    spec_path.write_bytes(saved_spec)

    # Scan limit guard -> INITIALIZATION_INVENTORY_TOO_LARGE
    monkeypatch.setattr(initialization_manage, "MAX_PURGE_ENTRIES", 5)
    with pytest.raises(AiflowError) as limit_err:
        initialization_manage.upgrade_initialization(repo, bundle_root=seed_bundle, dry_run=True)
    assert limit_err.value.code == "INITIALIZATION_INVENTORY_TOO_LARGE"
    monkeypatch.setattr(initialization_manage, "MAX_PURGE_ENTRIES", 50_000)

    # Symlink/reparse point preflight failure leaves zero writes
    real_validate = initialization_manage.validate_plain_path

    def fake_link_on_routing(path: Path, *, directory: bool | None = None) -> os.stat_result:
        if path.name == "routing.yaml":
            raise AiflowError("link", code="INITIALIZATION_PATH_LINK")
        return real_validate(path, directory=directory)

    monkeypatch.setattr(initialization_manage, "validate_plain_path", fake_link_on_routing)
    with pytest.raises(AiflowError) as link_err:
        initialization_manage.upgrade_initialization(repo, bundle_root=seed_bundle, force=True)
    assert link_err.value.code == "INITIALIZATION_PATH_LINK"
    monkeypatch.setattr(initialization_manage, "validate_plain_path", real_validate)

    # Race failure in _atomic_replace_file pre-replace validate_plain_path cleans up .aiflow-tmp-*
    validate_calls = {"spec": 0}

    def fail_on_replace_recheck(path: Path, *, directory: bool | None = None) -> os.stat_result:
        if path.name == "spec.md":
            validate_calls["spec"] += 1
            if validate_calls["spec"] == 2:
                raise AiflowError("swapped to link", code="INITIALIZATION_PATH_LINK")
        return real_validate(path, directory=directory)

    monkeypatch.setattr(initialization_manage, "validate_plain_path", fail_on_replace_recheck)
    with pytest.raises(AiflowError) as replace_race:
        initialization_manage._atomic_replace_file(spec_path, b"new\n")
    assert replace_race.value.code == "INITIALIZATION_PATH_LINK"
    assert not list((repo / ".ai" / "templates").glob(".aiflow-tmp-*"))
    monkeypatch.setattr(initialization_manage, "validate_plain_path", real_validate)

    # Concurrent edit detected before write-back -> INITIALIZATION_READ_CHANGED
    real_replace = initialization_manage._atomic_replace_file
    mutated = {"done": False}

    def mutate_state_during_upgrade(path: Path, data: bytes) -> None:
        real_replace(path, data)
        if not mutated["done"] and path.name == "spec.md":
            mutated["done"] = True
            (repo / ".ai" / "policy-review.json").write_text(
                '{"concurrent":true}', encoding="utf-8"
            )

    monkeypatch.setattr(initialization_manage, "_atomic_replace_file", mutate_state_during_upgrade)
    with pytest.raises(AiflowError) as conc_err:
        initialization_manage.upgrade_initialization(repo, bundle_root=seed_bundle)
    assert conc_err.value.code == "INITIALIZATION_READ_CHANGED"
    monkeypatch.setattr(initialization_manage, "_atomic_replace_file", real_replace)


def test_upgrade_node_profiles_and_cli_dispatch(
    tmp_path: Path,
    repo: Path,
    seed_bundle: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(initialization, "WindowsFilesystem", PortableFilesystem)

    # Build a plain Node repository and install agent-bridge-node@1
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
    fixture_git(node_repo, "commit", "-m", "initial node commit")

    node_v1_policy = _write_node_policy_dir(tmp_path / "node-v1-policy", revision=1)
    node_v2_policy = _write_node_policy_dir(tmp_path / "node-v2-policy", revision=2)

    installed_node = initialization_manage.install_initialization(
        node_repo,
        profile="agent-bridge-node@1",
        bundle_root=seed_bundle,
        policy_directory=node_v1_policy,
    )
    node_uuid = installed_node["repository_id"]

    # Node requires explicit --policy-candidate-root and rejects --cov-target / Python switch
    with pytest.raises(AiflowError) as no_pol:
        initialization_manage.upgrade_initialization(node_repo, bundle_root=seed_bundle)
    assert no_pol.value.code == "INITIALIZATION_NODE_POLICY_REQUIRED"

    with pytest.raises(AiflowError) as node_cov:
        initialization_manage.upgrade_initialization(
            node_repo, bundle_root=seed_bundle, cov_target="pkg"
        )
    assert node_cov.value.code == "INITIALIZATION_OPTIONS_CONFLICT"

    with pytest.raises(AiflowError) as cross_eco:
        initialization_manage.upgrade_initialization(
            node_repo,
            bundle_root=seed_bundle,
            profile="native-python-v1",
            policy_directory=node_v1_policy,
        )
    assert cross_eco.value.code == "INITIALIZATION_PROFILE_MISMATCH"

    # Omitting --profile inherits agent-bridge-node@1; managed Python CI on Node is preserved
    ci_path = node_repo / ".github" / "workflows" / "ai-flow-python-gate.yml"
    ci_path.parent.mkdir(parents=True)
    ci_path.write_bytes(initialization_manage.render_managed_ci_workflow())
    same_node = initialization_manage.upgrade_initialization(
        node_repo, bundle_root=seed_bundle, policy_directory=node_v1_policy
    )
    assert same_node["status"] == "up_to_date"
    assert same_node["profile"] == "agent-bridge-node@1"
    assert ".github/workflows/ai-flow-python-gate.yml" in same_node["preserved"]

    # Explicit Node @1 -> @2 profile upgrade preserves UUID and passes inspect
    upgraded_node = initialization_manage.upgrade_initialization(
        node_repo,
        profile="agent-bridge-node@2",
        bundle_root=seed_bundle,
        policy_directory=node_v2_policy,
    )
    assert upgraded_node["status"] == "upgraded"
    assert upgraded_node["previous_profile"] == "agent-bridge-node@1"
    assert upgraded_node["profile"] == "agent-bridge-node@2"
    assert upgraded_node["policy_version"] == "3.2.0"
    assert upgraded_node["repository_id"] == node_uuid
    assert initialization.inspect_initialization(node_repo)["status"] == "complete"

    # CLI dispatch: dry-run, upgrade, up_to_date, and blocked exit code 1
    initialization_manage.install_initialization(repo, bundle_root=seed_bundle, with_agents=True)
    (repo / ".ai" / "templates" / "spec.md").write_text("# Older\n", encoding="utf-8")
    _rewrite_consistent_installed_state(repo, cli_version="0.3.3")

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
    cli_plan = json.loads(capsys.readouterr().out)
    assert cli_plan["kind"] == "aiflow-init-upgrade"
    assert cli_plan["status"] == "ready"
    assert cli_plan["dry_run"] is True

    assert (
        cli.main(["init", "upgrade", "--target", str(repo), "--bundle-root", str(seed_bundle)]) == 0
    )
    cli_upgraded = json.loads(capsys.readouterr().out)
    assert cli_upgraded["status"] == "upgraded"

    assert (
        cli.main(["init", "upgrade", "--target", str(repo), "--bundle-root", str(seed_bundle)]) == 0
    )
    cli_noop = json.loads(capsys.readouterr().out)
    assert cli_noop["status"] == "up_to_date"

    # Modified file causes CLI non-dry-run to exit 1 with UPGRADE_BLOCKED on stderr
    (repo / ".ai" / "templates" / "spec.md").write_text("# Local Edit\n", encoding="utf-8")
    assert (
        cli.main(["init", "upgrade", "--target", str(repo), "--bundle-root", str(seed_bundle)]) == 1
    )
    captured = capsys.readouterr()
    assert "INITIALIZATION_UPGRADE_BLOCKED" in captured.err or "UPGRADE_BLOCKED" in captured.err

    assert (
        cli.main(
            [
                "init",
                "upgrade",
                "--target",
                str(repo),
                "--bundle-root",
                str(seed_bundle),
                "--force",
            ]
        )
        == 0
    )
    cli_forced = json.loads(capsys.readouterr().out)
    assert cli_forced["status"] == "upgraded"
    assert cli_forced["force"] is True
