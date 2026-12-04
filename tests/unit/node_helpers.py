"""Public-tool fixtures for real installed Node tests; no target source or mocked PASS."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import stat
import subprocess
from collections.abc import Mapping, Sequence
from copy import deepcopy
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
PROFILE = "agent-bridge-node@1"
CHECKS = (
    ("contract", 30),
    ("scope", 30),
    ("smoke", 30),
    ("node_build", 300),
    ("node_check", 600),
    ("diff_whitespace", 30),
)


def assert_checkout_module(module: Any, relative_path: str) -> None:
    """Reject missing, link/reparse, or foreign-checkout module imports."""
    import aiflow

    source = ROOT / relative_path
    try:
        info = source.lstat()
    except FileNotFoundError:
        pytest.skip(
            "Node implementation is absent: test-preparation baseline only, not feature PASS",
            allow_module_level=True,
        )
    if (
        not stat.S_ISREG(info.st_mode)
        or getattr(info, "st_file_attributes", 0)
        & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
        or not source.resolve().is_relative_to(ROOT.resolve())
        or aiflow.__file__ is None
        or Path(aiflow.__file__).resolve() != (ROOT / "src/aiflow/__init__.py").resolve()
        or getattr(module, "__file__", None) is None
        or Path(module.__file__).resolve() != source.resolve()
    ):
        raise ImportError(f"{relative_path} is not a regular checkout module")


def canonical_bytes(value: object) -> bytes:
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
    ).encode("utf-8")


def canonical_sha256(value: object) -> str:
    return hashlib.sha256(canonical_bytes(value)).hexdigest()


def set_nested(document: dict[str, Any], path: Sequence[str | int], value: object) -> None:
    owner: Any = document
    for part in path[:-1]:
        owner = owner[part]
    owner[path[-1]] = value


def forbid_calls(
    monkeypatch: pytest.MonkeyPatch,
    *targets: tuple[object, str],
    message: str = "Forbidden call reached",
) -> list[tuple[tuple[Any, ...], dict[str, Any]]]:
    attempts: list[tuple[tuple[Any, ...], dict[str, Any]]] = []

    def forbidden(*args: Any, **kwargs: Any) -> Any:
        attempts.append((args, kwargs))
        raise AssertionError(message)

    for owner, name in targets:
        monkeypatch.setattr(owner, name, forbidden)
    return attempts


def observe_errors(monkeypatch: pytest.MonkeyPatch, runtime: Any) -> list[tuple[str, str]]:
    errors: list[tuple[str, str]] = []
    original = runtime._error

    def capture(*args: Any, **kwargs: Any) -> Any:
        result = original(*args, **kwargs)
        errors.append((result.code, result.message))
        return result

    monkeypatch.setattr(runtime, "_error", capture)
    return errors


def node_policy_documents(revision: int = 2) -> dict[str, dict[str, Any]]:
    from aiflow import policy

    documents = {
        name: yaml.safe_load((ROOT / ".ai/policy" / name).read_text(encoding="utf-8"))
        for name in policy.POLICY_FILES
    }
    version = policy.NODE_POLICY_VERSION if revision == 1 else policy.NODE_V2_POLICY_VERSION
    for document in documents.values():
        document["policy_version"] = version
    levels = [
        {"id": "V0", "checks": deepcopy(list(policy.NODE_V0_CHECKS))},
        {"id": "V1", "checks": deepcopy(list(policy.NODE_V1_CHECKS))},
    ]
    if revision == 2:
        levels.append({"id": "V2", "checks": deepcopy(list(policy.NODE_V2_CHECKS))})
    documents["verification-levels.yaml"] = {
        "schema_version": "1.0",
        "policy_version": version,
        "policy_kind": "verification_levels",
        "profile": {"id": policy.NODE_PROFILE_ID, "revision": revision},
        "levels": levels,
    }
    return documents


def write_node_policy(directory: Path, documents: Mapping[str, Mapping[str, Any]]) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    for name, document in documents.items():
        (directory / name).write_text(
            yaml.safe_dump(dict(document), sort_keys=False), encoding="utf-8", newline="\n"
        )
    return directory


def node_policies(directory: Path) -> Path:
    """Write all four explicit Policy inputs without altering the checkout Policy."""
    return write_node_policy(directory, node_policy_documents(1))


def tree_bytes(root: Path) -> dict[str, tuple[object, ...]]:
    """Complete small fixture projection; observe links instead of following them."""
    result = {}
    for directory, directories, files in os.walk(root, followlinks=False):
        for name in (*directories, *files):
            path = Path(directory) / name
            info = path.lstat()
            relative = path.relative_to(root).as_posix()
            if stat.S_ISLNK(info.st_mode):
                result[relative] = ("link", os.readlink(path))
            elif stat.S_ISDIR(info.st_mode):
                result[relative] = ("directory", info.st_dev, info.st_ino)
            else:
                result[relative] = (
                    "file",
                    info.st_dev,
                    info.st_ino,
                    info.st_mtime_ns,
                    hashlib.sha256(path.read_bytes()).hexdigest(),
                )
    return result


def environment(root: Path) -> dict[str, str]:
    home, temporary = root / "home", root / "tmp"
    home.mkdir(exist_ok=True)
    temporary.mkdir(exist_ok=True)
    git = shutil.which("git")
    assert git, "Git is required for the real synthetic repository"
    paths = [str(Path(git).absolute().parent)]
    result = {
        "HOME": str(home),
        "USERPROFILE": str(home),
        "APPDATA": str(home / "roaming"),
        "LOCALAPPDATA": str(home / "local"),
        "TMP": str(temporary),
        "TEMP": str(temporary),
        "TMPDIR": str(temporary),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_ATTR_NOSYSTEM": "1",
        "GIT_TERMINAL_PROMPT": "0",
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONNOUSERSITE": "1",
        "PIP_CONFIG_FILE": os.devnull,
        "PIP_NO_INDEX": "1",
        "PIP_DISABLE_PIP_VERSION_CHECK": "1",
        "CI": "1",
        "NO_COLOR": "1",
    }
    for key in ("SystemRoot", "WINDIR", "SystemDrive", "ProgramFiles", "ProgramFiles(x86)"):
        if key in os.environ:
            result[key] = os.environ[key]
    if os.name == "nt":
        system = Path(result["SystemRoot"])
        paths.extend((str(system / "System32"), str(system / "System32/WindowsPowerShell/v1.0")))
    else:
        paths.extend(("/usr/bin", "/bin"))
    result["PATH"] = os.pathsep.join(paths)
    return result


@dataclass(frozen=True)
class InstalledNodeEngine:
    python: Path
    state: Path

    def run(
        self,
        repository: Path,
        code: str,
        *arguments: str,
        git_directory: Path | None = None,
    ) -> dict:
        import coverage

        active = coverage.Coverage.current()
        data_file = self.state / (".coverage-node-" + uuid4().hex)
        if active is not None:
            # Load the instrumentation package alone, without exposing the parent
            # site-packages or editable source to the ordinary installed engine.
            wrapper = """
import importlib.util, sys
from pathlib import Path
code, package, data_file = (sys.argv.pop(1) for _ in range(3))
spec = importlib.util.spec_from_file_location('coverage', package,
    submodule_search_locations=[str(Path(package).parent)])
module = importlib.util.module_from_spec(spec)
sys.modules['coverage'] = module
spec.loader.exec_module(module)
collector = module.Coverage(data_file=data_file, branch=True, source=['aiflow'], config_file=False)
collector.start()
try:
    exec(compile(code, '<installed-node-test>', 'exec'), {'__name__': '__main__'})
finally:
    collector.stop()
    collector.save()
"""
            argv = [wrapper, code, str(Path(coverage.__file__)), str(data_file)]
        else:
            argv = [code]
        process_environment = environment(self.state)
        if git_directory is not None:
            process_environment["PATH"] = (
                str(git_directory) + os.pathsep + process_environment["PATH"]
            )
        completed = subprocess.run(
            [str(self.python), "-I", "-B", "-c", *argv, str(repository), *arguments],
            cwd=repository,
            env=process_environment,
            capture_output=True,
            text=True,
            encoding="utf8",
            timeout=900,
            check=False,
        )
        if active is not None and data_file.exists():
            installed = self.python.parents[1] / "Lib/site-packages/aiflow"
            measured = coverage.CoverageData(basename=str(data_file))
            measured.read()

            def source_path(filename: str) -> str:
                path = Path(filename)
                relative = path.resolve().relative_to(installed.resolve())
                source = ROOT / "src/aiflow" / relative
                assert source.read_bytes() == path.read_bytes(), "installed/source bytes differ"
                return str(source.resolve())

            active.get_data().update(measured, map_path=source_path)
        assert completed.returncode == 0, completed.stdout + "\n" + completed.stderr
        return json.loads(completed.stdout.strip().splitlines()[-1])


@pytest.fixture(scope="session")
def installed_node_engine(tmp_path_factory: pytest.TempPathFactory) -> InstalledNodeEngine:
    """One ordinary wheel and offline isolated installation for both levels."""
    if os.name != "nt":
        pytest.skip("real installed Node lifecycle requires Windows x64")
    from test_resource_bundle_distribution import (
        _build,
        _installed_bundle,
        _source,
        _wheelhouse,
    )

    root = tmp_path_factory.mktemp("node-installed")
    wheelhouse = root / "wheelhouse"
    locked = _wheelhouse(wheelhouse)
    source = root / "source"
    _source(source, crlf=False, identity=b"synthetic-node-test-identity")
    wheel = _build(source, root / "wheels", "wheel", root)
    target = root / "environment"
    _installed_bundle(wheel, wheelhouse, locked, target, root)
    return InstalledNodeEngine(target / "Scripts/python.exe", root)


@pytest.fixture(scope="session")
def public_node_materials() -> Path:
    """Opt in with already installed public tools; never discover private target trees.

    AIFLOW_NODE_TEST_MATERIALS contains node/{node.exe,npm.cmd,node_modules/npm}
    and dependencies/node_modules with the fixed public versions. All selected
    material is independently copied and revalidated by the production API.
    Missing opt-in is a dependency skip; an explicitly selected bad tree fails.
    """
    if os.name != "nt":
        pytest.skip("real Node tool material is Windows x64 only")
    selected = os.environ.get("AIFLOW_NODE_TEST_MATERIALS")
    if not selected:
        pytest.skip("set AIFLOW_NODE_TEST_MATERIALS to the fixed public Node/npm/dependency tree")
    root = Path(selected)
    assert root.is_absolute() and root.is_dir()
    for relative in (
        "node/node.exe",
        "node/npm.cmd",
        "node/node_modules/npm/package.json",
        "dependencies/node_modules/.package-lock.json",
    ):
        path = root / relative
        info = path.lstat()
        assert stat.S_ISREG(info.st_mode) and info.st_nlink == 1
        assert not getattr(info, "st_file_attributes", 0) & 0x400
    for role in (root / "node", root / "dependencies"):
        for directory, directories, files in os.walk(role, followlinks=False):
            for name in (*directories, *files):
                path = Path(directory) / name
                info = path.lstat()
                assert not stat.S_ISLNK(info.st_mode)
                assert not getattr(info, "st_file_attributes", 0) & 0x400
                assert stat.S_ISDIR(info.st_mode) or (
                    stat.S_ISREG(info.st_mode) and info.st_nlink == 1
                )
    return root


def synthetic_source(root: Path, materials: Path) -> None:
    """Own source plus the actual installed public lock metadata, never target code."""
    root.mkdir()
    modules = materials / "dependencies/node_modules"
    packages = json.loads((modules / ".package-lock.json").read_text(encoding="utf8"))["packages"]
    dev = {
        name: json.loads((modules / name / "package.json").read_text(encoding="utf8"))["version"]
        for name in ("typescript", "vitest", "vite", "@vitest/coverage-v8", "@types/node")
    }
    package = {
        "name": "synthetic-node-verification",
        "version": "0.0.0",
        "private": True,
        "type": "module",
        "engines": {"node": ">=24 <25"},
        "packageManager": "npm@11.13.0",
        "devDependencies": dev,
        "scripts": {
            "clean": "node scripts/clean.mjs",
            "build": "npm run clean && tsc -p tsconfig.json",
            "test": "vitest run --no-cache --configLoader=native",
            "typecheck": "tsc -p tsconfig.json --noEmit && tsc -p tsconfig.tests.json",
            "docs:check": "node scripts/docs.mjs",
            "check": "npm run typecheck && npm test && npm run docs:check",
        },
    }
    packages = {
        "": {"name": package["name"], "version": "0.0.0", "devDependencies": dev},
        **packages,
    }
    config = {
        "compilerOptions": {
            "target": "ES2022",
            "module": "NodeNext",
            "moduleResolution": "NodeNext",
            "rootDir": "src",
            "outDir": "dist",
            "strict": True,
            "sourceMap": True,
            "declaration": True,
            "declarationMap": True,
            "skipLibCheck": True,
        },
        "include": ["src/**/*.ts"],
    }
    documents = {
        "package.json": package,
        "package-lock.json": {
            "name": package["name"],
            "version": "0.0.0",
            "lockfileVersion": 3,
            "requires": True,
            "packages": packages,
        },
        "tsconfig.json": config,
        "tsconfig.tests.json": {
            "compilerOptions": {**config["compilerOptions"], "rootDir": ".", "noEmit": True},
            "include": ["src/**/*.ts", "tests/**/*.ts"],
        },
        "agent-commands.json": {"commands": []},
    }
    for relative, value in documents.items():
        (root / relative).write_text(
            json.dumps(value, indent=2) + "\n", encoding="utf8", newline="\n"
        )
    files = {
        ".gitattributes": "* text eol=lf\n",
        ".gitignore": "node_modules/\ndist/\n.runtime/\n.ai/tasks/*/logs/\n",
        "README.md": "Synthetic Node verification fixture.\n",
        "src/local/add.ts": "export function add(a: number, b: number): number {\n"
        "  return a + b;\n}\n",
        "tests/local/add.test.ts": 'import { expect, it } from "vitest";\n'
        'import { add } from "../../src/local/add.js";\n'
        'it("adds", () => { expect(add(2, 3)).toBe(5); });\n',
        "vitest.config.ts": 'import { defineConfig } from "vitest/config";\n'
        "export default defineConfig({ test: {\n"
        'include: ["tests/local/**/*.test.ts"], maxWorkers: 1 } });\n',
        "scripts/clean.mjs": 'import { rmSync } from "node:fs";\n'
        'rmSync("dist", {recursive:true,force:true});\n',
        "scripts/docs.mjs": 'import { readFileSync } from "node:fs";\n'
        'if (!readFileSync("README.md", "utf8")\n'
        '.startsWith("Synthetic Node verification fixture.")) process.exit(1);\n',
    }
    for relative, text in files.items():
        target = root / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf8", newline="\n")


@pytest.fixture(scope="session")
def independent_node_git(
    tmp_path_factory: pytest.TempPathFactory, public_node_materials: Path
) -> Path:
    """Copy public Git binaries so standard installation hardlinks are not trusted.

    Initialization retains its original outside-repository Git. Only subsequent
    Node verification uses these explicit ordinary copies inside the test tree.
    """
    del public_node_materials  # Preserve the public-material opt-in before copying tools.
    executable = shutil.which("git")
    assert executable, "Git is required for installed Node verification"
    entry = Path(executable).absolute()
    if entry.parent.name.casefold() == "cmd":
        source = entry.parent.parent
    else:
        assert entry.parent.name.casefold() == "bin"
        assert entry.parent.parent.name.casefold() == "mingw64"
        source = entry.parent.parent.parent
    target = tmp_path_factory.mktemp("g")
    for relative in ("cmd", "mingw64/bin", "usr/bin"):
        for directory, directories, files in os.walk(source / relative, followlinks=False):
            for name in (*directories, *files):
                info = (Path(directory) / name).lstat()
                assert not stat.S_ISLNK(info.st_mode)
                assert not getattr(info, "st_file_attributes", 0) & 0x400
        shutil.copytree(source / relative, target / relative, copy_function=shutil.copyfile)
    for relative in (
        "cmd/git.exe",
        "mingw64/bin/git.exe",
        "mingw64/bin/git-upload-pack.exe",
        "usr/bin/sh.exe",
    ):
        copied = target / relative
        assert copied.read_bytes() == (source / relative).read_bytes()
        assert copied.lstat().st_nlink == 1
    return target / "cmd"


def isolated_git_env(base: Path) -> dict[str, str]:
    """Return a clean Git environment isolating user/system config and templates."""
    empty_config = base / "empty.gitconfig"
    empty_config.parent.mkdir(parents=True, exist_ok=True)
    empty_config.write_text("", encoding="utf-8")
    empty_template = base / "empty-git-template"
    empty_template.mkdir(exist_ok=True)
    return {
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": str(empty_config),
        "GIT_TEMPLATE_DIR": str(empty_template),
        "GIT_ATTR_NOSYSTEM": "1",
    }


PRODUCT_CASES = {
    "acceptance": [
        {
            "file": "tests/local/personal-dot-integration.test.ts",
            "full_name": "personal dot authenticated MCP + unified WeChat host (offline) "
            "persists duplicate input once, publishes one event, executes original text once "
            "and replies to the saved conversation once",
        },
        {
            "file": "tests/local/personal-dot-integration.test.ts",
            "full_name": "personal dot authenticated MCP + unified WeChat host (offline) "
            "rejects unauthenticated event calls, foreign targets and direct submissions "
            "before any dispatch",
        },
    ],
    "integration": [
        {
            "file": "tests/local/weixin-shared-integration.test.ts",
            "full_name": "synthetic Weixin, HTTP and shared runtime integration "
            "persists a polled task contract and returns its terminal result through "
            "the same shared host",
        },
        {
            "file": "tests/local/weixin-shared-integration.test.ts",
            "full_name": "synthetic Weixin, HTTP and shared runtime integration "
            "runs the isolated shared host with durable duplicate and uncertain reply handling",
        },
        {
            "file": "tests/local/weixin-shared-integration.test.ts",
            "full_name": "synthetic Weixin, HTTP and shared runtime integration "
            "shares route-bound tasks, reads, stop and client lifetime with a second client",
        },
    ],
}


def build_public_node_evidence(
    root: Path,
    *,
    level: str = "V2",
    revision: int = 2,
    policy_directory: Path | None = None,
    run_id: str | None = None,
) -> dict[str, Any]:
    """Build synthetic plan-bound public Node evidence without running execution."""
    import sys

    from aiflow.evidence import verification_snapshot_sha256
    from aiflow.node_execution import _public_execution, node_execution_contract
    from aiflow.node_verification import COVERAGE_ISTANBUL_METHOD, COVERAGE_METHOD
    from aiflow.policy import load_policy_bundle
    from aiflow.verification import NodePlanBindings, VerificationContext, parse_verification_plan

    run_id = run_id or ("IMUT-0123456789abcdef" if revision == 2 else "node-evidence")
    owned = root / ("roles" if revision == 2 else "owned")
    context = VerificationContext(
        root,
        "TASK-0001",
        "a" * 40,
        "b" * 40,
        sys.executable,
        run_id,
        node_bindings=NodePlanBindings(
            str(root / "roles/node.exe"),
            str(root / "roles/npm-cli.js"),
            str(root / "roles/git.exe"),
            owned,
            owned / "user.npmrc",
            owned / "global.npmrc",
            owned / "coverage",
            owned / "expected.json",
            owned / ("sources.json" if revision == 2 else "source.json"),
        ),
    )
    policy = load_policy_bundle(root, policy_directory=policy_directory)
    plan = parse_verification_plan(policy, context, level=level)
    receipt = {
        "returncode": 0,
        "timed_out": False,
        "duration_ms": 1,
        "stdout_size": 0,
        "stderr_size": 0,
        "stdout_sha256": hashlib.sha256(b"").hexdigest(),
        "stderr_sha256": hashlib.sha256(b"").hexdigest(),
        "stdout_overflow": False,
        "stderr_overflow": False,
        "cleanup": "confirmed",
        "execution_error": False,
    }
    coverage = (
        None
        if level == "V0"
        else {
            "scope_files": 2,
            "total": {"covered": 85, "executable": 100, "threshold": 85},
            "changed": {
                "covered": 9,
                "executable": 10,
                "threshold": 90,
                "applicability": "applicable",
            },
            "method": COVERAGE_ISTANBUL_METHOD if revision == 2 else COVERAGE_METHOD,
        }
    )
    binding: dict[str, Any] = {
        "profile": {"id": "agent-bridge-node", "revision": revision},
        "subject_tree": "c" * 40,
        "prepared": {
            "ref": f"logs/node-prepared/{'d' * 64}/prepared.json",
            "size": 1,
            "sha256": "d" * 64,
        },
        "run": {"ref": f"logs/{run_id}/node/run.json", "size": 1, "sha256": "e" * 64},
        "materials_sha256": "f" * 64,
        "semantic_contract_sha256": "1" * 64,
        "execution_contract_sha256": canonical_sha256(node_execution_contract(plan, context)),
        "environment_sha256": "2" * 64,
        "coverage": coverage,
    }
    if revision == 2 and level == "V2":
        binding["product_tests"] = {
            "report": {"ref": f"logs/{run_id}/node/vitest.json", "size": 1, "sha256": "6" * 64},
            "inventory_sha256": "7" * 64,
            **deepcopy(PRODUCT_CASES),
        }
    actor = "independent-verifier" if revision == 2 else "synthetic-agent"
    evidence: dict[str, Any] = {
        "schema_version": "3.2" if revision == 2 else "3.1",
        "task_id": "TASK-0001",
        "decision_unit_ids": ["DU-001"],
        "repository_id": "11111111-2222-3333-4444-555555555555",
        "branch": "codex/synthetic",
        "base_commit": "a" * 40,
        "subject_commit": "b" * 40,
        "spec_sha256": "3" * 64,
        "policy_sha256": policy.sha256 if revision == 2 else "4" * 64,
        "classification_input_sha256": "5" * 64,
        "verification_level": level,
        "mode": "local",
        "checks": [
            {
                "check_id": check.check_id,
                "required": True,
                "status": "passed",
                "executions": [
                    _public_execution(execution, receipt, context)
                    for execution in plan.executions
                    if check.check_id in execution.check_ids
                ],
            }
            for check in plan.checks
        ],
        "unverified_scenarios": [],
        "conclusion": "passed",
        "generated_at": "2026-11-01T00:00:00Z" if revision == 2 else "2026-10-31T00:00:00Z",
        "reproduce_command": [
            "python",
            "-m",
            "aiflow",
            "verify",
            "TASK-0001",
            "--actor",
            actor,
            "--node-materials",
            "d" * 64,
            *(("--installed-mutations", run_id) if revision == 2 and level == "V2" else ()),
        ],
        "node_binding": binding,
        "node_binding_sha256": canonical_sha256(binding),
    }
    if revision == 2 and level == "V2":
        evidence.update(
            verifier_actor="independent-verifier",
            verifier_context_sha256="8" * 64,
            phase="final",
            review_refs={
                stage: {"review_id": f"REV-{i:04d}", "context_sha256": str(i) * 64}
                for i, stage in enumerate(("design", "implementation"), 1)
            },
            installed_mutation={
                "reference": {
                    "ref": f".ai/tasks/TASK-0001/logs/{run_id}/run.json",
                    "size": 1,
                    "sha256": "9" * 64,
                },
                "inputs_sha256": "0" * 64,
                "results": [[f"MUT-V2-{i:03d}", "killed"] for i in range(1, 6)],
            },
        )
        evidence["verification_snapshot_sha256"] = verification_snapshot_sha256(evidence)
    return evidence


def init_git_repo(root: Path, *, branch: str | None = None) -> None:
    """Initialize a synthetic Git repository with deterministic identity and LF endings."""
    from _support import run_git

    run_git(root, "init", "--quiet")
    for k, v in (
        ("user.name", "Synthetic Test"),
        ("user.email", "synthetic@example.invalid"),
        ("core.autocrlf", "false"),
    ):
        run_git(root, "config", k, v)
    if branch is not None:
        run_git(root, "checkout", "-b", branch)


def write_tree(root: Path, files: Mapping[str, bytes | str]) -> None:
    """Write a mapping of relative files under root cleanly."""
    for rel, content in files.items():
        target = root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(content, bytes):
            target.write_bytes(content)
        else:
            target.write_text(content, encoding="utf-8", newline="\n")


def rebind_evidence(evidence: dict[str, Any]) -> dict[str, Any]:
    """Recompute node_binding_sha256 and V2 snapshot digest after test mutations."""
    from aiflow.evidence import verification_snapshot_sha256

    evidence["node_binding_sha256"] = canonical_sha256(evidence["node_binding"])
    if evidence.get("schema_version") == "3.2" and evidence.get("verification_level") == "V2":
        evidence["verification_snapshot_sha256"] = verification_snapshot_sha256(evidence)
    return evidence


def make_process_receipt(
    argv: Any, cwd: Path, environment: Mapping[str, str], stdout: bytes = b""
) -> dict[str, Any]:
    """Return a valid synthetic NodeProcessResult receipt payload."""
    observed = dict.fromkeys(
        (
            "created_suspended",
            "assigned",
            "initial_membership",
            "resumed",
            "job_empty",
            "stdout_eof",
            "stderr_eof",
            "closed",
        ),
        True,
    )
    observed.update(process_id=123, creation_time_filetime=456, terminate_requested=False)
    return {
        "returncode": 0,
        "timed_out": False,
        "stdout_overflow": False,
        "stderr_overflow": False,
        "cleanup": "confirmed",
        "execution_error": False,
        "receipt": observed,
        "stdout_sha256": hashlib.sha256(stdout).hexdigest(),
        "stderr_sha256": hashlib.sha256(b"").hexdigest(),
        "stdout_size": len(stdout),
        "stderr_size": 0,
        "argv": list(argv),
        "cwd": str(cwd),
        "environment_sha256": canonical_sha256(environment),
        "timeout_seconds": 30,
        "duration_ms": 0,
    }


def _resolve_target(env: Mapping[str, Any], path: tuple[str | int, ...]) -> Any:
    obj = env[str(path[0])]
    for part in path[1:]:
        obj = obj[part] if isinstance(obj, (dict, list)) else getattr(obj, str(part))
    return obj


def apply_ops(env: Mapping[str, Any], op: Any) -> Any:
    """Apply a declarative mutation op, tuple of ops, or callable to a test environment."""
    if op is None:
        return None
    if callable(op):
        return op(env)
    if isinstance(op, tuple) and op and isinstance(op[0], (tuple, list)):
        res = None
        for sub in op:
            res = apply_ops(env, sub)
        return res
    kind = op[0]
    if kind == "set":
        target = _resolve_target(env, tuple(op[1:-2]))
        target[op[-2]] = op[-1](env) if callable(op[-1]) else op[-1]
    elif kind == "pop":
        _resolve_target(env, tuple(op[1:-1])).pop(op[-1])
    elif kind == "attr":
        target = _resolve_target(env, tuple(op[1:-2]))
        setattr(target, str(op[-2]), op[-1](env) if callable(op[-1]) else op[-1])
    elif kind == "mkdir":
        (env[op[1]] / op[2]).mkdir(parents=True, exist_ok=True)
    elif kind == "write":
        data = op[-1](env) if callable(op[-1]) else op[-1]
        p = env[op[1]] if len(op) == 3 else (env[op[1]] / op[2])
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)
    elif kind == "unlink":
        (env[op[1]] if len(op) == 2 else (env[op[1]] / op[2])).unlink()
    elif kind == "corrupt":
        p = env[op[1]] / op[2]
        buf = bytearray(p.read_bytes())
        buf[-1] ^= 1
        p.write_bytes(buf)
    elif kind == "save":
        p = env[op[2]] if len(op) == 3 else (env[op[2]] / op[3])
        p.write_bytes(canonical_bytes(env[op[1]]))
    else:
        raise ValueError(f"Unknown apply_ops instruction: {op!r}")
    return None


def write_review_files(
    task_dir: Path,
    *,
    repo_id: str = "11111111-2222-3333-4444-555555555555",
    branch: str = "codex/synthetic",
    findings: list[dict[str, Any]] | None = None,
    reviewer: str = "synthetic-reviewer",
    summary: str = "Synthetic audit original",
) -> tuple[dict[str, Any], dict[str, Any], Path, Path, dict[str, Any]]:
    """Create canonical review-context and review-r0001 files plus initial event."""
    (task_dir / "reviews").mkdir(parents=True, exist_ok=True)
    (task_dir / "review-contexts").mkdir(exist_ok=True)
    ctx: dict[str, Any] = {
        "schema_version": "1.0",
        "review_stage": "design",
        "task_id": "TASK-0001",
        "decision_unit_ids": ["DU-001"],
        "repository_id": repo_id,
        "branch": branch,
        "base_commit": "a" * 40,
        "spec_sha256": "b" * 64,
        "policy_sha256": "c" * 64,
        "classification_input_sha256": "d" * 64,
        "content": {},
    }
    digest = canonical_sha256(ctx)
    ctx["context_sha256"] = digest
    rev: dict[str, Any] = {
        "schema_version": "1.0",
        "review_id": "REV-0001",
        "revision": 1,
        "task_id": "TASK-0001",
        "review_stage": "design",
        "reviewer": reviewer,
        "recorded_at": "2026-10-31T00:00:00Z",
        "context_sha256": digest,
        "outcome": "APPROVE",
        "summary": summary,
        "findings": findings if findings is not None else [],
    }
    rp = task_dir / "reviews/REV-0001-r0001.json"
    cp = task_dir / f"review-contexts/{digest}.json"
    rp.write_bytes(canonical_bytes(rev))
    cp.write_bytes(canonical_bytes(ctx))
    event = {
        "event_type": "review_recorded",
        "actor": reviewer,
        "payload": {
            "review_id": "REV-0001",
            "revision": 1,
            "review_stage": "design",
            "context_sha256": digest,
        },
    }
    return ctx, rev, rp, cp, event
