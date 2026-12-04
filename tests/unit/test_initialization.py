"""Public initialization behavior in small, disposable Git repositories."""

from __future__ import annotations

import hashlib
import importlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Iterator
from copy import deepcopy
from pathlib import Path
from uuid import UUID

import pytest
from initialization_helpers import PortableFilesystem
from initialization_helpers import fixture_git as git
from initialization_helpers import snapshot_tree as tree

from aiflow.errors import AiflowError
from aiflow.resource_bundle import (
    MAX_BUNDLE_BYTES,
    MAX_RESOURCE_BYTES,
    RESOURCE_KINDS,
    build_bundle,
)
from tests._support import seed_tree_sha256 as _seed_tree_sha256

ROOT = Path(__file__).resolve().parents[2]
SOURCE = ROOT / "src/aiflow/initialization.py"
try:
    SOURCE.lstat()
except FileNotFoundError:
    pytestmark = pytest.mark.skip(reason="initialization is not implemented on this baseline")
else:
    initialization = importlib.import_module("aiflow.initialization")
    if (
        initialization.__file__ is None
        or Path(initialization.__file__).resolve() != SOURCE.resolve()
    ):
        raise ImportError("initialization is not loaded from the tested checkout")


@pytest.fixture(scope="module")
def initialization_seed(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Path]:
    root = tmp_path_factory.mktemp("initialization-seed")
    git(root, "init", "--template=", "-b", "feature")
    (root / "README.md").write_bytes(b"Fixture source only.\n")
    (root / "pyproject.toml").write_bytes(
        b'[project]\nname = "initialization-fixture"\nversion = "0.0.0"\n'
    )
    (root / "example.py").write_bytes(b'"""Synthetic Python target; no V1/V2 run is claimed."""\n')
    (root / ".gitignore").write_bytes(b".private/\n")
    (root / "folder").mkdir()
    (root / "folder/source.txt").write_bytes(b"unchanged\n")
    git(root, "add", "README.md", "pyproject.toml", "example.py", ".gitignore", "folder/source.txt")
    git(
        root,
        "-c",
        "user.name=AI Flow Test",
        "-c",
        "user.email=init@example.invalid",
        "commit",
        "-m",
        "baseline",
    )
    digest = _seed_tree_sha256(root)
    yield root
    assert _seed_tree_sha256(root) == digest


@pytest.fixture
def repository(tmp_path: Path, initialization_seed: Path) -> Path:
    root = tmp_path / "repository"
    shutil.copytree(initialization_seed, root)
    return root


@pytest.fixture(scope="module")
def initialization_bundle(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Path]:
    root = tmp_path_factory.mktemp("initialization-bundle")
    manifest, resources = build_bundle(ROOT)
    for rel, data in resources.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_bytes(data)
    (root / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    digest = _seed_tree_sha256(root)
    yield root
    assert _seed_tree_sha256(root) == digest


@pytest.fixture
def readonly_bundle(initialization_bundle: Path) -> Path:
    return initialization_bundle


@pytest.fixture
def bundle(tmp_path: Path, initialization_bundle: Path) -> Path:
    root = tmp_path / "bundle"
    shutil.copytree(initialization_bundle, root)
    return root


@pytest.fixture(scope="module")
def readonly_repository(
    tmp_path_factory: pytest.TempPathFactory, initialization_seed: Path
) -> Iterator[Path]:
    root = tmp_path_factory.mktemp("readonly-repository") / "repository"
    shutil.copytree(initialization_seed, root)
    digest = _seed_tree_sha256(root)
    yield root
    assert _seed_tree_sha256(root) == digest


@pytest.fixture(scope="module")
def readonly_preview_context(
    readonly_repository: Path, initialization_bundle: Path
) -> Iterator[tuple[Path, Path, dict]]:
    candidate = preview(readonly_repository, initialization_bundle)
    digest = _seed_tree_sha256(readonly_repository)
    yield readonly_repository, initialization_bundle, candidate
    assert _seed_tree_sha256(readonly_repository) == digest


def preview(repository: Path, bundle: Path) -> dict:
    return initialization.preview_initialization(repository, bundle_root=bundle)


def review(candidate: dict) -> dict:
    return {
        "schema_version": "1.0",
        "kind": "aiflow-policy-review",
        "preview_sha256": candidate["preview_sha256"],
        "repository_id": candidate["repository_id"],
        "profile": candidate["profile"],
        "policy_version": candidate["policy"]["policy_version"],
        "policies": [
            {"path": e["path"], "sha256": e["sha256"]} for e in candidate["policy"]["files"]
        ],
        "reviewer": "independent-test-reviewer",
        "outcome": "APPROVE",
    }


def apply(repository: Path, candidate: dict, bundle: Path, decision: dict | None = None) -> dict:
    return initialization.apply_initialization(
        repository,
        candidate,
        review(candidate) if decision is None else decision,
        bundle_root=bundle,
    )


def _canonical_json(value: object) -> bytes:
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
    ).encode("utf-8")


def _numeric_member(doc: dict, field: str) -> tuple[dict, str]:
    if field == "policy-size":
        return doc["policy"]["files"][0], "size"
    if field in {"resource-size", "identity-size"}:
        path = ".ai/templates/spec.md" if field == "resource-size" else ".ai/repository-id"
        return next(row for row in doc["objects"] if row["path"] == path), "size"
    owner = doc
    parts = field.split(".")
    for part in parts[:-1]:
        owner = owner[int(part) if part.isdecimal() else part]
    return owner, parts[-1]


def _require_windows_apply() -> None:
    if sys.platform != "win32":
        pytest.skip("actual installation is supported only on Windows NTFS")


def _require_native_apply() -> None:
    if sys.platform != "win32" and os.name != "posix":
        pytest.skip("actual installation is supported only on Windows NTFS or POSIX")


@pytest.fixture
def native_filesystem() -> None:
    """Select the actual helper instead of the portable state-machine model."""


@pytest.fixture(autouse=True)
def portable_filesystem(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch):
    if "native_filesystem" in request.fixturenames:
        yield
        return
    PortableFilesystem.instances = []
    monkeypatch.setattr(initialization, "WindowsFilesystem", PortableFilesystem)
    yield
    leaked = sum(len(inst.handles) for inst in PortableFilesystem.instances)
    for inst in PortableFilesystem.instances:
        for h in list(inst.handles):
            inst.close(h)
    assert leaked == 0, "initialization left fixture object handles open"


@pytest.fixture(scope="module")
def complete_installation_seed(
    tmp_path_factory: pytest.TempPathFactory, initialization_seed: Path, initialization_bundle: Path
) -> Iterator[Path]:
    root = tmp_path_factory.mktemp("completed-initialization") / "repository"
    shutil.copytree(initialization_seed, root)
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(initialization, "WindowsFilesystem", PortableFilesystem)
        candidate = preview(root, initialization_bundle)
        assert apply(root, candidate, initialization_bundle)["phase"] == "installed"
    assert all(not inst.handles for inst in PortableFilesystem.instances)
    initialization.require_initialization_ready(root)
    digest = _seed_tree_sha256(root)
    yield root
    assert _seed_tree_sha256(root) == digest


@pytest.fixture
def installed_repository(tmp_path: Path, complete_installation_seed: Path) -> Path:
    root = tmp_path / "installed-repository"
    shutil.copytree(complete_installation_seed, root)
    return root


def test_preview_read_only_dirty_ignored_detached_and_fsmonitor(
    readonly_repository: Path, repository: Path, readonly_bundle: Path
) -> None:
    before, b_before = tree(readonly_repository), tree(readonly_bundle)
    first = preview(readonly_repository, readonly_bundle)
    second = preview(readonly_repository / "folder", readonly_bundle)
    assert tree(readonly_repository) == before and tree(readonly_bundle) == b_before
    assert (
        first["schema_version"] == "1.0"
        and first["kind"] == "aiflow-init-preview"
        and first["profile"] == "native-python-v1"
    )
    ident = UUID(first["repository_id"])
    assert ident.version == 4 and str(ident) == first["repository_id"] != second["repository_id"]
    assert (
        first["target"] == second["target"]
        and len(first["preview_sha256"]) == 64
        and not (readonly_repository / ".ai").exists()
    )

    (repository / "README.md").write_bytes(b"user work\n")
    (repository / "untracked.txt").write_bytes(b"not installer\n")
    (repository / ".private").mkdir()
    (repository / ".private/secret.txt").write_bytes(b"private-fixture-marker-do-not-copy")
    marker, h = repository / ".git/fsmonitor-was-called", repository / ".git/untrusted-fsmonitor.py"
    h.write_text(
        f"from pathlib import Path\nPath({str(marker)!r}).write_text('bad')\n", encoding="utf-8"
    )
    git(repository, "config", "core.fsmonitor", f'"{sys.executable}" "{h}"')
    r_before = tree(repository)
    cand = preview(repository, readonly_bundle)
    assert (
        tree(repository) == r_before
        and not marker.exists()
        and b"private-fixture-marker-do-not-copy" not in json.dumps(cand).encode()
    )

    git(repository, "switch", "-c", "DETACHED")
    br = preview(repository, readonly_bundle)
    git(repository, "switch", "--detach", "HEAD")
    assert br["target"] != preview(repository, readonly_bundle)["target"]


@pytest.mark.parametrize("profile", ["node-v0", "node-v1", "", "python", None, 1])
def test_unsupported_profile_rejects_read_only(
    readonly_repository: Path, readonly_bundle: Path, profile: object
) -> None:
    before = tree(readonly_repository)
    with pytest.raises(AiflowError):
        initialization.preview_initialization(
            readonly_repository, bundle_root=readonly_bundle, profile=profile
        )
    assert tree(readonly_repository) == before


@pytest.mark.parametrize(
    "content",
    [None, b"", b"not valid [toml", b"[project]\n", b"[project]\nname=1\n", b"package_json"],
)
def test_python_target_project_validation(
    repository: Path, readonly_bundle: Path, content: bytes | None
) -> None:
    if content == b"package_json":
        (repository / "package.json").write_bytes(
            b'{"name":"node-fixture","scripts":{"check":"true"}}'
        )
    elif content is None:
        (repository / "pyproject.toml").unlink()
    else:
        (repository / "pyproject.toml").write_bytes(content)
    before = tree(repository)
    with pytest.raises(AiflowError):
        preview(repository, readonly_bundle)
    assert tree(repository) == before


@pytest.mark.parametrize(
    ("kind", "name"),
    [
        ("unlink", "manifest.json"),
        ("unlink", "schemas/policy.schema.json"),
        ("unlink", "policy/routing.yaml"),
        ("append", "schemas/policy.schema.json"),
        ("append", "policy/routing.yaml"),
        ("append", "templates/spec.md"),
        ("extra", "unexpected.txt"),
    ],
)
def test_bundle_material_tampering_rejects_read_only(
    readonly_repository: Path, bundle: Path, kind: str, name: str
) -> None:
    target = bundle / name
    if kind == "unlink":
        target.unlink()
    elif kind == "append":
        target.write_bytes(target.read_bytes() + b"\nchanged\n")
    else:
        target.write_bytes(b"unknown\n")
    before = tree(readonly_repository)
    with pytest.raises(AiflowError):
        preview(readonly_repository, bundle)
    assert tree(readonly_repository) == before


@pytest.mark.parametrize(
    "change", ["missing", "extra", "invalid", "hardlink", "directory", "weaker-schema"]
)
def test_policy_candidate_guards(
    readonly_repository: Path, readonly_bundle: Path, tmp_path: Path, change: str
) -> None:
    cand_dir = tmp_path / "candidate-policy"
    shutil.copytree(readonly_bundle / "policy", cand_dir)
    path = cand_dir / "routing.yaml"
    if change == "missing":
        path.unlink()
    elif change == "extra":
        (cand_dir / "unreviewed.yaml").write_bytes(b"unreviewed\n")
    elif change == "invalid":
        path.write_bytes(b"not: [valid, yaml\n")
    elif change == "hardlink":
        os.link(path, tmp_path / "shared-policy.yaml")
    elif change == "directory":
        path.unlink()
        path.mkdir()
    else:
        (cand_dir / "policy.schema.json").write_bytes(b"{}")
        path.write_bytes(b"arbitrary: true\n")
    before = tree(readonly_repository)
    with pytest.raises(AiflowError):
        initialization.preview_initialization(
            readonly_repository, bundle_root=readonly_bundle, policy_directory=cand_dir
        )
    assert tree(readonly_repository) == before


def test_policy_review_byte_binding_concurrent_edit_and_aggregate_cap(
    repository: Path,
    readonly_repository: Path,
    readonly_bundle: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from aiflow.contracts import schema_directory_context
    from aiflow.policy import POLICY_FILES, load_policy_bundle

    cand_dir = tmp_path / "cand"
    shutil.copytree(readonly_bundle / "policy", cand_dir)
    init = initialization.preview_initialization(
        readonly_repository, bundle_root=readonly_bundle, policy_directory=cand_dir
    )
    dec = review(init)
    with (cand_dir / "routing.yaml").open("ab") as s:
        s.write(b"\n# byte change\n")
    before = tree(readonly_repository)
    with pytest.raises(AiflowError):
        initialization.apply_initialization(
            readonly_repository, init, dec, bundle_root=readonly_bundle, policy_directory=cand_dir
        )
    assert tree(readonly_repository) == before

    pdir2 = tmp_path / "cand2"
    shutil.copytree(readonly_bundle / "policy", pdir2)
    routing = pdir2 / "routing.yaml"
    orig_ino = routing.stat().st_ino
    cand2 = initialization.preview_initialization(
        repository, bundle_root=readonly_bundle, policy_directory=pdir2
    )
    flush, changed = PortableFilesystem.flush, False

    def edit_during_apply(self, handle):
        nonlocal changed
        flush(self, handle)
        if not changed:
            with routing.open("ab") as s:
                s.write(b"\n# concurrent\n")
            changed = True

    monkeypatch.setattr(PortableFilesystem, "flush", edit_during_apply)
    with pytest.raises(AiflowError):
        initialization.apply_initialization(
            repository, cand2, review(cand2), bundle_root=readonly_bundle, policy_directory=pdir2
        )
    assert (
        changed
        and routing.stat().st_ino == orig_ino
        and not (repository / ".ai/repository-id").exists()
    )

    large_dir = tmp_path / "large"
    shutil.copytree(readonly_bundle / "policy", large_dir)
    with schema_directory_context(readonly_bundle / "schemas"):
        orig_pol = load_policy_bundle(
            readonly_repository, policy_directory=readonly_bundle / "policy"
        )
    for n in POLICY_FILES:
        p = large_dir / n
        orig_b = p.read_bytes()
        p.write_bytes(orig_b + b"\n#" + b"x" * (MAX_RESOURCE_BYTES - len(orig_b) - 3) + b"\n")
    with schema_directory_context(readonly_bundle / "schemas"):
        assert (
            load_policy_bundle(readonly_repository, policy_directory=large_dir).sha256
            == orig_pol.sha256
        )
    assert sum(p.stat().st_size for p in large_dir.iterdir()) == MAX_BUNDLE_BYTES
    with pytest.raises(AiflowError):
        initialization.preview_initialization(
            readonly_repository, bundle_root=readonly_bundle, policy_directory=large_dir
        )
    assert not (readonly_repository / ".ai").exists()


@pytest.mark.parametrize("kind", ["directory", "file", "case-alias"])
def test_unknown_ai_created_after_preview_preserved(
    repository: Path, readonly_bundle: Path, kind: str
) -> None:
    cand = preview(repository, readonly_bundle)
    if kind == "file":
        (repository / ".ai").write_bytes(b"unknown\n")
    else:
        d = repository / (".AI" if kind == "case-alias" else ".ai")
        d.mkdir()
        (d / "owner.txt").write_bytes(b"preexisting\n")
    before = tree(repository)
    with pytest.raises(AiflowError):
        apply(repository, cand, readonly_bundle)
    assert tree(repository) == before


@pytest.mark.parametrize(
    "field", ["repository_id", "profile", "preview_sha256", "objects", "target"]
)
def test_tampered_preview_rejected(
    readonly_preview_context: tuple[Path, Path, dict], field: str
) -> None:
    repo, bnd, base = readonly_preview_context
    cand = deepcopy(base)
    dec = review(cand)
    cand[field] = "tampered"
    before = tree(repo)
    with pytest.raises(AiflowError):
        apply(repo, cand, bnd, dec)
    assert tree(repo) == before


@pytest.mark.parametrize(
    ("field", "number_type"),
    [
        ("resource-size", float),
        ("identity-size", float),
        ("policy-size", float),
        ("target.file_count", float),
        ("target.python_source_count", bool),
        ("target.untracked_count", bool),
        ("target.root_identity.device", float),
        ("target.ancestors.0.device", float),
    ],
)
def test_rehashed_preview_rejects_wrong_numeric_types(
    readonly_preview_context: tuple[Path, Path, dict], field: str, number_type: type
) -> None:
    repo, bnd, base = readonly_preview_context
    cand = deepcopy(base)
    owner, key = _numeric_member(cand, field)
    orig = owner[key]
    assert type(orig) is int
    owner[key] = number_type(orig)
    cand["preview_sha256"] = hashlib.sha256(
        _canonical_json({k: v for k, v in cand.items() if k != "preview_sha256"})
    ).hexdigest()
    before = tree(repo)
    with pytest.raises(AiflowError):
        apply(repo, cand, bnd, review(cand))
    assert tree(repo) == before and not (repo / ".ai").exists()


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("schema_version", "2.0"),
        ("kind", "another"),
        ("preview_sha256", "0" * 64),
        ("repository_id", "d34142ea-3097-4697-b5f4-6f36d38171da"),
        ("profile", "node-v0"),
        ("policy_version", "0.0.0"),
        ("outcome", "REQUEST_CHANGES"),
        ("reviewer", ""),
        ("reviewer", "   "),
        ("policies", []),
        ("unknown-preview", True),
        ("unknown-review", True),
        ("pol-digest", None),
        ("pol-duplicate", None),
        ("pol-missing", None),
        ("pol-extra", None),
    ],
)
def test_policy_review_validation(
    readonly_preview_context: tuple[Path, Path, dict], field: str, value: object
) -> None:
    repo, bnd, base = readonly_preview_context
    cand, dec = deepcopy(base), review(base)
    if field == "unknown-preview":
        cand["unknown"] = True
    elif field == "unknown-review":
        dec["unknown"] = True
    elif field == "pol-digest":
        dec["policies"][0]["sha256"] = "0" * 64
    elif field == "pol-duplicate":
        dec["policies"][1] = dec["policies"][0].copy()
    elif field == "pol-missing":
        dec["policies"].pop()
    elif field == "pol-extra":
        dec["policies"][0]["unknown"] = True
    else:
        dec[field] = value
    before = tree(repo)
    with pytest.raises(AiflowError):
        apply(repo, cand, bnd, dec)
    assert tree(repo) == before


@pytest.mark.parametrize("drift", ["branch", "head", "index", "tracked", "untracked"])
def test_apply_rejects_git_drift(repository: Path, readonly_bundle: Path, drift: str) -> None:
    cand = preview(repository, readonly_bundle)
    if drift == "branch":
        git(repository, "switch", "-c", "other-branch")
    elif drift == "head":
        git(
            repository,
            "-c",
            "user.name=T",
            "-c",
            "user.email=t@e.invalid",
            "commit",
            "--allow-empty",
            "-m",
            "h",
        )
    elif drift == "index":
        (repository / "README.md").write_bytes(b"staged\n")
        git(repository, "add", "README.md")
    elif drift == "tracked":
        (repository / "README.md").write_bytes(b"later\n")
    else:
        (repository / "later.txt").write_bytes(b"new\n")
    before = tree(repository)
    with pytest.raises(AiflowError):
        apply(repository, cand, readonly_bundle)
    assert tree(repository) == before


def test_apply_bundle_drift_clone_mismatch_and_unsupported_platform(
    readonly_repository: Path,
    bundle: Path,
    readonly_preview_context: tuple[Path, Path, dict],
    tmp_path: Path,
    native_filesystem: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cand = preview(readonly_repository, bundle)
    (bundle / "templates/spec.md").write_bytes(b"changed\n")
    with pytest.raises(AiflowError):
        apply(readonly_repository, cand, bundle)

    repo, bnd, base = readonly_preview_context
    clone = tmp_path / "clone"
    shutil.copytree(repo, clone)
    before_c = tree(clone)
    with pytest.raises(AiflowError):
        apply(clone, deepcopy(base), bnd)
    assert tree(clone) == before_c

    monkeypatch.setattr(initialization, "_platform_name", lambda: "unsupported")
    before_r = tree(repo)
    with pytest.raises(AiflowError) as err:
        apply(repo, deepcopy(base), bnd)
    assert err.value.code == "INITIALIZATION_UNSUPPORTED" and tree(repo) == before_r


def test_install_replay_resume_partial_and_atomic_publication_guards(
    repository: Path, readonly_bundle: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cand = preview(repository, readonly_bundle)
    orig = tree(repository)
    assert apply(repository, cand, readonly_bundle)["phase"] == "installed"
    assert (repository / ".ai/repository-id").read_text("utf-8").strip() == cand["repository_id"]
    assert not (repository / ".ai/.repository-id.pending").exists()
    for rel in RESOURCE_KINDS:
        assert (repository / ".ai" / rel).read_bytes() == (readonly_bundle / rel).read_bytes()
    assert {k: v for k, v in tree(repository).items() if k.split("/")[0] != ".ai"} == orig
    assert (
        not (repository / ".ai/bootstrap-mode.yaml").exists()
        and not (repository / ".ai/tasks").exists()
    )
    initialization.require_initialization_ready(repository)

    snap = tree(repository)
    assert (
        apply(repository, cand, readonly_bundle)["phase"] == "already_complete"
        and tree(repository) == snap
    )


def test_interruption_resume_partial_write_flush_and_competitor_guards(
    repository: Path,
    initialization_seed: Path,
    readonly_bundle: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Verified interruption resumes original UUID without rewriting completed files
    cand = preview(repository, readonly_bundle)
    orig_create = PortableFilesystem.create_file

    def stop_at_task(self, parent, name, **kw):
        if name == "task.schema.json":
            raise AiflowError("interrupt")
        return orig_create(self, parent, name, **kw)

    monkeypatch.setattr(PortableFilesystem, "create_file", stop_at_task)
    with pytest.raises(AiflowError):
        apply(repository, cand, readonly_bundle)
    partial = tree(repository)
    monkeypatch.setattr(PortableFilesystem, "create_file", orig_create)
    resumed = apply(repository, cand, readonly_bundle)
    assert resumed["phase"] == "resumed" and resumed["repository_id"] == cand["repository_id"]
    final = tree(repository)
    for k, v in partial.items():
        if not k.endswith(".repository-id.pending"):
            assert final[k] == v

    # Partial write, flush failures, and publication races in clean copies
    for mode in (
        "partial_write",
        "flush_first",
        "flush_complete",
        "race_dir",
        "race_id",
        "wrong_name",
    ):
        r = repository.parent / f"r-{mode}"
        shutil.copytree(initialization_seed, r)
        c = preview(r, readonly_bundle)
        if mode == "partial_write":
            res_bytes = (readonly_bundle / "schemas/task.schema.json").read_bytes()
            ow = PortableFilesystem.write
            monkeypatch.setattr(
                PortableFilesystem,
                "write",
                lambda s, h, d: (
                    (ow(s, h, d[:11]), (_ for _ in ()).throw(AiflowError("pw")))
                    if d == res_bytes
                    else ow(s, h, d)
                ),
            )
            with pytest.raises(AiflowError):
                apply(r, c, readonly_bundle)
            monkeypatch.setattr(PortableFilesystem, "write", ow)
            b = tree(r)
            with pytest.raises(AiflowError):
                apply(r, c, readonly_bundle)
            assert tree(r) == b and not (r / ".ai/repository-id").exists()
        elif mode in {"flush_first", "flush_complete"}:
            of, cnt = PortableFilesystem.flush, 0

            def ff(s, h, m=mode):
                nonlocal cnt
                cnt += 1
                if (m == "flush_first" and cnt == 1) or s.handles[h][
                    "path"
                ].name == "init-complete.json":
                    raise AiflowError("ff")
                return of(s, h)

            monkeypatch.setattr(PortableFilesystem, "flush", ff)
            with pytest.raises(AiflowError):
                apply(r, c, readonly_bundle)
            monkeypatch.setattr(PortableFilesystem, "flush", of)
            assert not (r / ".ai/repository-id").exists()
            with pytest.raises(AiflowError):
                initialization.require_initialization_ready(r)
        elif mode == "race_dir":
            foreign = r / ".ai/foreign.txt"
            oc = PortableFilesystem.create_directory
            monkeypatch.setattr(
                PortableFilesystem,
                "create_directory",
                lambda s, p, n, **k: (
                    (foreign.parent.mkdir(), foreign.write_bytes(b"comp\n"))
                    if n == ".ai"
                    else None,
                    oc(s, p, n, **k),
                )[1],
            )
            with pytest.raises(AiflowError):
                apply(r, c, readonly_bundle)
            monkeypatch.setattr(PortableFilesystem, "create_directory", oc)
            assert foreign.read_bytes() == b"comp\n" and [
                p.name for p in foreign.parent.iterdir()
            ] == ["foreign.txt"]
        else:
            op = PortableFilesystem.rename_no_replace
            target_p = r / (
                ".ai/repository-id" if mode == "race_id" else ".ai/repository-id-unexpected"
            )
            monkeypatch.setattr(
                PortableFilesystem,
                "rename_no_replace",
                (lambda s, h, t: (target_p.write_bytes(b"comp\n"), op(s, h, t))[1])
                if mode == "race_id"
                else (lambda s, h, t: op(s, h, t.with_name(target_p.name))),
            )
            with pytest.raises(AiflowError):
                apply(r, c, readonly_bundle)
            monkeypatch.setattr(PortableFilesystem, "rename_no_replace", op)
            assert target_p.exists()
            with pytest.raises(AiflowError):
                apply(r, c, readonly_bundle)


@pytest.mark.parametrize(
    "change", ["extra", "resource", "review", "identity", "state", "complete", "hardlink"]
)
def test_ready_and_replay_reject_tampering_or_hardlinks(
    repository: Path, readonly_bundle: Path, tmp_path: Path, change: str
) -> None:
    cand = preview(repository, readonly_bundle)
    apply(repository, cand, readonly_bundle)
    if change == "hardlink":
        os.link(repository / ".ai/templates/spec.md", tmp_path / "hl.md")
    else:
        paths = {
            "resource": "templates/spec.md",
            "review": "policy-review.json",
            "identity": "repository-id",
            "state": "init-state.json",
            "complete": "init-complete.json",
            "extra": "unknown.txt",
        }
        (repository / ".ai" / paths[change]).write_bytes(b"edited\n")
    before = tree(repository)
    with pytest.raises(AiflowError):
        initialization.require_initialization_ready(repository)
    with pytest.raises(AiflowError):
        apply(repository, cand, readonly_bundle)
    assert tree(repository) == before


def test_ready_history_legacy_and_corrupt_state(repository: Path, readonly_bundle: Path) -> None:
    cand = preview(repository, readonly_bundle)
    apply(repository, cand, readonly_bundle)
    (repository / ".ai/tasks/TASK-0001").mkdir(parents=True)
    (repository / ".ai/tasks/TASK-0001/history.txt").write_bytes(b"hist\n")
    before = tree(repository)
    initialization.require_initialization_ready(repository)
    with pytest.raises(AiflowError):
        apply(repository, cand, readonly_bundle)
    assert tree(repository) == before

    leg = repository.parent / "legacy"
    leg.mkdir()
    (leg / ".ai").mkdir()
    (leg / ".ai/repository-id").write_bytes(b"legacy\n")
    b_leg = tree(leg)
    initialization.require_initialization_ready(leg)
    assert tree(leg) == b_leg

    for bad in (b"", b"{}", b"not json", b"[]"):
        (leg / ".ai/init-state.json").write_bytes(bad)
        with pytest.raises(AiflowError):
            initialization.require_initialization_ready(leg)


def test_inspect_migration_and_metadata_privacy(
    installed_repository: Path,
    complete_installation_seed: Path,
    readonly_bundle: Path,
    readonly_repository: Path,
    repository: Path,
) -> None:
    rid = (installed_repository / ".ai/repository-id").read_text("utf-8").strip()
    assert UUID(rid).version == 4
    for fn in ("init-state.json", "policy-review.json", "init-complete.json"):
        raw = (installed_repository / ".ai" / fn).read_bytes()
        assert isinstance(json.loads(raw), dict)
        for p in (installed_repository, complete_installation_seed, readonly_bundle):
            assert str(p).encode() not in raw and p.as_posix().encode() not in raw

    assert initialization.inspect_initialization(readonly_repository) == {
        "schema_version": "1.0",
        "kind": "aiflow-init-inspection",
        "has_history": False,
        "status": "absent",
        "issues": [],
    }
    before = tree(installed_repository)
    mig = initialization.plan_initialization_migration(
        installed_repository, bundle_root=readonly_bundle
    )
    assert initialization.inspect_initialization(installed_repository)[
        "status"
    ] == "complete" and rid in json.dumps(mig)
    assert tree(installed_repository) == before

    for change in ("modified", "missing", "unknown"):
        copy = installed_repository.parent / f"c-{change}"
        shutil.copytree(installed_repository, copy)
        p = copy / ".ai/templates/spec.md"
        p.write_bytes(b"edited\n") if change == "modified" else (
            p.unlink(),
            p.mkdir() if change == "unknown" else None,
        )
        assert initialization.inspect_initialization(copy)["status"] == "conflict"
        pl = initialization.plan_initialization_migration(copy, bundle_root=readonly_bundle)
        assert {"path": ".ai/templates/spec.md", "status": change} in [
            {"path": r["path"], "status": r["status"]} for r in pl["files"]
        ]

    (installed_repository / ".ai/owner-note.txt").write_bytes(b"note\n")
    (installed_repository / ".ai/tasks/TASK-0001").mkdir(parents=True)
    (installed_repository / ".ai/tasks/TASK-0001/events.jsonl").write_bytes(b"ev\n")
    pl2 = initialization.plan_initialization_migration(
        installed_repository, bundle_root=readonly_bundle
    )
    assert (
        pl2["has_history"] is True
        and {"path": ".ai/owner-note.txt", "code": "unknown"} in pl2["issues"]
    )


def test_actual_windows_backend_pinning_and_handle_exclusivity(
    repository: Path,
    initialization_seed: Path,
    readonly_bundle: Path,
    native_filesystem: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _require_windows_apply()
    from aiflow.initialization_windows import WindowsFilesystem

    cand = preview(repository, readonly_bundle)
    assert apply(repository, cand, readonly_bundle)["phase"] == "installed"
    initialization.require_initialization_ready(repository)
    before = tree(repository)
    assert (
        apply(repository, cand, readonly_bundle)["phase"] == "already_complete"
        and tree(repository) == before
    )

    # Ancestor pinning under SystemRoot/Temp
    sys_temp, pin, observed = (
        Path(os.environ["SystemRoot"]) / "Temp",
        WindowsFilesystem._pin_ancestor,
        [],
    )
    script_pin = (
        "import json,os,sys\ntry:\n os.rename(sys.argv[1],sys.argv[2])\n"
        "except OSError as e:\n print(json.dumps({'renamed':False,'winerror':e.winerror}))\n"
        "else:\n print(json.dumps({'renamed':True}))\n"
    )
    with tempfile.TemporaryDirectory(prefix="aiflow-init-system-temp-", dir=sys_temp) as d:
        parent = Path(d)
        moved = parent.with_name(parent.name + "-moved")
        parent.rename(moved)
        moved.rename(parent)
        root = parent / "repo"
        shutil.copytree(initialization_seed, root)
        c2 = preview(root, readonly_bundle)

        def checked_pin(self, p):
            h = pin(self, p)
            observed.append(Path(p))
            if Path(p) == parent:
                res = subprocess.run(
                    [sys.executable, "-I", "-B", "-c", script_pin, str(parent), str(moved)],
                    cwd=sys_temp,
                    capture_output=True,
                    check=True,
                    encoding="utf-8",
                    timeout=15,
                )
                assert json.loads(res.stdout) == {"renamed": False, "winerror": 32}
            return h

        monkeypatch.setattr(WindowsFilesystem, "_pin_ancestor", checked_pin)
        assert (
            apply(root, c2, readonly_bundle)["phase"] == "installed"
            and sys_temp in observed
            and parent in observed
        )
    monkeypatch.setattr(WindowsFilesystem, "_pin_ancestor", pin)

    # Exclusivity before rename_no_replace
    r3 = repository.parent / "r3"
    shutil.copytree(initialization_seed, r3)
    c3 = preview(r3, readonly_bundle)
    pub, obs_lock = WindowsFilesystem.rename_no_replace, False
    script_lock = (
        "import os,sys\nfrom pathlib import Path\np,op=Path(sys.argv[1]),sys.argv[2]\n"
        "try:\n if op=='rename': os.rename(p,str(p)+'-m')\n"
        " elif op=='write': p.write_bytes(b'x')\n else: p.read_bytes()\n"
        "except OSError: sys.exit(0)\nsys.exit(1)\n"
    )

    def checked_pub(self, h, tgt):
        nonlocal obs_lock
        for p, op in (
            (r3, "rename"),
            (r3 / ".ai", "rename"),
            (r3 / ".ai/schemas/task.schema.json", "write"),
            (r3 / ".ai/policy-review.json", "write"),
            (r3 / ".ai/init-state.json", "write"),
            (r3 / ".ai/init-complete.json", "write"),
            (r3 / ".ai/.repository-id.pending", "read"),
        ):
            assert (
                subprocess.run(
                    [sys.executable, "-I", "-B", "-c", script_lock, str(p), op],
                    cwd=r3.parent,
                    capture_output=True,
                    timeout=15,
                ).returncode
                == 0
            )
        obs_lock = True
        return pub(self, h, tgt)

    monkeypatch.setattr(WindowsFilesystem, "rename_no_replace", checked_pub)
    assert apply(r3, c3, readonly_bundle)["phase"] == "installed" and obs_lock


def _run_cli(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    env = os.environ | {"PYTHONPATH": str(ROOT / "src"), "PYTHONDONTWRITEBYTECODE": "1"}
    return subprocess.run(
        [sys.executable, "-B", "-m", "aiflow", *args],
        cwd=cwd,
        env=env,
        capture_output=True,
        check=False,
        encoding="utf-8",
        timeout=30,
    )


def test_cli_preview_apply_inspect_and_pre_dispatch_guard(
    readonly_repository: Path,
    readonly_bundle: Path,
    readonly_preview_context: tuple[Path, Path, dict],
    repository: Path,
    tmp_path: Path,
    native_filesystem: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _require_native_apply()
    outside = tmp_path / "outside"
    outside.mkdir()
    res = _run_cli(
        outside,
        "init",
        "preview",
        "--target",
        str(readonly_repository),
        "--profile",
        "native-python-v1",
        "--bundle-root",
        str(readonly_bundle),
    )
    assert (
        res.returncode == 0
        and UUID(json.loads(res.stdout)["repository_id"]).version == 4
        and list(outside.iterdir()) == []
    )

    r_ro, b_ro, cand_ro = readonly_preview_context
    pp, rp = tmp_path / "prev.json", tmp_path / "rev.json"
    pp.write_text(json.dumps(cand_ro), encoding="utf-8")
    for bad in (b"{}", b"[]", b'{"kind":1,"kind":2}', b"x" * (64 * 1024 + 1)):
        rp.write_bytes(bad)
        r_bad = _run_cli(
            tmp_path,
            "init",
            "apply",
            "--target",
            str(r_ro),
            "--preview",
            str(pp),
            "--policy-review",
            str(rp),
            "--bundle-root",
            str(b_ro),
        )
        assert r_bad.returncode != 0 and "Traceback" not in r_bad.stderr

    cand = preview(repository, readonly_bundle)
    pp.write_text(json.dumps(cand), encoding="utf-8")
    rp.write_text(json.dumps(review(cand)), encoding="utf-8")
    r_app = _run_cli(
        tmp_path,
        "init",
        "apply",
        "--target",
        str(repository),
        "--preview",
        str(pp),
        "--policy-review",
        str(rp),
        "--bundle-root",
        str(readonly_bundle),
    )
    assert (
        r_app.returncode == 0 and json.loads(r_app.stdout)["repository_id"] == cand["repository_id"]
    )
    r_ins = _run_cli(tmp_path, "init", "inspect", "--target", str(repository))
    assert r_ins.returncode == 0 and cand["repository_id"] in r_ins.stdout

    from aiflow import cli

    r_inc = tmp_path / "inc"
    shutil.copytree(repository, r_inc)
    (r_inc / ".ai/init-state.json").write_bytes(b"{}")
    monkeypatch.chdir(r_inc)
    monkeypatch.setattr(cli, "_dispatch", lambda *_a: pytest.fail("dispatched incomplete"))
    for argv in (
        ["start", "--objective", "f", "--allow", "README.md"],
        ["begin", "TASK-0001", "--actor", "f"],
        ["verify", "TASK-0001", "--actor", "v"],
    ):
        assert cli.main(argv) == 1


@pytest.mark.parametrize(
    "field",
    [
        "policy",
        "policy.files",
        "policy.semantic_sha256",
        "policy.policy_version",
        "bundle",
        "bundle.manifest_sha256",
        "objects",
        "policy_review_sha256",
        "policy-size",
        "resource-size",
        "identity-size",
        "profile",
        "cli_version",
        "bundle_version",
    ],
)
def test_state_corruption_and_unsupported_versions(installed_repository: Path, field: str) -> None:
    sp = installed_repository / ".ai/init-state.json"
    state = json.loads(sp.read_bytes())
    if field in {"policy-size", "resource-size", "identity-size"}:
        owner, key = _numeric_member(state, field)
        owner[key] = float(owner[key])
        enc = _canonical_json(state)
        sp.write_bytes(enc)
        cp = installed_repository / ".ai/init-complete.json"
        comp = json.loads(cp.read_bytes())
        comp["state_sha256"] = hashlib.sha256(enc).hexdigest()
        cp.write_bytes(_canonical_json(comp))
    elif field in {"profile", "cli_version", "bundle_version"}:
        if field == "profile":
            state["profile"] = "unavailable-profile"
        else:
            state["bundle"][field] = "99.0.0"
        sp.write_text(json.dumps(state), encoding="utf-8")
        assert (
            initialization.inspect_initialization(installed_repository)["status"] == "unsupported"
        )
        return
    else:
        bad_vals = {
            "policy": None,
            "policy.files": "str",
            "policy.semantic_sha256": None,
            "policy.policy_version": True,
            "bundle": [],
            "bundle.manifest_sha256": ["x"],
            "objects": {},
            "policy_review_sha256": False,
        }
        owner = state
        parts = field.split(".")
        for p in parts[:-1]:
            owner = owner[p]
        owner[parts[-1]] = bad_vals[field]
        sp.write_text(json.dumps(state), encoding="utf-8")
    with pytest.raises(AiflowError):
        initialization.require_initialization_ready(installed_repository)
    assert initialization.inspect_initialization(installed_repository)["status"] == "conflict"


def test_partial_inspect_and_actionable_diagnostics(
    repository: Path,
    installed_repository: Path,
    readonly_bundle: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cand = preview(repository, readonly_bundle)
    oc = PortableFilesystem.create_file
    monkeypatch.setattr(
        PortableFilesystem,
        "create_file",
        lambda s, p, n, **k: (
            (_ for _ in ()).throw(AiflowError("stop"))
            if n == "task.schema.json"
            else oc(s, p, n, **k)
        ),
    )
    with pytest.raises(AiflowError):
        apply(repository, cand, readonly_bundle)
    monkeypatch.setattr(PortableFilesystem, "create_file", oc)
    ins = initialization.inspect_initialization(repository)
    assert (
        ins["status"] == "incomplete"
        and {"path": ".ai/schemas/task.schema.json", "code": "missing"} in ins["issues"]
        and all(i["code"] == "missing" and not Path(i["path"]).is_absolute() for i in ins["issues"])
    )

    with pytest.raises(AiflowError) as e_ex:
        initialization.preview_initialization(installed_repository, bundle_root=readonly_bundle)
    assert (
        e_ex.value.code == "INITIALIZATION_EXISTING_AI"
        and "aiflow init inspect" in e_ex.value.message
        and "aiflow init uninstall" in e_ex.value.message
    )

    r2 = repository.parent / "r2-diag"
    shutil.copytree(repository.parent / "repository", r2)
    if (r2 / ".ai").exists():
        shutil.rmtree(r2 / ".ai")
    (r2 / "package.json").write_text('{"name":"demo"}\n', encoding="utf-8")
    with pytest.raises(AiflowError) as e_pkg:
        initialization.preview_initialization(r2, bundle_root=readonly_bundle)
    assert (
        e_pkg.value.code == "INITIALIZATION_TARGET_PROFILE_UNSUPPORTED"
        and "package.json" in e_pkg.value.message
        and e_pkg.value.details["reason"] == "root_package_json_present"
    )
    (r2 / "package.json").unlink()
    with pytest.raises(AiflowError) as e_np:
        initialization.preview_initialization(
            r2, bundle_root=readonly_bundle, profile="agent-bridge-node@1"
        )
    assert (
        e_np.value.code == "INITIALIZATION_TARGET_PROFILE_UNSUPPORTED"
        and "package.json" in e_np.value.message
    )
    (r2 / "package.json").write_text(
        '{"name":"demo","scripts":{"check":"c","build":"b","test":"t"}}\n', encoding="utf-8"
    )
    with pytest.raises(AiflowError) as e_pol:
        initialization.preview_initialization(
            r2, bundle_root=readonly_bundle, profile="agent-bridge-node@1"
        )
    assert (
        e_pol.value.code == "INITIALIZATION_NODE_POLICY_REQUIRED"
        and "--policy-candidate-root" in e_pol.value.message
    )
    (r2 / "package.json").unlink()
    monkeypatch.setattr(
        initialization, "_bundle_directory", lambda _r: r2.parent / "missing_bundled"
    )
    with pytest.raises(AiflowError) as e_bd:
        initialization.preview_initialization(r2)
    assert (
        e_bd.value.code == "INITIALIZATION_PATH_UNAVAILABLE"
        and "--bundle-root" in e_bd.value.message
        and e_bd.value.details["reason"] == "bundled_resources_missing"
    )
