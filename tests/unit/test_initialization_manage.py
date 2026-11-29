"""Unit tests for one-step init install, layout detection, and staged safe uninstall."""

from __future__ import annotations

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
from aiflow.resource_bundle import build_bundle
from tests.unit.initialization_helpers import PortableFilesystem, fixture_git, snapshot_tree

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
