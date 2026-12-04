"""Resource-bundle contract tests, enabled when the bundle is implemented."""

from __future__ import annotations

import hashlib
import importlib
import io
import json
import stat
import zipfile
from importlib.resources.abc import Traversable
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[2]
_SCHEMAS = (
    "approval ask-options classification decision-unit event evidence mutation-evidence "
    "mutation-manifest observation observation-decision policy review-context review-record "
    "task verifier-context"
).split()
PATHS = (
    {f"schemas/{n}.schema.json" for n in _SCHEMAS}
    | {f"policy/{n}.yaml" for n in ("hard-rules", "permissions", "routing", "verification-levels")}
    | {"templates/spec.md"}
)

_resource_source = ROOT / "src/aiflow/resource_bundle.py"
try:
    _resource_source.lstat()
except FileNotFoundError:
    pytestmark = pytest.mark.skip(reason="resource bundle is not implemented on this baseline")
else:
    _mod = importlib.import_module("aiflow.resource_bundle")
    if (
        getattr(_mod, "__file__", None) is None
        or Path(_mod.__file__).resolve() != _resource_source.resolve()
    ):
        raise ImportError("resource bundle imported outside this checkout")


@pytest.fixture
def bundle(tmp_path: Path):
    mod = importlib.import_module("aiflow.resource_bundle")
    manifest, files = mod.build_bundle(ROOT)
    root = tmp_path / "bundle"
    root.mkdir()
    for rel, data in files.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_bytes(data)
    (root / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    return mod, root, manifest, files


def _zip_bundle(manifest: dict, files: dict[str, bytes], member_type: int) -> bytes:
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as arc:
        arc.writestr("bundle/manifest.json", json.dumps(manifest))
        for rel, data in files.items():
            if rel == "templates/spec.md":
                info = zipfile.ZipInfo(f"bundle/{rel}")
                info.create_system = 3
                info.external_attr = (member_type | 0o600) << 16
                arc.writestr(info, data)
            else:
                arc.writestr(f"bundle/{rel}", data)
    return out.getvalue()


def test_bundle_contains_exact_canonical_source_resources(bundle) -> None:
    mod, root, manifest, files = bundle
    assert set(files) == PATHS
    assert mod.read_bundle(root) == (manifest, files)
    entries = {e["path"]: e for e in manifest["files"]}
    assert set(entries) == PATHS
    for rel in PATHS:
        expected = (ROOT / ".ai" / rel).read_bytes().replace(b"\r\n", b"\n")
        assert files[rel] == expected and entries[rel]["size"] == len(expected)
        assert entries[rel]["sha256"] == hashlib.sha256(expected).hexdigest()


@pytest.mark.parametrize("corruption", ["altered", "missing", "extra"])
def test_bundle_rejects_altered_missing_or_extra_resource(bundle, corruption: str) -> None:
    mod, root, _, _ = bundle
    if corruption == "altered":
        (root / "templates/spec.md").write_bytes(b"altered\n")
    elif corruption == "missing":
        (root / "templates/spec.md").unlink()
    else:
        (root / "templates/extra.md").write_bytes(b"extra\n")
    with pytest.raises(ValueError):
        mod.read_bundle(root)


@pytest.mark.parametrize(
    ("member_type", "expected_ok"),
    [
        (stat.S_IFLNK, False),
        (stat.S_IFIFO, False),
        (stat.S_IFCHR, False),
        (stat.S_IFBLK, False),
        (stat.S_IFSOCK, False),
        (0, True),
    ],
    ids=["symlink", "fifo", "chr", "blk", "sock", "unspecified"],
)
def test_bundle_zip_member_type_validation(bundle, member_type: int, expected_ok: bool) -> None:
    mod, _, manifest, files = bundle
    with zipfile.ZipFile(io.BytesIO(_zip_bundle(manifest, files, member_type))) as arc:
        assert (
            stat.S_IFMT(arc.getinfo("bundle/templates/spec.md").external_attr >> 16) == member_type
        )
        target = zipfile.Path(arc, "bundle/")
        if expected_ok:
            assert mod.read_bundle(target) == (manifest, files)
        else:
            with pytest.raises(ValueError):
                mod.read_bundle(target)


def test_bundle_rejects_unknown_traversable_before_access() -> None:
    mod = importlib.import_module("aiflow.resource_bundle")
    accesses: list[str] = []

    def unexpected(op: str):
        accesses.append(op)
        raise AssertionError(f"unsupported Traversable accessed: {op}")

    class UnknownTraversable(Traversable):
        @property
        def name(self):
            return unexpected("name")

        def iterdir(self):
            return unexpected("iterdir")

        def is_dir(self) -> bool:
            return unexpected("is_dir")

        def is_file(self) -> bool:
            return unexpected("is_file")

        def joinpath(self, *d: str):
            return unexpected("joinpath")

        def open(self, *a, **k):
            return unexpected("open")

    with pytest.raises(ValueError):
        mod.read_bundle(UnknownTraversable())
    assert accesses == []


def test_source_rejects_file_with_unknown_link_count(monkeypatch: pytest.MonkeyPatch) -> None:
    mod, target, orig = (
        importlib.import_module("aiflow.resource_bundle"),
        ROOT / ".ai/templates/spec.md",
        Path.lstat,
    )
    monkeypatch.setattr(
        Path,
        "lstat",
        lambda p: (
            SimpleNamespace(
                st_mode=orig(p).st_mode,
                st_nlink=0,
                st_file_attributes=getattr(orig(p), "st_file_attributes", 0),
            )
            if p == target
            else orig(p)
        ),
    )
    with pytest.raises(ValueError):
        mod.build_bundle(ROOT)
