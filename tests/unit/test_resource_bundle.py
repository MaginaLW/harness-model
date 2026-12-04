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
import warnings
import zipfile
from contextlib import contextmanager
from copy import deepcopy
from pathlib import Path

import pytest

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


@pytest.mark.parametrize("kind", ["symlink", "junction"])
@pytest.mark.parametrize("target_kind", [".ai", ".ai/schemas", "src/aiflow", "root", "bundle_root"])
def test_links_are_rejected_without_changing_outside_files(
    source: Path, tmp_path: Path, kind: str, target_kind: str
) -> None:
    if target_kind == "bundle_root":
        outside, link = tmp_path / "outside-bundle", tmp_path / "bundle-link"
        m, f = build_bundle(source)
        _write_tree(outside, json.dumps(m).encode(), f)
        fn, arg = read_bundle, link
    elif target_kind == "root":
        link, outside = tmp_path / "source-link", source
        fn, arg = build_bundle, link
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
    assert set(files) == PATHS
    assert set(manifest) == {
        "schema_version",
        "bundle_version",
        "compatible_cli_versions",
        "policy_version",
        "files",
    }
    assert manifest["schema_version"] == "1.0" and manifest["bundle_version"] == "1.0"
    assert (
        manifest["compatible_cli_versions"] == ["0.5.0"] and manifest["policy_version"] == "2.6.0"
    )
    entries = manifest["files"]
    assert [e["path"] for e in entries] == sorted(PATHS)
    for e in entries:
        rel = e["path"]
        assert set(e) == {"path", "kind", "size", "sha256"}
        assert (
            e["kind"]
            == {"schemas": "schema", "policy": "policy", "templates": "template"}[
                rel.split("/", 1)[0]
            ]
        )
        assert (
            e["size"] == len(files[rel]) and e["sha256"] == hashlib.sha256(files[rel]).hexdigest()
        )
        assert b"\r" not in files[rel]
        files[rel].decode("utf-8")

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
        (".ai/policy/routing.yaml", b'policy_version: "9.0.0"\n', None),
        ("pyproject.toml", b"[project\n", "(?:cannot verify|incompatible) CLI version"),
        (
            "pyproject.toml",
            b'[project]\nversion = "9.0.0"\n',
            "(?:cannot verify|incompatible) CLI version",
        ),
        (
            "src/aiflow/__init__.py",
            b"__version__ = \n",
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
        (".ai/policy/routing.yaml", b"- list\n", "incompatible Policy seed metadata"),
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
    if payload is None:
        target.unlink()
    elif payload == b'policy_version: "9.0.0"\n':
        target.write_text(
            target.read_text(encoding="utf-8").replace(
                'policy_version: "2.6.0"', 'policy_version: "9.0.0"'
            ),
            encoding="utf-8",
        )
    else:
        target.write_bytes(payload)
    with pytest.raises(ValueError, match=match):
        build_bundle(source)


def test_source_type_permission_and_path_guards(
    source: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    schema = source / ".ai/schemas/task.schema.json"
    schema.rename(source / "saved-schema")
    schema.mkdir()
    with pytest.raises(ValueError, match="resource file is not an ordinary file"):
        build_bundle(source)
    schema.rmdir()
    (source / "saved-schema").rename(schema)
    tpl_dir = source / ".ai/templates"
    tpl_dir.rename(source / "saved-templates")
    tpl_dir.write_bytes(b"not a dir")
    with pytest.raises(ValueError, match="resource directory is not a directory"):
        build_bundle(source)
    tpl_dir.unlink()
    (source / "saved-templates").rename(tpl_dir)

    orig_open = Path.open
    denied = source / ".ai/templates/spec.md"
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


@pytest.mark.parametrize(
    "relative",
    [
        "src/aiflow/../../../outside",
        ".ai/./schemas",
        ".ai//schemas",
        "/outside",
        "C:/outside",
        ".ai\\schemas/task.schema.json",
    ],
)
def test_source_rejects_unsafe_relative_paths_before_outside_access(
    source: Path, tmp_path: Path, relative: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    outside, orig_lstat = tmp_path / "outside", Path.lstat
    outside.write_bytes(b"preserve\n")
    monkeypatch.setattr(
        Path,
        "lstat",
        lambda p: pytest.fail("attempted to inspect outside") if p == outside else orig_lstat(p),
    )
    with pytest.raises(ValueError, match="resource path is not a safe relative path"):
        _source_file(source, relative)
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


def _track_reads(monkeypatch: pytest.MonkeyPatch, storage: str, limits: dict[str, int]) -> None:
    cls = Path if storage == "filesystem" else zipfile.Path
    orig_open, counts = cls.open, {}

    def guarded_open(path, *args, **kwargs):
        stream, depth = orig_open(path, *args, **kwargs), 0
        for m in ("read", "read1", "readinto"):
            if hasattr(stream, m):
                orig = getattr(stream, m)

                def wrap(orig_fn=orig, m_name=m):
                    def wrapped(*ra, **rk):
                        nonlocal depth
                        depth += 1
                        try:
                            res = orig_fn(*ra, **rk)
                        finally:
                            depth -= 1
                        if depth == 0:
                            sz = res if m_name == "readinto" else len(res)
                            counts[path.name] = counts.get(path.name, 0) + sz
                            assert counts[path.name] <= limits[path.name] + 1
                            assert (
                                sum(c for n, c in counts.items() if n != "manifest.json")
                                <= resource_bundle.MAX_BUNDLE_BYTES + 1
                            )
                        return res

                    return wrapped

                monkeypatch.setattr(stream, m, wrap())
        return stream

    monkeypatch.setattr(cls, "open", guarded_open)


@pytest.mark.parametrize("storage", ["filesystem", "zip"])
@pytest.mark.parametrize(
    "mode", ["manifest_cap", "declared_resource", "declared_total", "actual_resource"]
)
def test_bundle_read_caps_reject_without_unbounded_reads(
    source: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, storage: str, mode: str
) -> None:
    manifest, files = build_bundle(source)
    if mode == "manifest_cap":
        monkeypatch.setattr(resource_bundle, "MAX_MANIFEST_BYTES", 64)
        manifest_bytes, limits = b" " * 256, {"manifest.json": 64}
    else:
        if mode in {"declared_resource", "actual_resource"}:
            monkeypatch.setattr(
                resource_bundle, "MAX_RESOURCE_BYTES", max(map(len, files.values()))
            )
            target = (
                manifest["files"][0]["path"] if mode == "declared_resource" else "templates/spec.md"
            )
            if mode == "declared_resource":
                manifest["files"][0]["size"] = resource_bundle.MAX_RESOURCE_BYTES + 1
            files[target] = b"x" * (resource_bundle.MAX_RESOURCE_BYTES + 100)
        else:
            monkeypatch.setattr(
                resource_bundle, "MAX_BUNDLE_BYTES", sum(map(len, files.values())) // 2
            )
        manifest_bytes = json.dumps(manifest).encode()
        limits = {Path(p).name: resource_bundle.MAX_RESOURCE_BYTES for p in files}
        limits["manifest.json"] = resource_bundle.MAX_MANIFEST_BYTES
    with _bounded_bundle(tmp_path, storage, manifest_bytes, files) as root:
        _track_reads(monkeypatch, storage, limits)
        with pytest.raises(ValueError):
            read_bundle(root)


@pytest.mark.parametrize("content", [b"x" * 129, b"\r\n" * 129])
def test_builder_limits_raw_and_normalized_resources(
    source: Path, monkeypatch: pytest.MonkeyPatch, content: bytes
) -> None:
    (source / "pyproject.toml").write_text('[project]\nversion = "0.5.0"\n', encoding="utf-8")
    (source / "src/aiflow/__init__.py").write_text('__version__ = "0.5.0"\n', encoding="utf-8")
    for rel in PATHS:
        p = source / ".ai" / rel
        p.write_bytes(
            (
                'schema_version: "1.0"\npolicy_version: "2.6.0"\n'
                f"policy_kind: {resource_bundle.POLICIES[p.name]}\n"
            ).encode()
            if rel.startswith("policy/")
            else b"{}\n"
        )
    monkeypatch.setattr(resource_bundle, "MAX_RESOURCE_BYTES", 128)
    monkeypatch.setattr(resource_bundle, "MAX_BUNDLE_BYTES", 4096)
    tpl = source / ".ai/templates/spec.md"
    for ok in (b"x" * 128, b"\r\n" * 128):
        tpl.write_bytes(ok)
        assert len(build_bundle(source)[1]["templates/spec.md"]) == 128
    tpl.write_bytes(content)
    with pytest.raises(ValueError, match="size limit"):
        build_bundle(source)


@pytest.mark.parametrize("conflict", ["resource", "manifest", "directory", "file_directory"])
def test_zip_duplicate_or_conflicting_paths_are_rejected(source: Path, conflict: str) -> None:
    manifest, files = build_bundle(source)
    buf = io.BytesIO()
    with warnings.catch_warnings(), zipfile.ZipFile(buf, "w") as arc:
        warnings.filterwarnings("ignore", message="Duplicate name:", category=UserWarning)
        arc.writestr("bundle/manifest.json", json.dumps(manifest))
        arc.writestr("bundle/schemas/", b"")
        for rel, data in files.items():
            arc.writestr(f"bundle/{rel}", data)
        extra = {
            "resource": ("bundle/schemas/task.schema.json", files["schemas/task.schema.json"]),
            "manifest": ("bundle/manifest.json", json.dumps(manifest)),
            "directory": ("bundle/schemas/", b""),
            "file_directory": ("bundle/schemas", b"file conflicts with directory"),
        }[conflict]
        arc.writestr(*extra)
    before = buf.getvalue()
    with zipfile.ZipFile(io.BytesIO(before)) as arc:
        with pytest.raises(ValueError, match="bundle contains a duplicate path"):
            read_bundle(zipfile.Path(arc, "bundle/"))
    assert buf.getvalue() == before


def test_bundle_rejects_incompatible_running_cli_version(
    source: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "bundle"
    m, f = build_bundle(source)
    _write_tree(root, json.dumps(m).encode(), f)
    monkeypatch.setattr(aiflow, "__version__", "9.0.0")
    with pytest.raises(ValueError, match="bundle is incompatible with the running CLI version"):
        read_bundle(root)


@pytest.mark.parametrize(
    "change",
    [
        "missing_manifest",
        "missing_entry",
        "duplicate_entry",
        "unsafe_path",
        "absolute_path",
        "bad_hash",
        "bad_size",
        "bad_kind",
        "bad_schema_version",
        "bad_bundle_version",
        "bad_cli_version",
        "bad_policy_version",
        "extra_field",
        "duplicate_json_key",
        "invalid_json",
        "extra_directory",
        "invalid_entry",
    ],
)
def test_invalid_manifest_and_contents_are_rejected(
    source: Path, tmp_path: Path, change: str
) -> None:
    manifest, files = build_bundle(source)
    manifest = deepcopy(manifest)
    root = tmp_path / "bundle"
    _write_tree(root, json.dumps(manifest).encode(), files)
    entries = manifest["files"]
    first = entries[0]
    mutations = {
        "missing_entry": lambda: entries.pop(),
        "duplicate_entry": lambda: entries.append(deepcopy(first)),
        "unsafe_path": lambda: first.__setitem__("path", "../outside"),
        "absolute_path": lambda: first.__setitem__("path", "/outside"),
        "bad_hash": lambda: first.__setitem__("sha256", "0" * 64),
        "bad_size": lambda: first.__setitem__("size", first["size"] + 1),
        "bad_kind": lambda: first.__setitem__("kind", "unknown"),
        "bad_schema_version": lambda: manifest.__setitem__("schema_version", "9.0"),
        "bad_bundle_version": lambda: manifest.__setitem__("bundle_version", "9.0"),
        "bad_cli_version": lambda: manifest.__setitem__("compatible_cli_versions", ["9.0.0"]),
        "bad_policy_version": lambda: manifest.__setitem__("policy_version", "9.0.0"),
        "extra_field": lambda: manifest.__setitem__("extra", True),
        "invalid_entry": lambda: entries.__setitem__(0, {"path": first["path"]}),
    }
    if change == "missing_manifest":
        (root / "manifest.json").unlink()
    elif change == "extra_directory":
        (root / "unexpected").mkdir()
    elif change == "duplicate_json_key":
        (root / "manifest.json").write_text(
            '{"schema_version":"1.0",' + json.dumps(manifest)[1:], encoding="utf-8"
        )
    elif change == "invalid_json":
        (root / "manifest.json").write_text("{", encoding="utf-8")
    else:
        mutations[change]()
        (root / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    with pytest.raises(ValueError):
        read_bundle(root)
