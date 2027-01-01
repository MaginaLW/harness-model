"""Checks for the distributable, repository-independent resource bundle."""

from __future__ import annotations

import hashlib
import importlib
import io
import json
import os
import shutil
import subprocess
import sys
import tomllib
import warnings
import zipfile
from contextlib import contextmanager
from copy import deepcopy
from pathlib import Path

import pytest
import yaml

import aiflow
from aiflow.contracts import SCHEMA_FILES
from aiflow.policy import POLICY_FILES

ROOT = Path(__file__).resolve().parents[2]
BUNDLE_SOURCE = ROOT / "src/aiflow/resource_bundle.py"

try:
    BUNDLE_SOURCE.lstat()
except FileNotFoundError:
    pytestmark = pytest.mark.skip(reason="resource bundle is not implemented on this baseline")
else:
    resource_bundle = importlib.import_module("aiflow.resource_bundle")
    if (
        resource_bundle.__file__ is None
        or Path(resource_bundle.__file__).resolve() != BUNDLE_SOURCE.resolve()
    ):
        raise ImportError("resource bundle is not loaded from the tested checkout")
    _source_file = resource_bundle._source_file
    build_bundle = resource_bundle.build_bundle
    read_bundle = resource_bundle.read_bundle

PATHS = (
    {f"schemas/{name}" for name in SCHEMA_FILES.values()}
    | {f"policy/{name}" for name in POLICY_FILES}
    | {"templates/spec.md"}
)


@pytest.fixture
def source(tmp_path: Path) -> Path:
    root = tmp_path / "source"
    root.mkdir()
    shutil.copyfile(ROOT / "pyproject.toml", root / "pyproject.toml")
    (root / "src/aiflow").mkdir(parents=True)
    shutil.copyfile(ROOT / "src/aiflow/__init__.py", root / "src/aiflow/__init__.py")
    for rel in PATHS:
        dst = root / ".ai" / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_bytes((ROOT / ".ai" / rel).read_bytes().replace(b"\r\n", b"\n"))
    return root


def _write_tree(root: Path, manifest_bytes: bytes, files: dict[str, bytes]) -> None:
    root.mkdir(parents=True, exist_ok=True)
    (root / "manifest.json").write_bytes(manifest_bytes)
    for rel, data in files.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_bytes(data)


def _dir_link(link: Path, target: Path, kind: str) -> None:
    if kind == "symlink":
        try:
            link.symlink_to(target, target_is_directory=True)
        except OSError as error:
            pytest.skip(f"directory symlinks unavailable: {error}")
    elif sys.platform == "win32":
        if subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(link), str(target)], capture_output=True, timeout=10
        ).returncode:
            pytest.skip("directory junctions unavailable")
    else:
        pytest.skip("junctions are Windows-specific")


def _tree_bytes(root: Path) -> dict[str, bytes]:
    return {p.relative_to(root).as_posix(): p.read_bytes() for p in root.rglob("*") if p.is_file()}


@pytest.mark.parametrize(
    ("kind", "target_kind"),
    [("symlink", ".ai"), ("junction", "bundle_root"), ("symlink", "src/aiflow")],
)
def test_links_are_rejected_without_changing_outside_files(
    source: Path, tmp_path: Path, kind: str, target_kind: str
) -> None:
    if target_kind == "bundle_root":
        outside, link = tmp_path / "outside-bundle", tmp_path / "bundle-link"
        m, f = build_bundle(source)
        _write_tree(outside, json.dumps(m).encode(), f)
        fn, arg = read_bundle, link
    else:
        link, outside = source / target_kind, tmp_path / "outside"
        link.rename(outside)
        fn, arg = build_bundle, source
    before = _tree_bytes(outside)
    _dir_link(link, outside, kind)
    try:
        with pytest.raises(ValueError):
            fn(arg)
        assert _tree_bytes(outside) == before
    finally:
        os.rmdir(link) if kind == "junction" else link.unlink()


def test_bundle_is_exact_and_normalizes_crlf(source: Path, tmp_path: Path) -> None:
    manifest, files = build_bundle(source)
    assert (
        set(files) == PATHS
        and manifest["schema_version"] == "1.0"
        and manifest["policy_version"] == "2.6.0"
    )
    assert [e["path"] for e in manifest["files"]] == sorted(PATHS)
    for e in manifest["files"]:
        rel = e["path"]
        assert (
            e["size"] == len(files[rel])
            and e["sha256"] == hashlib.sha256(files[rel]).hexdigest()
            and b"\r" not in files[rel]
        )

    for rel in PATHS:
        (source / ".ai" / rel).write_bytes(
            (source / ".ai" / rel).read_bytes().replace(b"\n", b"\r\n")
        )
    assert build_bundle(source) == (manifest, files)

    arc_path = tmp_path / "bundle.zip"
    with zipfile.ZipFile(arc_path, "w") as arc:
        arc.writestr("bundle/manifest.json", json.dumps(manifest))
        for rel, data in files.items():
            arc.writestr(f"bundle/{rel}", data)
    with zipfile.ZipFile(arc_path) as arc:
        assert read_bundle(zipfile.Path(arc, "bundle/")) == (manifest, files)


@pytest.mark.parametrize(
    ("rel", "payload", "match"),
    [
        (".ai/templates/spec.md", b"\xff", None),
        (".ai/templates/spec.md", b"bad\rline\n", None),
        (".ai/policy/routing.yaml", None, None),
        (
            "pyproject.toml",
            b'[project]\nversion = "9.0.0"\n',
            "(?:cannot verify|incompatible) CLI version",
        ),
        (
            "src/aiflow/__init__.py",
            b'__version__ = "9.0.0"\n',
            "(?:cannot verify|incompatible) CLI version",
        ),
        (".ai/policy/routing.yaml", b"schema_version: [\n", "invalid Policy seed"),
        (
            ".ai/policy/routing.yaml",
            b'policy_version: "2.5.0"\npolicy_version: "2.5.0"\n',
            "duplicate Policy key",
        ),
        (
            ".ai/policy/routing.yaml",
            b'schema_version: "9.0"\n',
            "incompatible Policy seed metadata",
        ),
    ],
)
def test_build_bundle_rejects_invalid_inputs(
    source: Path, rel: str, payload: bytes | None, match: str | None
) -> None:
    target = source / rel
    target.unlink() if payload is None else target.write_bytes(payload)
    with pytest.raises(ValueError, match=match):
        build_bundle(source)


def test_source_guards_and_unsafe_paths(
    source: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    schema = source / ".ai/schemas/task.schema.json"
    schema.rename(source / "saved-schema")
    schema.mkdir()
    with pytest.raises(ValueError, match="resource file is not an ordinary file"):
        build_bundle(source)
    schema.rmdir()
    (source / "saved-schema").rename(schema)

    orig_open, denied = Path.open, source / ".ai/templates/spec.md"
    monkeypatch.setattr(
        Path,
        "open",
        lambda p, *a, **kw: (
            (_ for _ in ()).throw(PermissionError("denied"))
            if p == denied
            else orig_open(p, *a, **kw)
        ),
    )
    with pytest.raises(ValueError, match="cannot read resource source"):
        build_bundle(source)
    monkeypatch.undo()

    outside, orig_lstat = tmp_path / "outside", Path.lstat
    outside.write_bytes(b"preserve\n")
    monkeypatch.setattr(
        Path, "lstat", lambda p: pytest.fail("outside") if p == outside else orig_lstat(p)
    )
    for bad_rel in ("src/aiflow/../../../outside", "/outside", ".ai\\schemas/task.schema.json"):
        with pytest.raises(ValueError, match="resource path is not a safe relative path"):
            _source_file(source, bad_rel)
    assert outside.read_bytes() == b"preserve\n"


@contextmanager
def _bounded_bundle(tmp_path: Path, storage: str, manifest_bytes: bytes, files: dict[str, bytes]):
    if storage == "filesystem":
        root = tmp_path / "bundle"
        _write_tree(root, manifest_bytes, files)
        yield root
    else:
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as arc:
            arc.writestr("bundle/manifest.json", manifest_bytes)
            for rel, data in files.items():
                arc.writestr(f"bundle/{rel}", data)
        with zipfile.ZipFile(io.BytesIO(buf.getvalue())) as arc:
            yield zipfile.Path(arc, "bundle/")


@pytest.mark.parametrize(
    ("storage", "mode"),
    [
        ("filesystem", "manifest_cap"),
        ("zip", "declared_resource"),
        ("filesystem", "actual_resource"),
    ],
)
def test_bundle_read_caps_reject_without_unbounded_reads(
    source: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, storage: str, mode: str
) -> None:
    manifest, files = build_bundle(source)
    if mode == "manifest_cap":
        monkeypatch.setattr(resource_bundle, "MAX_MANIFEST_BYTES", 64)
        manifest_bytes = b" " * 256
    else:
        monkeypatch.setattr(resource_bundle, "MAX_RESOURCE_BYTES", max(map(len, files.values())))
        target = (
            manifest["files"][0]["path"] if mode == "declared_resource" else "templates/spec.md"
        )
        if mode == "declared_resource":
            manifest["files"][0]["size"] = resource_bundle.MAX_RESOURCE_BYTES + 1
        files[target] = b"x" * (resource_bundle.MAX_RESOURCE_BYTES + 100)
        manifest_bytes = json.dumps(manifest).encode()
    with _bounded_bundle(tmp_path, storage, manifest_bytes, files) as root:
        with pytest.raises(ValueError):
            read_bundle(root)


def test_builder_limits_zip_duplicates_and_invalid_manifest(
    source: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (source / "pyproject.toml").write_text('[project]\nversion = "1.0.0"\n', encoding="utf-8")
    (source / "src/aiflow/__init__.py").write_text('__version__ = "1.0.0"\n', encoding="utf-8")
    for rel in PATHS:
        p = source / ".ai" / rel
        if rel.startswith("policy/"):
            p.write_bytes(
                (
                    'schema_version: "1.0"\npolicy_version: "2.6.0"\n'
                    f"policy_kind: {resource_bundle.POLICIES[p.name]}\n"
                ).encode()
            )
        else:
            p.write_bytes(b"{}\n")
    monkeypatch.setattr(resource_bundle, "MAX_RESOURCE_BYTES", 128)
    monkeypatch.setattr(resource_bundle, "MAX_BUNDLE_BYTES", 4096)
    (source / ".ai/templates/spec.md").write_bytes(b"x" * 129)
    with pytest.raises(ValueError, match="size limit"):
        build_bundle(source)
    monkeypatch.undo()

    manifest, files = build_bundle(source)
    buf = io.BytesIO()
    with warnings.catch_warnings(), zipfile.ZipFile(buf, "w") as arc:
        warnings.filterwarnings("ignore", message="Duplicate name:", category=UserWarning)
        arc.writestr("bundle/manifest.json", json.dumps(manifest))
        for rel, data in files.items():
            arc.writestr(f"bundle/{rel}", data)
        arc.writestr("bundle/schemas/task.schema.json", files["schemas/task.schema.json"])
    with zipfile.ZipFile(io.BytesIO(buf.getvalue())) as arc:
        with pytest.raises(ValueError, match="bundle contains a duplicate path"):
            read_bundle(zipfile.Path(arc, "bundle/"))

    root = tmp_path / "cli-ver"
    _write_tree(root, json.dumps(manifest).encode(), files)
    monkeypatch.setattr(aiflow, "__version__", "9.0.0")
    with pytest.raises(ValueError, match="incompatible"):
        read_bundle(root)
    monkeypatch.undo()

    for chg in (
        "missing_manifest",
        "bad_hash",
        "bad_policy_version",
        "extra_directory",
        "invalid_json",
    ):
        r = tmp_path / f"m-{chg}"
        man = deepcopy(manifest)
        _write_tree(r, json.dumps(man).encode(), files)
        if chg == "missing_manifest":
            (r / "manifest.json").unlink()
        elif chg == "extra_directory":
            (r / "unexpected").mkdir()
        elif chg == "invalid_json":
            (r / "manifest.json").write_text("{", encoding="utf-8")
        else:
            if chg == "bad_hash":
                man["files"][0]["sha256"] = "0" * 64
            else:
                man["policy_version"] = "9.0.0"
            (r / "manifest.json").write_text(json.dumps(man), encoding="utf-8")
        with pytest.raises(ValueError):
            read_bundle(r)


def test_manifest_in_contracts_policy_and_bundle_allowlists_stay_aligned() -> None:
    assert len(resource_bundle.SCHEMAS) == len(set(resource_bundle.SCHEMAS))
    assert set(resource_bundle.SCHEMAS) == set(SCHEMA_FILES)
    assert resource_bundle.POLICIES == dict(POLICY_FILES)
    assert set(resource_bundle.RESOURCE_KINDS) == PATHS

    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert pyproject["project"]["version"] == aiflow.__version__ == resource_bundle.CLI_VERSION

    for name in POLICY_FILES:
        doc = yaml.safe_load((ROOT / ".ai/policy" / name).read_text(encoding="utf-8"))
        assert isinstance(doc, dict)
        assert doc.get("policy_version") == resource_bundle.POLICY_VERSION

    included: list[str] = []
    for raw_line in (ROOT / "MANIFEST.in").read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        assert line.startswith("include "), f"Unexpected MANIFEST.in directive: {line}"
        included.append(line.removeprefix("include ").strip())

    assert len(included) == len(set(included)), "Duplicate entries in MANIFEST.in"
    expected_manifest = {f".ai/{rel}" for rel in resource_bundle.RESOURCE_KINDS} | {"README.md"}
    assert set(included) == expected_manifest
