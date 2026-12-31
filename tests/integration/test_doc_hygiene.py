"""Executable hygiene checks for documentation, config, and code safety."""

from __future__ import annotations

import ast
import importlib.util
import re
import sys
import tomllib
from pathlib import Path

import pytest
import yaml

import aiflow
from aiflow import gate, resource_bundle
from aiflow.contracts import SCHEMA_RELATIVE_DIRECTORY, schema_directory_context
from aiflow.policy import UniqueKeyLoader, load_policy_bundle
from aiflow.resource_bundle import _UniqueLoader
from tests._support import run_git

ROOT = Path(__file__).resolve().parents[2]
GATE_CODE_COUNT_RE = re.compile(
    r"(?:\b(\d+)-code\b(?=[^\n]*\bgate\b)|\bgate\b[^\n]*?\([ \t]*(\d+)[ \t]+fail-closed codes\b)",
    flags=re.IGNORECASE,
)
TEST_PATH_RE = re.compile(r"\btests/[A-Za-z0-9_./-]+\.py\b")

PRIVACY_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("windows_drive_path", re.compile(r"(?<![A-Za-z0-9_])[A-Za-z]:\\")),
    ("users_home_path", re.compile(r"/Users/")),
    ("linux_home_path", re.compile(r"/home/")),
    ("unc_path", re.compile(r"\\\\")),
    ("secret_prefix", re.compile(r"(?<![A-Za-z0-9_])(?:sk-|ghp_|AKIA)")),
)

DATED_FILENAME_RE = re.compile(r"\d{4}-\d{2}-\d{2}")
GRANDFATHERED_DATED_DOCS = frozenset(
    {
        "docs/superpowers/plans/2026-08-22-phase-02-review-verification-implementation-directory.md",
        "docs/superpowers/specs/2026-08-22-phase-02-review-verification-design.md",
    }
)

ALLOWED_YAML_LOADERS = frozenset({"SafeLoader", "CSafeLoader", "UniqueKeyLoader", "_UniqueLoader"})
RETIRED_REFERENCES = (
    "tools/gauntlet.py",
    "--pytest-temp-root",
    "aiflow external-review",
)
RETIRED_WORKFLOW_AND_DOC_REFERENCES = (
    "S / Q / U / H",
    "S/Q/U/H",
    "打断评价",
    "A01",
    "effect-observations.md",
    "low-intervention.md",
    "feedback-loop.md",
    "adoption.md",
    "initialization.md",
    "接入指南",
    "非覆盖初始化",
)


def _tracked_files() -> list[str]:
    output = run_git(ROOT, "-c", "core.quotepath=false", "ls-files")
    return [line for line in output.splitlines() if line and (ROOT / line).is_file()]


def _find_privacy_hits(text: str) -> list[str]:
    hits: list[str] = []
    for label, pattern in PRIVACY_PATTERNS:
        if pattern.search(text):
            hits.append(label)
    return hits


def _loader_name(node: ast.expr) -> str | None:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    return None


@pytest.mark.parametrize(
    ("sample", "expected_hits"),
    [
        (r".\.venv\Scripts\python.exe", []),
        ("task-free task-local ask-options.json", []),
        (r"C:\Users\alice\repo", ["windows_drive_path"]),
        ("/Users/alice/repo", ["users_home_path"]),
        ("/home/alice/repo", ["linux_home_path"]),
        (r"\\server\share\file", ["unc_path"]),
        ("token=sk-123456", ["secret_prefix"]),
        ("ghp_123456", ["secret_prefix"]),
        ("AKIAIOSFODNN7EXAMPLE", ["secret_prefix"]),
    ],
)
def test_privacy_pattern_examples(sample: str, expected_hits: list[str]) -> None:
    assert _find_privacy_hits(sample) == expected_hits


def test_no_private_paths_or_secrets_in_docs_configs_and_templates() -> None:
    targets = [
        rel
        for rel in _tracked_files()
        if (rel.endswith((".md", ".toml")) or rel.startswith(("examples/", ".ai/templates/")))
        and not rel.startswith(".ai/tasks/")
    ]
    assert targets

    violations: list[str] = []
    for rel in targets:
        text = (ROOT / rel).read_text(encoding="utf-8")
        for lineno, line in enumerate(text.splitlines(), start=1):
            hits = _find_privacy_hits(line)
            if hits:
                violations.append(f"{rel}:{lineno} ({', '.join(hits)})")

    assert not violations, "Privacy/local-path violations:\n" + "\n".join(violations)


def test_no_new_dated_process_logs_under_docs() -> None:
    docs_files = [rel for rel in _tracked_files() if rel.startswith("docs/")]
    violations = [
        rel
        for rel in docs_files
        if DATED_FILENAME_RE.search(Path(rel).name) and rel not in GRANDFATHERED_DATED_DOCS
    ]
    assert not violations, "Unexpected dated files under docs/:\n" + "\n".join(violations)


def test_codex_config_contract() -> None:
    config_path = ROOT / ".codex" / "config.toml"
    config = tomllib.loads(config_path.read_text(encoding="utf-8"))

    assert "model" not in config
    assert "model_reasoning_effort" not in config
    agents = config.get("agents")
    assert isinstance(agents, dict)
    assert agents.get("enabled") is True
    assert "model" not in agents
    assert "model_reasoning_effort" not in agents


def test_code_safety_ast_checks() -> None:
    assert issubclass(UniqueKeyLoader, yaml.SafeLoader)
    assert issubclass(_UniqueLoader, yaml.SafeLoader)

    py_files = [
        rel
        for rel in _tracked_files()
        if rel.endswith(".py")
        and (rel == "setup.py" or rel.startswith(("src/", "tools/", "examples/")))
    ]
    assert py_files
    assert "setup.py" in py_files
    assert any(rel.startswith("examples/showcase/") for rel in py_files)

    violations: list[str] = []
    for rel in py_files:
        source = (ROOT / rel).read_text(encoding="utf-8")
        tree = ast.parse(source, filename=rel)
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            for kw in node.keywords:
                if (
                    kw.arg == "shell"
                    and isinstance(kw.value, ast.Constant)
                    and kw.value.value is True
                ):
                    violations.append(f"{rel}:{node.lineno}: shell=True is forbidden")
            if (
                isinstance(node.func, ast.Attribute)
                and node.func.attr == "load"
                and isinstance(node.func.value, ast.Name)
                and node.func.value.id == "yaml"
            ):
                loader_kw = next((kw for kw in node.keywords if kw.arg == "Loader"), None)
                loader = _loader_name(loader_kw.value) if loader_kw is not None else None
                if loader not in ALLOWED_YAML_LOADERS:
                    violations.append(
                        f"{rel}:{node.lineno}: unsafe yaml.load without approved SafeLoader"
                    )

    assert not violations, "Code safety AST violations:\n" + "\n".join(violations)


def test_no_retired_references_in_active_docs() -> None:
    active_docs = [
        rel
        for rel in _tracked_files()
        if rel in {"AGENTS.md", "README.md"} or rel.startswith((".agents/", "examples/"))
    ]
    assert active_docs

    violations: list[str] = []
    for rel in active_docs:
        text = (ROOT / rel).read_text(encoding="utf-8")
        for ref in RETIRED_REFERENCES:
            if ref in text:
                violations.append(f"{rel}: retired reference {ref!r}")

    assert not violations, "Retired references found:\n" + "\n".join(violations)


def test_no_retired_squh_or_pruned_doc_references_in_active_docs_and_templates() -> None:
    targets = [
        rel
        for rel in _tracked_files()
        if (
            rel in {"AGENTS.md", "README.md"}
            or rel.startswith((".ai/templates/", "docs/operations/", ".agents/", "examples/"))
        )
        and not rel.startswith(".ai/tasks/")
    ]
    assert targets

    violations: list[str] = []
    for rel in targets:
        text = (ROOT / rel).read_text(encoding="utf-8")
        for ref in RETIRED_WORKFLOW_AND_DOC_REFERENCES:
            if ref in text:
                violations.append(f"{rel}: retired reference {ref!r}")

    assert not violations, "Retired workflow/doc references found:\n" + "\n".join(violations)


def test_agents_byte_budget_and_no_unverified_skills() -> None:
    assert len((ROOT / "AGENTS.md").read_bytes()) <= 4500
    assert not (ROOT / ".agents" / "skills").exists()


def test_version_metrics_and_gate_counts_match_source(monkeypatch: pytest.MonkeyPatch) -> None:
    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    version = pyproject["project"]["version"]
    assert version == aiflow.__version__ == resource_bundle.CLI_VERSION

    with schema_directory_context(ROOT / SCHEMA_RELATIVE_DIRECTORY):
        policy_version = load_policy_bundle(ROOT).policy_version
    assert policy_version == resource_bundle.POLICY_VERSION

    core_modules = len(list((ROOT / "src/aiflow").glob("*.py")))
    gate_code_count = len(gate._REASON_ORDER)

    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    assert f"`v{version}` · Policy `{policy_version}`" in readme
    assert f"v{version} · Policy {policy_version}" in readme
    assert f"`{core_modules}` modules" in readme

    assert GATE_CODE_COUNT_RE.search("Gate (\n20 fail-closed codes)") is None
    assert GATE_CODE_COUNT_RE.search("19-code unrelated phrase without target") is None

    for rel, expected_claims in (
        ("README.md", 3),
        ("examples/showcase/build_dashboard.py", 2),
    ):
        text = (ROOT / rel).read_text(encoding="utf-8")
        counts = [
            int(match.group(1) or match.group(2)) for match in GATE_CODE_COUNT_RE.finditer(text)
        ]
        assert len(counts) == expected_claims, (
            f"{rel}: expected {expected_claims} gate code count claims, found {len(counts)}"
        )
        assert all(count == gate_code_count for count in counts), (
            f"{rel}: gate code count mismatch {counts} != {gate_code_count}"
        )

    monkeypatch.setattr(sys, "path", list(sys.path))
    dash_script = ROOT / "examples/showcase/build_dashboard.py"
    spec = importlib.util.spec_from_file_location("aiflow_build_dashboard_hygiene", dash_script)
    assert spec is not None and spec.loader is not None
    dash_mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(dash_mod)
    orig_git_stdout = dash_mod.git_stdout
    monkeypatch.setattr(dash_mod, "__version__", "9.9.9-test")
    monkeypatch.setattr(
        dash_mod,
        "git_stdout",
        lambda repo, *args, **kw: (
            "" if args[:1] == ("describe",) else orig_git_stdout(repo, *args, **kw)
        ),
    )
    with schema_directory_context(ROOT / SCHEMA_RELATIVE_DIRECTORY):
        meta = dash_mod._collect_repo_meta(ROOT)
    assert meta["latest_tag"] == "v9.9.9-test"


def test_documented_and_readiness_test_paths_exist(monkeypatch: pytest.MonkeyPatch) -> None:
    for rel in ("docs/operations/quickstart.md", "examples/showcase/evaluate_readiness.py"):
        text = (ROOT / rel).read_text(encoding="utf-8")
        refs = sorted(set(TEST_PATH_RE.findall(text)))
        assert refs, f"{rel}: expected test path references"
        missing = [ref for ref in refs if not (ROOT / ref).is_file()]
        assert not missing, f"{rel}: missing referenced test files: {missing}"

    monkeypatch.setattr(sys, "path", list(sys.path))
    eval_script = ROOT / "examples/showcase/evaluate_readiness.py"
    spec = importlib.util.spec_from_file_location("aiflow_eval_readiness_hygiene", eval_script)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    with schema_directory_context(ROOT / SCHEMA_RELATIVE_DIRECTORY):
        payload = mod.evaluate_readiness(ROOT)

    missing_refs: list[str] = []
    for entry in payload["gates"]:
        for source_ref in entry["source_refs"]:
            if not (ROOT / source_ref).exists():
                missing_refs.append(f"{entry['id']} source_ref: {source_ref}")
        for test_ref in TEST_PATH_RE.findall(entry["check_cmd"]):
            if not (ROOT / test_ref).is_file():
                missing_refs.append(f"{entry['id']} check_cmd: {test_ref}")
    assert not missing_refs, "Missing paths in evaluate_readiness payload:\n" + "\n".join(
        missing_refs
    )
