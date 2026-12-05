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
from tests._support import seed_tree_sha256 as _seed_sha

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
    d = _seed_sha(root)
    yield root
    assert _seed_sha(root) == d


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
    d = _seed_sha(root)
    yield root
    assert _seed_sha(root) == d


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
    d = _seed_sha(root)
    yield root
    assert _seed_sha(root) == d


@pytest.fixture(scope="module")
def readonly_preview_context(
    readonly_repository: Path, initialization_bundle: Path
) -> Iterator[tuple[Path, Path, dict]]:
    cand = preview(readonly_repository, initialization_bundle)
    d = _seed_sha(readonly_repository)
    yield readonly_repository, initialization_bundle, cand
    assert _seed_sha(readonly_repository) == d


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


def _err(fn, *a, **kw) -> AiflowError:
    with pytest.raises(AiflowError) as exc:
        fn(*a, **kw)
    return exc.value


def _cbytes(v: object) -> bytes:
    return json.dumps(
        v, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
    ).encode("utf-8")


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
    assert leaked == 0


@pytest.fixture(scope="module")
def complete_installation_seed(
    tmp_path_factory: pytest.TempPathFactory, initialization_seed: Path, initialization_bundle: Path
) -> Iterator[Path]:
    root = tmp_path_factory.mktemp("completed-initialization") / "repository"
    shutil.copytree(initialization_seed, root)
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(initialization, "WindowsFilesystem", PortableFilesystem)
        cand = preview(root, initialization_bundle)
        assert apply(root, cand, initialization_bundle)["phase"] == "installed"
    initialization.require_initialization_ready(root)
    d = _seed_sha(root)
    yield root
    assert _seed_sha(root) == d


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


def test_preview_target_profile_bundle_and_policy_guards(
    repository: Path, readonly_repository: Path, readonly_bundle: Path, bundle: Path, tmp_path: Path
) -> None:
    pv = initialization.preview_initialization
    before = tree(readonly_repository)
    for prof in ("node-v1", 1):
        _err(pv, readonly_repository, bundle_root=readonly_bundle, profile=prof)
    assert tree(readonly_repository) == before

    for kind, content in [
        ("missing", None),
        ("bad-toml", b"not valid [toml"),
        ("bad-name", b"[project]\nname=1\n"),
        ("node", b"pkg"),
    ]:
        r = repository.parent / f"r-{kind}"
        shutil.copytree(repository, r)
        if kind == "node":
            (r / "package.json").write_bytes(b'{"name":"n","scripts":{"check":"true"}}')
        elif content is None:
            (r / "pyproject.toml").unlink()
        else:
            (r / "pyproject.toml").write_bytes(content)
        _err(preview, r, readonly_bundle)

    (bundle / "manifest.json").unlink()
    _err(preview, readonly_repository, bundle)

    for chg in ("missing", "extra", "invalid", "hardlink", "directory", "weaker-schema"):
        cd = tmp_path / f"cp-{chg}"
        shutil.copytree(readonly_bundle / "policy", cd)
        p = cd / "routing.yaml"
        if chg == "missing":
            p.unlink()
        elif chg == "extra":
            (cd / "unreviewed.yaml").write_bytes(b"u\n")
        elif chg == "invalid":
            p.write_bytes(b"not: [valid\n")
        elif chg == "hardlink":
            os.link(p, tmp_path / f"hl-{chg}.yaml")
        elif chg == "directory":
            p.unlink()
            p.mkdir()
        else:
            (cd / "policy.schema.json").write_bytes(b"{}")
            p.write_bytes(b"arbitrary: true\n")
        _err(pv, readonly_repository, bundle_root=readonly_bundle, policy_directory=cd)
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

    pv, ap = initialization.preview_initialization, initialization.apply_initialization
    cd = tmp_path / "cand"
    shutil.copytree(readonly_bundle / "policy", cd)
    init = pv(readonly_repository, bundle_root=readonly_bundle, policy_directory=cd)
    dec = review(init)
    with (cd / "routing.yaml").open("ab") as s:
        s.write(b"\n# byte change\n")
    _err(ap, readonly_repository, init, dec, bundle_root=readonly_bundle, policy_directory=cd)

    pdir2 = tmp_path / "cand2"
    shutil.copytree(readonly_bundle / "policy", pdir2)
    routing = pdir2 / "routing.yaml"
    cand2 = pv(repository, bundle_root=readonly_bundle, policy_directory=pdir2)
    flush, changed = PortableFilesystem.flush, False

    def edit_during_apply(self, handle):
        nonlocal changed
        flush(self, handle)
        if not changed:
            with routing.open("ab") as s:
                s.write(b"\n# concurrent\n")
            changed = True

    monkeypatch.setattr(PortableFilesystem, "flush", edit_during_apply)
    _err(ap, repository, cand2, review(cand2), bundle_root=readonly_bundle, policy_directory=pdir2)
    assert changed and not (repository / ".ai/repository-id").exists()

    large_dir = tmp_path / "large"
    shutil.copytree(readonly_bundle / "policy", large_dir)
    for n in POLICY_FILES:
        p = large_dir / n
        ob = p.read_bytes()
        p.write_bytes(ob + b"\n#" + b"x" * (MAX_RESOURCE_BYTES - len(ob) - 3) + b"\n")
    with schema_directory_context(readonly_bundle / "schemas"):
        assert load_policy_bundle(readonly_repository, policy_directory=large_dir).sha256
    assert sum(p.stat().st_size for p in large_dir.iterdir()) == MAX_BUNDLE_BYTES
    _err(pv, readonly_repository, bundle_root=readonly_bundle, policy_directory=large_dir)


def test_apply_rejects_tampered_preview_review_drift_and_ai_conflicts(
    repository: Path,
    readonly_preview_context: tuple[Path, Path, dict],
    tmp_path: Path,
    native_filesystem: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, bnd, base = readonly_preview_context
    for field in ("repository_id", "objects"):
        c = deepcopy(base)
        dec = review(c)
        c[field] = "tampered"
        _err(apply, repo, c, bnd, dec)

    c_num = deepcopy(base)
    c_num["target"]["python_source_count"] = True
    c_num["preview_sha256"] = hashlib.sha256(
        _cbytes({k: v for k, v in c_num.items() if k != "preview_sha256"})
    ).hexdigest()
    _err(apply, repo, c_num, bnd, review(c_num))

    for kind in (
        "schema_version",
        "preview_sha256",
        "outcome",
        "reviewer",
        "policies",
        "unknown-preview",
        "pol-digest",
        "pol-missing",
    ):
        c, d = deepcopy(base), review(base)
        if kind == "unknown-preview":
            c["unknown"] = True
        elif kind == "pol-digest":
            d["policies"][0]["sha256"] = "0" * 64
        elif kind == "pol-missing":
            d["policies"].pop()
        else:
            d[kind] = {
                "schema_version": "2.0",
                "preview_sha256": "0" * 64,
                "outcome": "REQUEST_CHANGES",
                "reviewer": " ",
                "policies": [],
            }[kind]
        _err(apply, repo, c, bnd, d)

    for sub in ("file", "case-alias", "branch", "untracked"):
        r = repository.parent / f"drift-{sub}"
        shutil.copytree(repository, r)
        cand = preview(r, bnd)
        if sub == "file":
            (r / ".ai").write_bytes(b"unknown\n")
        elif sub == "case-alias":
            (r / ".AI").mkdir()
        elif sub == "branch":
            git(r, "switch", "-c", "other-branch")
        else:
            (r / "later.txt").write_bytes(b"new\n")
        before = tree(r)
        _err(apply, r, cand, bnd)
        assert tree(r) == before

    monkeypatch.setattr(initialization, "_platform_name", lambda: "unsupported")
    assert _err(apply, repo, deepcopy(base), bnd).code == "INITIALIZATION_UNSUPPORTED"


def test_install_replay_resume_and_concurrency_guards(
    repository: Path,
    initialization_seed: Path,
    readonly_bundle: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cand = preview(repository, readonly_bundle)
    orig = tree(repository)
    assert apply(repository, cand, readonly_bundle)["phase"] == "installed"
    assert (repository / ".ai/repository-id").read_text("utf-8").strip() == cand["repository_id"]
    for rel in RESOURCE_KINDS:
        assert (repository / ".ai" / rel).read_bytes() == (readonly_bundle / rel).read_bytes()
    assert {k: v for k, v in tree(repository).items() if k.split("/")[0] != ".ai"} == orig
    initialization.require_initialization_ready(repository)
    snap = tree(repository)
    assert (
        apply(repository, cand, readonly_bundle)["phase"] == "already_complete"
        and tree(repository) == snap
    )

    r_int = repository.parent / "r-int"
    shutil.copytree(initialization_seed, r_int)
    c_int = preview(r_int, readonly_bundle)
    oc = PortableFilesystem.create_file
    monkeypatch.setattr(
        PortableFilesystem,
        "create_file",
        lambda s, p, n, **kw: (
            (_ for _ in ()).throw(AiflowError("int"))
            if n == "task.schema.json"
            else oc(s, p, n, **kw)
        ),
    )
    _err(apply, r_int, c_int, readonly_bundle)
    monkeypatch.setattr(PortableFilesystem, "create_file", oc)
    assert apply(r_int, c_int, readonly_bundle)["phase"] == "resumed"

    r_pw = repository.parent / "r-pw"
    shutil.copytree(initialization_seed, r_pw)
    c_pw = preview(r_pw, readonly_bundle)
    rb = (readonly_bundle / "schemas/task.schema.json").read_bytes()
    ow = PortableFilesystem.write
    monkeypatch.setattr(
        PortableFilesystem,
        "write",
        lambda s, h, d: (
            (ow(s, h, d[:11]), (_ for _ in ()).throw(AiflowError("pw"))) if d == rb else ow(s, h, d)
        ),
    )
    _err(apply, r_pw, c_pw, readonly_bundle)
    monkeypatch.setattr(PortableFilesystem, "write", ow)
    _err(apply, r_pw, c_pw, readonly_bundle)

    r_race = repository.parent / "r-race"
    shutil.copytree(initialization_seed, r_race)
    c_race = preview(r_race, readonly_bundle)
    op = PortableFilesystem.rename_no_replace
    tp = r_race / ".ai/repository-id"
    monkeypatch.setattr(
        PortableFilesystem,
        "rename_no_replace",
        lambda s, h, t: (tp.write_bytes(b"comp\n"), op(s, h, t))[1],
    )
    _err(apply, r_race, c_race, readonly_bundle)
    monkeypatch.setattr(PortableFilesystem, "rename_no_replace", op)
    assert tp.exists()


@pytest.mark.parametrize("change", ["extra", "resource", "state", "hardlink"])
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
            "state": "init-state.json",
            "extra": "unknown.txt",
        }
        (repository / ".ai" / paths[change]).write_bytes(b"edited\n")
    before = tree(repository)
    _err(initialization.require_initialization_ready, repository)
    _err(apply, repository, cand, readonly_bundle)
    assert tree(repository) == before


def test_ready_history_legacy_inspect_migration_and_corrupt_state(
    repository: Path, installed_repository: Path, readonly_bundle: Path, readonly_repository: Path
) -> None:
    cand = preview(repository, readonly_bundle)
    apply(repository, cand, readonly_bundle)
    (repository / ".ai/tasks/TASK-0001").mkdir(parents=True)
    (repository / ".ai/tasks/TASK-0001/history.txt").write_bytes(b"hist\n")
    initialization.require_initialization_ready(repository)
    _err(apply, repository, cand, readonly_bundle)

    leg = repository.parent / "legacy"
    (leg / ".ai").mkdir(parents=True)
    (leg / ".ai/repository-id").write_bytes(b"legacy\n")
    initialization.require_initialization_ready(leg)
    (leg / ".ai/init-state.json").write_bytes(b"{}")
    _err(initialization.require_initialization_ready, leg)

    assert initialization.inspect_initialization(readonly_repository)["status"] == "absent"
    mig = initialization.plan_initialization_migration(
        installed_repository, bundle_root=readonly_bundle
    )
    assert (
        initialization.inspect_initialization(installed_repository)["status"] == "complete" and mig
    )

    (installed_repository / ".ai/templates/spec.md").write_bytes(b"edited\n")
    (installed_repository / ".ai/tasks/TASK-0001").mkdir(parents=True)
    (installed_repository / ".ai/tasks/TASK-0001/events.jsonl").write_bytes(b"ev\n")
    pl = initialization.plan_initialization_migration(
        installed_repository, bundle_root=readonly_bundle
    )
    assert (
        pl["has_history"] is True
        and initialization.inspect_initialization(installed_repository)["status"] == "conflict"
    )

    for field in (
        "policy",
        "policy.semantic_sha256",
        "objects",
        "policy-size",
        "profile",
        "cli_version",
    ):
        copy = installed_repository.parent / f"st-{field}"
        shutil.copytree(installed_repository, copy)
        sp = copy / ".ai/init-state.json"
        st = json.loads(sp.read_bytes())
        if field == "policy-size":
            st["policy"]["files"][0]["size"] = float(st["policy"]["files"][0]["size"])
            enc = _cbytes(st)
            sp.write_bytes(enc)
            cp = copy / ".ai/init-complete.json"
            comp = json.loads(cp.read_bytes())
            comp["state_sha256"] = hashlib.sha256(enc).hexdigest()
            cp.write_bytes(_cbytes(comp))
        elif field in {"profile", "cli_version"}:
            if field == "profile":
                st["profile"] = "unavailable-profile"
            else:
                st["bundle"][field] = "99.0.0"
            sp.write_text(json.dumps(st), encoding="utf-8")
            assert initialization.inspect_initialization(copy)["status"] == "unsupported"
            continue
        else:
            st["objects" if field == "objects" else "policy"] = None
            sp.write_text(json.dumps(st), encoding="utf-8")
        _err(initialization.require_initialization_ready, copy)


def test_actual_windows_backend_pinning_and_handle_exclusivity(
    repository: Path,
    initialization_seed: Path,
    readonly_bundle: Path,
    native_filesystem: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    if sys.platform != "win32":
        pytest.skip("actual installation is supported only on Windows NTFS")
    from aiflow.initialization_windows import WindowsFilesystem

    cand = preview(repository, readonly_bundle)
    assert apply(repository, cand, readonly_bundle)["phase"] == "installed"
    initialization.require_initialization_ready(repository)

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


def test_cli_preview_apply_inspect_and_diagnostics(
    readonly_repository: Path,
    readonly_bundle: Path,
    readonly_preview_context: tuple[Path, Path, dict],
    repository: Path,
    installed_repository: Path,
    tmp_path: Path,
    native_filesystem: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    if sys.platform != "win32" and os.name != "posix":
        pytest.skip("native apply requires Windows NTFS or POSIX")
    env = os.environ | {"PYTHONPATH": str(ROOT / "src"), "PYTHONDONTWRITEBYTECODE": "1"}

    def run_cli(*args: str):
        return subprocess.run(
            [sys.executable, "-B", "-m", "aiflow", *args],
            cwd=tmp_path,
            env=env,
            capture_output=True,
            check=False,
            encoding="utf-8",
            timeout=30,
        )

    res = run_cli(
        "init",
        "preview",
        "--target",
        str(readonly_repository),
        "--profile",
        "native-python-v1",
        "--bundle-root",
        str(readonly_bundle),
    )
    assert res.returncode == 0 and UUID(json.loads(res.stdout)["repository_id"]).version == 4

    r_ro, b_ro, cand_ro = readonly_preview_context
    pp, rp = tmp_path / "prev.json", tmp_path / "rev.json"
    pp.write_text(json.dumps(cand_ro), encoding="utf-8")
    rp.write_bytes(b"{}")
    assert (
        run_cli(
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
        ).returncode
        != 0
    )

    cand = preview(repository, readonly_bundle)
    pp.write_text(json.dumps(cand), encoding="utf-8")
    rp.write_text(json.dumps(review(cand)), encoding="utf-8")
    r_app = run_cli(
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
    assert cand["repository_id"] in run_cli("init", "inspect", "--target", str(repository)).stdout

    from aiflow import cli

    r_inc = tmp_path / "inc"
    shutil.copytree(repository, r_inc)
    (r_inc / ".ai/init-state.json").write_bytes(b"{}")
    monkeypatch.chdir(r_inc)
    monkeypatch.setattr(cli, "_dispatch", lambda *_a: pytest.fail("dispatched incomplete"))
    assert cli.main(["start", "--objective", "f", "--allow", "README.md"]) == 1

    e_ex = _err(
        initialization.preview_initialization, installed_repository, bundle_root=readonly_bundle
    )
    assert e_ex.code == "INITIALIZATION_EXISTING_AI" and "aiflow init inspect" in e_ex.message

    r2 = repository.parent / "r2-diag"
    shutil.copytree(repository.parent / "repository", r2)
    shutil.rmtree(r2 / ".ai")
    (r2 / "package.json").write_text(
        '{"name":"demo","scripts":{"check":"c","build":"b","test":"t"}}\n', encoding="utf-8"
    )
    assert (
        _err(initialization.preview_initialization, r2, bundle_root=readonly_bundle).code
        == "INITIALIZATION_TARGET_PROFILE_UNSUPPORTED"
    )
    assert (
        _err(
            initialization.preview_initialization,
            r2,
            bundle_root=readonly_bundle,
            profile="agent-bridge-node@1",
        ).code
        == "INITIALIZATION_NODE_POLICY_REQUIRED"
    )
    (r2 / "package.json").unlink()
    assert (
        _err(
            initialization.preview_initialization,
            r2,
            bundle_root=readonly_bundle,
            profile="agent-bridge-node@1",
        ).code
        == "INITIALIZATION_TARGET_PROFILE_UNSUPPORTED"
    )
    monkeypatch.setattr(
        initialization, "_bundle_directory", lambda _r: r2.parent / "missing_bundled"
    )
    assert _err(initialization.preview_initialization, r2).code == "INITIALIZATION_PATH_UNAVAILABLE"
