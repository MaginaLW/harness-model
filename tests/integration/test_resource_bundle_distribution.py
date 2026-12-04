"""Build and inspect distributions without borrowing the source checkout at runtime."""

from __future__ import annotations

import base64
import concurrent.futures
import configparser
import csv
import hashlib
import importlib
import importlib.metadata
import io
import json
import os
import re
import runpy
import shutil
import stat
import subprocess
import sys
import sysconfig
import tarfile
import tomllib
import zipfile
from collections.abc import Iterator
from contextlib import contextmanager
from email.parser import BytesParser
from pathlib import Path, PurePosixPath
from types import SimpleNamespace

import pytest
from packaging.requirements import Requirement
from packaging.tags import parse_tag, sys_tags
from packaging.utils import canonicalize_name

from tests._support import seed_tree_sha256 as _tree_sha256

ROOT = Path(__file__).resolve().parents[2]
_resource_source = ROOT / "src/aiflow/resource_bundle.py"
try:
    _resource_source.lstat()
except FileNotFoundError:
    pytestmark = pytest.mark.skip(reason="resource bundle is not implemented on this baseline")
else:
    _resource_module = importlib.import_module("aiflow.resource_bundle")
    if (
        getattr(_resource_module, "__file__", None) is None
        or Path(_resource_module.__file__).resolve() != _resource_source.resolve()
    ):
        raise ImportError("resource bundle imported outside this checkout")

BUNDLE = "aiflow/_bundled_resources/"
RUNTIME_TOPS = {
    "pyyaml": {"yaml", "_yaml"},
    "jsonschema": {"jsonschema"},
    "jsonschema-specifications": {"jsonschema_specifications"},
    "attrs": {"attr", "attrs"},
    "referencing": {"referencing"},
    "rpds-py": {"rpds"},
    "typing-extensions": {"typing_extensions.py"},
}


def _is_link_or_invalid(info: os.stat_result) -> bool:
    return stat.S_ISLNK(info.st_mode) or bool(getattr(info, "st_file_attributes", 0) & 0x400)


def _regular_bytes(root: Path, relative: str) -> bytes:
    path, root_info = root, root.lstat()
    if not stat.S_ISDIR(root_info.st_mode) or _is_link_or_invalid(root_info):
        raise ValueError("invalid distribution root")
    parts = PurePosixPath(relative).parts
    for index, part in enumerate(parts):
        path /= part
        info = path.lstat()
        if _is_link_or_invalid(info):
            raise ValueError("linked distribution path")
        if index < len(parts) - 1:
            if not stat.S_ISDIR(info.st_mode):
                raise ValueError("distribution ancestor is not a directory")
        elif not stat.S_ISREG(info.st_mode):
            raise ValueError("distribution file is not regular")
        elif info.st_nlink != 1:
            raise ValueError("distribution file has non-unique links")
    return path.read_bytes()


def _scripts_directory(prefix: Path, scripts: Path) -> Path:
    if not prefix.is_absolute() or not scripts.is_absolute() or ".." in scripts.parts:
        raise ValueError("scripts directory is not an absolute venv path")
    try:
        relative = scripts.relative_to(prefix)
    except ValueError as error:
        raise ValueError("scripts directory escapes venv") from error
    if not relative.parts:
        raise ValueError("scripts directory is not inside venv")
    cur = prefix
    for part in (None, *relative.parts):
        if part is not None:
            cur /= part
        info = cur.lstat()
        if not stat.S_ISDIR(info.st_mode) or _is_link_or_invalid(info):
            raise ValueError("scripts directory contains a link or invalid directory")
    return scripts


def _record_files(
    site: Path, dist_info: str, raw_record: str, allowed: set[str], scripts: set[str]
) -> dict[str, bytes]:
    """Validate RECORD before reading approved venv files; never read generated scripts."""
    result: dict[str, bytes] = {}
    seen: set[str] = set()
    script_dir = (
        _scripts_directory(Path(sys.prefix), Path(sysconfig.get_path("scripts")))
        if scripts
        else None
    )
    script_paths = {
        os.path.relpath(script_dir / (n + (".exe" if os.name == "nt" else "")), site).replace(
            "\\", "/"
        )
        for n in scripts
    }
    for row in csv.reader(io.StringIO(raw_record, newline="")):
        if len(row) != 3:
            raise ValueError("invalid RECORD row")
        name, digest, size = row
        if name in seen:
            raise ValueError("duplicate RECORD path")
        seen.add(name)
        if name in script_paths:
            continue
        path = PurePosixPath(name)
        if (
            not name
            or "\\" in name
            or path.is_absolute()
            or str(path) != name
            or any(p in {"..", "."} for p in path.parts)
            or ":" in name
            or "\x00" in name
        ):
            raise ValueError("invalid RECORD path")
        if path.parts[0] not in allowed | {dist_info} or ".data" in name.split("/")[0]:
            raise ValueError("unknown RECORD path")
        if path.parts[0] == dist_info:
            meta = path.parts[1:]
            if not meta or (
                meta[0] not in {"licenses", "sboms"}
                and (
                    len(meta) != 1
                    or meta[0]
                    not in {
                        "METADATA",
                        "WHEEL",
                        "RECORD",
                        "INSTALLER",
                        "REQUESTED",
                        "entry_points.txt",
                        "top_level.txt",
                    }
                )
            ):
                raise ValueError("unknown distribution metadata")
        if name == f"{dist_info}/RECORD":
            if digest or size:
                raise ValueError("invalid RECORD self entry")
            continue
        if path.suffix == ".pyc" and "__pycache__" in path.parts:
            continue
        if not digest.startswith("sha256=") or not size.isascii() or not size.isdigit():
            raise ValueError("missing RECORD hash or size")
        data = _regular_bytes(site, name)
        actual = base64.urlsafe_b64encode(hashlib.sha256(data).digest()).decode().rstrip("=")
        if digest != f"sha256={actual}" or int(size) != len(data):
            raise ValueError("distribution file digest mismatch")
        result[name] = data
    if f"{dist_info}/RECORD" not in seen:
        raise ValueError("missing RECORD self entry")
    return result


def _locked_versions() -> dict[str, str]:
    lock = tomllib.loads((ROOT / "uv.lock").read_text(encoding="utf-8"))
    result: dict[str, str] = {}
    for pkg in lock["package"]:
        name = canonicalize_name(pkg["name"])
        if name in RUNTIME_TOPS:
            if name in result:
                raise ValueError("ambiguous lock version")
            result[name] = pkg["version"]
    if set(result) != set(RUNTIME_TOPS):
        raise ValueError("missing locked runtime dependency")
    return result


def _console_scripts(site: Path, dist_info: str, rows: list[list[str]]) -> set[str]:
    entry_path = f"{dist_info}/entry_points.txt"
    matches = [row for row in rows if row and row[0] == entry_path]
    if not matches:
        return set()
    if len(matches) != 1 or len(matches[0]) != 3:
        raise ValueError("invalid entry points RECORD")
    _, digest, size = matches[0]
    if not digest.startswith("sha256=") or not size.isascii() or not size.isdigit():
        raise ValueError("invalid entry points RECORD hash")
    data = _regular_bytes(site, entry_path)
    actual = base64.urlsafe_b64encode(hashlib.sha256(data).digest()).decode().rstrip("=")
    if digest != f"sha256={actual}" or int(size) != len(data):
        raise ValueError("entry points integrity mismatch")
    ep = configparser.ConfigParser(interpolation=None)
    ep.optionxform = str
    ep.read_string(data.decode("utf-8"))
    scripts = set(ep["console_scripts"]) if ep.has_section("console_scripts") else set()
    if any(not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", s) for s in scripts):
        raise ValueError("invalid console script name")
    return scripts


def _verify_closure(
    locked: dict[str, str],
    dependencies: dict[str, list[Requirement]],
    *,
    python_version: str | None = None,
) -> set[str]:
    version = python_version or f"{sys.version_info.major}.{sys.version_info.minor}"
    discovered = {"pyyaml", "jsonschema"}
    pending = list(discovered)
    while pending:
        name = pending.pop()
        if name not in dependencies:
            raise ValueError("missing active runtime dependency")
        for req in dependencies[name]:
            if req.marker is not None and not req.marker.evaluate(
                {"extra": "", "python_version": version}
            ):
                continue
            dep = canonicalize_name(req.name)
            if (
                dep not in locked
                or req.url
                or req.extras
                or not req.specifier.contains(locked[dep])
            ):
                raise ValueError("unrecognized or incompatible runtime dependency")
            if dep not in discovered:
                discovered.add(dep)
                pending.append(dep)
    if version == "3.11" and discovered != set(locked):
        raise ValueError("runtime dependency closure does not match allowlist")
    return discovered


def _verify_project_requirements(project: dict, locked: dict[str, str]) -> None:
    roots: set[str] = set()
    for val in project["project"]["dependencies"]:
        req = Requirement(val)
        if req.marker is not None and not req.marker.evaluate({"extra": ""}):
            continue
        name = canonicalize_name(req.name)
        if (
            name not in {"pyyaml", "jsonschema"}
            or name in roots
            or req.url
            or req.extras
            or not req.specifier.contains(locked[name])
        ):
            raise ValueError("unrecognized project runtime requirement")
        roots.add(name)
    if roots != {"pyyaml", "jsonschema"}:
        raise ValueError("missing project runtime requirement")


def _wheelhouse(root: Path) -> dict[str, str]:
    """Reconstruct local wheels from checked installed distribution bytes, not cached wheels."""
    locked = _locked_versions()
    if set(locked) != set(RUNTIME_TOPS):
        raise ValueError("missing locked runtime dependency")
    _verify_project_requirements(
        tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8")), locked
    )
    site = Path(sysconfig.get_path("purelib"))
    if not site.resolve().is_relative_to(Path(sys.prefix).resolve()):
        raise ValueError("site-packages outside selected venv")
    cur = Path(sys.prefix)
    for part in site.relative_to(cur).parts:
        info = cur.lstat()
        if not stat.S_ISDIR(info.st_mode) or _is_link_or_invalid(info):
            raise ValueError("linked site-packages ancestor")
        cur /= part
    root.mkdir()
    dependencies: dict[str, list[Requirement]] = {}
    pending = ["pyyaml", "jsonschema"]
    while pending:
        name = pending.pop()
        if name in dependencies:
            continue
        version = locked[name]
        try:
            dist = importlib.metadata.distribution(name)
        except importlib.metadata.PackageNotFoundError as error:
            raise ValueError("missing active runtime dependency") from error
        dist_info = Path(str(dist._path)).name
        if not dist_info.endswith(".dist-info") or Path(str(dist._path)).parent != site:
            raise ValueError("distribution metadata outside selected site-packages")
        raw = _regular_bytes(site, f"{dist_info}/RECORD").decode("utf-8")
        rows = list(csv.reader(io.StringIO(raw, newline="")))
        scripts = _console_scripts(site, dist_info, rows)
        files = _record_files(site, dist_info, raw, RUNTIME_TOPS[name], scripts)
        meta = BytesParser().parsebytes(files[f"{dist_info}/METADATA"])
        if canonicalize_name(meta["Name"]) != name or meta["Version"] != version:
            raise ValueError("installed distribution does not match lock")
        tags = BytesParser().parsebytes(files[f"{dist_info}/WHEEL"]).get_all("Tag", [])
        compatible = [tag for tag in tags if parse_tag(tag).intersection(sys_tags())]
        if not compatible:
            raise ValueError("incompatible installed wheel tag")
        dependencies[name] = [Requirement(v) for v in meta.get_all("Requires-Dist", [])]
        for req in dependencies[name]:
            if req.marker is not None and not req.marker.evaluate({"extra": ""}):
                continue
            dep = canonicalize_name(req.name)
            if (
                dep not in locked
                or req.url
                or req.extras
                or not req.specifier.contains(locked[dep])
            ):
                raise ValueError("unrecognized or incompatible runtime dependency")
            pending.append(dep)
        filename, record_name, w_rows = (
            f"{name.replace('-', '_')}-{version}-{compatible[0]}.whl",
            f"{dist_info}/RECORD",
            [],
        )
        with zipfile.ZipFile(root / filename, "w", zipfile.ZIP_DEFLATED) as arc:
            for path, data in sorted(files.items()):
                arc.writestr(path, data)
                digest = (
                    base64.urlsafe_b64encode(hashlib.sha256(data).digest()).decode().rstrip("=")
                )
                w_rows.append((path, f"sha256={digest}", str(len(data))))
            out = io.StringIO(newline="")
            csv.writer(out, lineterminator="\n").writerows([*w_rows, (record_name, "", "")])
            arc.writestr(record_name, out.getvalue())
    return {name: locked[name] for name in _verify_closure(locked, dependencies)}


def _environment(cwd: Path) -> dict[str, str]:
    home, temporary = cwd / "empty-home", cwd / "temp"
    home.mkdir(exist_ok=True)
    temporary.mkdir(exist_ok=True)
    env = {
        "PATH": os.defpath,
        "HOME": str(home),
        "USERPROFILE": str(home),
        "XDG_CACHE_HOME": str(home / "cache"),
        "PIP_CACHE_DIR": str(home / "pip-cache"),
        "PIP_CONFIG_FILE": os.devnull,
        "PIP_NO_INDEX": "1",
        "PIP_DISABLE_PIP_VERSION_CHECK": "1",
        "PYTHONNOUSERSITE": "1",
        "TMPDIR": str(temporary),
        "TMP": str(temporary),
        "TEMP": str(temporary),
    }
    if os.name == "nt" and "SystemRoot" in os.environ:
        env["SystemRoot"] = os.environ["SystemRoot"]
    return env


def _run_raw(
    *arguments: str, cwd: Path, env_cwd: Path | None = None
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        arguments,
        cwd=cwd,
        env=_environment(env_cwd or cwd),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=180,
    )


def _run(*arguments: str, cwd: Path) -> None:
    res = _run_raw(*arguments, cwd=cwd)
    assert res.returncode == 0, f"command failed: {arguments!r}\n{res.stdout}\n{res.stderr}"


def _source(root: Path, *, crlf: bool, identity: bytes) -> None:
    root.mkdir()
    for name in ("pyproject.toml", "README.md", "LICENSE", "setup.py", "MANIFEST.in"):
        if (ROOT / name).is_file():
            shutil.copyfile(ROOT / name, root / name)
    shutil.copytree(
        ROOT / "src/aiflow",
        root / "src/aiflow",
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "_bundled_resources"),
    )
    for d in ("schemas", "policy"):
        shutil.copytree(ROOT / ".ai" / d, root / ".ai" / d)
    (root / ".ai/templates").mkdir(parents=True)
    shutil.copyfile(ROOT / ".ai/templates/spec.md", root / ".ai/templates/spec.md")
    for d in (root / ".ai/schemas", root / ".ai/policy", root / ".ai/templates"):
        for p in d.iterdir():
            data = p.read_bytes().replace(b"\r\n", b"\n")
            p.write_bytes(data.replace(b"\n", b"\r\n") if crlf else data)
    for name in (
        ".ai/repository-id",
        ".ai/tasks/TASK-9999/task.yaml",
        ".ai/templates/task.yaml",
        "tests/test_private.py",
        "tests/unit/test_review_records.py",
        "docs/history.md",
    ):
        p = root / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(identity + b"\n")


def _unpack_sdist(sdist: Path, destination: Path) -> Path:
    destination.mkdir()
    prefix: str | None = None
    with tarfile.open(sdist, "r:gz") as arc:
        for item in arc.getmembers():
            parts = PurePosixPath(item.name).parts
            if (
                not parts
                or PurePosixPath(item.name).is_absolute()
                or ".." in parts
                or "\\" in item.name
                or ":" in item.name
            ):
                raise ValueError("unsafe sdist path")
            prefix = parts[0] if prefix is None else prefix
            if parts[0] != prefix:
                raise ValueError("multiple sdist roots")
            tgt = destination.joinpath(*parts)
            if item.isdir():
                tgt.mkdir(parents=True, exist_ok=True)
            elif item.isfile():
                tgt.parent.mkdir(parents=True, exist_ok=True)
                stream = arc.extractfile(item)
                if stream is None:
                    raise ValueError("missing sdist file")
                with tgt.open("xb") as out:
                    shutil.copyfileobj(stream, out)
            else:
                raise ValueError("unsupported sdist entry")
    if prefix is None:
        raise ValueError("empty sdist")
    return destination / prefix


def _build(source: Path, output: Path, kind: str, cwd: Path) -> Path:
    output.mkdir()
    if source.is_file():
        source = _unpack_sdist(source, output.parent / f"{output.name}-source")
    _run(
        sys.executable,
        "-I",
        "-m",
        "build",
        "--no-isolation",
        f"--{kind}",
        "--outdir",
        str(output),
        str(source),
        cwd=cwd,
    )
    files = list(output.glob("*.whl" if kind == "wheel" else "*.tar.gz"))
    assert len(files) == 1
    return files[0]


def _wheel_resources(wheel: Path, identity: bytes) -> dict[str, bytes]:
    with zipfile.ZipFile(wheel) as arc:
        names = arc.namelist()
        assert len(names) == len(set(names)) and all(
            identity not in arc.read(n) for n in names if not n.endswith("/")
        )
        return {
            n.removeprefix(BUNDLE): arc.read(n)
            for n in names
            if n.startswith(BUNDLE) and not n.endswith("/")
        }


def _inspect_sdist(sdist: Path, identity: bytes, expected: set[str]) -> None:
    with tarfile.open(sdist, "r:gz") as arc:
        members = arc.getmembers()
        assert all(m.isfile() or m.isdir() for m in members)
        assert all(
            not m.name.startswith("/")
            and ".." not in PurePosixPath(m.name).parts
            and "\\" not in m.name
            for m in members
        )
        files = [m for m in members if m.isfile()]
        names = [m.name.split("/", 1)[1] for m in files]
        assert len(names) == len(set(names))
        assert not any(n.startswith((".ai/tasks/", "tests/", "docs/")) for n in names)
        assert ".ai/repository-id" not in names and ".ai/templates/task.yaml" not in names
        assert {n for n in names if n.startswith(".ai/")} == {f".ai/{n}" for n in expected}
        for item in files:
            stream = arc.extractfile(item)
            assert stream is not None and identity not in stream.read(), item.name


@contextmanager
def _link_guard(link: Path, target: Path, kind: str) -> Iterator[None]:
    """Create a symlink or Windows junction and always remove only the link on exit."""
    is_dir = "dir" in kind or kind in {"symlink", "junction"}
    if "junction" in kind:
        if sys.platform != "win32":
            pytest.skip("junctions are Windows-specific")
        res = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(link), str(target)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
        )
        if res.returncode:
            pytest.skip("directory junctions unavailable")
    else:
        try:
            link.symlink_to(target, target_is_directory=is_dir)
        except OSError as error:
            pytest.skip(f"symlinks unavailable: {error}")
    try:
        yield
    finally:
        os.rmdir(link) if "junction" in kind else link.unlink()


@pytest.fixture(scope="module")
def module_wheelhouse(
    tmp_path_factory: pytest.TempPathFactory,
) -> Iterator[tuple[Path, dict[str, str]]]:
    wh = tmp_path_factory.mktemp("wheelhouse-seed") / "wheelhouse"
    locked = _wheelhouse(wh)
    digest = _tree_sha256(wh)
    yield wh, locked
    assert _tree_sha256(wh) == digest


@pytest.fixture(scope="module")
def module_seed_venv(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Path]:
    work = tmp_path_factory.mktemp("seed-venv")
    seed = work / "venv"
    _run(sys.executable, "-I", "-m", "venv", str(seed), cwd=work)
    digest = _tree_sha256(seed)
    yield seed
    assert _tree_sha256(seed) == digest


@pytest.fixture(scope="module")
def module_synthetic_lf_source(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Path]:
    seed = tmp_path_factory.mktemp("synthetic-lf-seed") / "source"
    _source(seed, crlf=False, identity=b"synthetic-only-identity")
    digest = _tree_sha256(seed)
    yield seed
    assert _tree_sha256(seed) == digest


@pytest.fixture(scope="module")
def module_synthetic_sdist(
    tmp_path_factory: pytest.TempPathFactory, module_synthetic_lf_source: Path
) -> Iterator[Path]:
    work = tmp_path_factory.mktemp("synthetic-sdist-seed")
    src = work / "source"
    shutil.copytree(module_synthetic_lf_source, src, symlinks=True)
    sdist = _build(src, work / "dist", "sdist", work)
    digest = hashlib.sha256(sdist.read_bytes()).hexdigest()
    yield sdist
    assert hashlib.sha256(sdist.read_bytes()).hexdigest() == digest


@pytest.fixture(scope="module")
def module_repo_sources(
    tmp_path_factory: pytest.TempPathFactory,
) -> Iterator[tuple[bytes, dict[str, Path]]]:
    identity = (ROOT / ".ai/repository-id").read_bytes().strip()
    assert identity
    root = tmp_path_factory.mktemp("repo-sources-seed")
    seeds, digests = {}, {}
    for mode in ("lf", "crlf"):
        seed = root / mode
        _source(seed, crlf=mode == "crlf", identity=identity)
        seeds[mode], digests[mode] = seed, _tree_sha256(seed)
    yield identity, seeds
    for mode, seed in seeds.items():
        assert _tree_sha256(seed) == digests[mode]


@pytest.fixture
def synthetic_source(tmp_path: Path, module_synthetic_lf_source: Path) -> Path:
    src = tmp_path / "source"
    shutil.copytree(module_synthetic_lf_source, src, symlinks=True)
    return src


def _installed_bundle(
    wheel: Path,
    wheelhouse: Path,
    locked: dict[str, str],
    target: Path,
    cwd: Path,
    *,
    seed_venv: Path | None = None,
) -> dict:
    assert not cwd.resolve().is_relative_to(ROOT.resolve()), "cwd inside source"
    if seed_venv is None:
        _run(sys.executable, "-I", "-m", "venv", str(target), cwd=cwd)
    else:
        shutil.copytree(seed_venv, target, symlinks=True)
    python = target / ("Scripts/python.exe" if sys.platform == "win32" else "bin/python")
    _run(
        str(python),
        "-I",
        "-m",
        "pip",
        "install",
        "--no-index",
        "--find-links",
        str(wheelhouse),
        str(wheel),
        cwd=cwd,
    )
    _run(str(python), "-I", "-m", "pip", "check", cwd=cwd)
    res = _run_raw(str(python), "-I", "-B", "-m", "aiflow", "--help", cwd=cwd)
    assert res.returncode == 0 and "usage: aiflow" in res.stdout
    code = (
        "import json, sys, aiflow, importlib; from importlib.resources import files; "
        "from pathlib import Path; from importlib.metadata import version; "
        "names={'pyyaml':['yaml'],'jsonschema':['jsonschema'],"
        "'jsonschema-specifications':['jsonschema_specifications'],'attrs':['attr','attrs'],"
        "'referencing':['referencing'],'rpds-py':['rpds'],"
        "'typing-extensions':['typing_extensions']}; "
        "locked=json.loads(sys.argv[2]); "
        "mods=[importlib.import_module(m) for n in locked for m in names[n]]; "
        "root=Path(sys.argv[1]).resolve(); "
        "assert Path(aiflow.__file__).resolve().is_relative_to(root); "
        "assert all(Path(m.__file__).resolve().is_relative_to(root) for m in mods); "
        "assert all(version(n)==v for n,v in locked.items()); "
        "import aiflow.resource_bundle as rb; "
        "assert Path(rb.__file__).resolve().is_relative_to(root); "
        "m, c = rb.read_bundle(files('aiflow').joinpath('_bundled_resources')); "
        "print(json.dumps({'manifest': m, 'paths': sorted(c)}))"
    )
    res2 = _run_raw(str(python), "-I", "-B", "-c", code, str(target), json.dumps(locked), cwd=cwd)
    assert res2.returncode == 0, res2.stderr
    return json.loads(res2.stdout)


def test_offline_distributions_and_incomplete_sdist(
    tmp_path: Path,
    module_wheelhouse: tuple[Path, dict[str, str]],
    module_seed_venv: Path,
    module_repo_sources: tuple[bytes, dict[str, Path]],
    module_synthetic_sdist: Path,
) -> None:
    identity, repo_seeds = module_repo_sources
    wheelhouse, locked = module_wheelhouse
    resources, manifests = [], []
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:

        def run_mode(mode: str):
            src, cwd = tmp_path / mode, tmp_path / f"work-{mode}"
            shutil.copytree(repo_seeds[mode], src, symlinks=True)
            cwd.mkdir()
            before = {
                p.relative_to(src).as_posix(): p.read_bytes()
                for p in (src / ".ai").rglob("*")
                if p.is_file()
            }
            direct = _build(src, tmp_path / f"{mode}-direct", "wheel", cwd)
            d_res = _wheel_resources(direct, identity)
            d_man = json.loads(d_res["manifest.json"])
            dw, rw = tmp_path / f"w-{mode}-d", tmp_path / f"w-{mode}-r"
            dw.mkdir()
            rw.mkdir()
            di = pool.submit(
                _installed_bundle,
                direct,
                wheelhouse,
                locked,
                tmp_path / f"{mode}-di",
                dw,
                seed_venv=module_seed_venv,
            )
            sdist = _build(src, tmp_path / f"{mode}-sdist", "sdist", cwd)
            _inspect_sdist(sdist, identity, {e["path"] for e in d_man["files"]})
            rebuilt = _build(sdist, tmp_path / f"{mode}-rebuilt", "wheel", cwd)
            r_res = _wheel_resources(rebuilt, identity)
            ri = pool.submit(
                _installed_bundle,
                rebuilt,
                wheelhouse,
                locked,
                tmp_path / f"{mode}-ri",
                rw,
                seed_venv=module_seed_venv,
            )
            assert {
                p.relative_to(src).as_posix(): p.read_bytes()
                for p in (src / ".ai").rglob("*")
                if p.is_file()
            } == before
            return [d_res, r_res], [di, ri]

        futs = [pool.submit(run_mode, m) for m in ("lf", "crlf")]
        insts = []
        for f in futs:
            mr, mi = f.result()
            resources.extend(mr)
            insts.extend(mi)
        manifests = [i.result() for i in insts]
    canonical_paths = (
        sorted(f"schemas/{p.name}" for p in (ROOT / ".ai/schemas").glob("*.json"))
        + sorted(f"policy/{p.name}" for p in (ROOT / ".ai/policy").glob("*.yaml"))
        + ["templates/spec.md"]
    )
    assert all(r == resources[0] for r in resources) and all(m == manifests[0] for m in manifests)
    assert manifests[0]["paths"] == sorted(canonical_paths)

    unpacked = _unpack_sdist(module_synthetic_sdist, tmp_path / "inc-sdist")
    (unpacked / ".ai/templates/spec.md").unlink()
    out = tmp_path / "inc-wheel"
    out.mkdir()
    res = _run_raw(
        sys.executable,
        "-I",
        "-m",
        "build",
        "--no-isolation",
        "--wheel",
        "--outdir",
        str(out),
        str(unpacked),
        cwd=tmp_path,
    )
    assert (
        res.returncode != 0
        and "resource path is unavailable" in res.stdout + res.stderr
        and not list(out.glob("*.whl"))
    )


def test_editable_install_and_wheelhouse_validation(
    tmp_path: Path, synthetic_source: Path, module_seed_venv: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out = tmp_path / "editable-wheel"
    out.mkdir()
    _run(
        sys.executable,
        "-I",
        "-c",
        "import setuptools.build_meta as b,sys; b.build_editable(sys.argv[1])",
        str(out),
        cwd=synthetic_source,
    )
    wheels = list(out.glob("*.whl"))
    tgt = tmp_path / "editable-venv"
    shutil.copytree(module_seed_venv, tgt, symlinks=True)
    py = tgt / ("Scripts/python.exe" if sys.platform == "win32" else "bin/python")
    _run(
        str(py),
        "-I",
        "-m",
        "pip",
        "install",
        "--no-index",
        "--no-deps",
        str(wheels[0]),
        cwd=tmp_path,
    )
    _run(
        str(py),
        "-I",
        "-c",
        "import aiflow,sys; from pathlib import Path; "
        "assert Path(aiflow.__file__).resolve().is_relative_to(Path(sys.argv[1]).resolve())",
        str(synthetic_source / "src"),
        cwd=tmp_path,
    )
    assert not (synthetic_source / "src/aiflow/_bundled_resources").exists()

    # _regular_bytes hardlink/unknown link + entry_points + closure + project reqs + scripts dir
    site = tmp_path / "site"
    site.mkdir()
    outside = tmp_path / "out"
    outside.write_bytes(b"ext")
    os.link(outside, site / "linked")
    orig_read = Path.read_bytes
    reads: list[Path] = []
    monkeypatch.setattr(Path, "read_bytes", lambda p: (reads.append(p), orig_read(p))[1])
    with pytest.raises(ValueError, match="non-unique links"):
        _regular_bytes(site, "linked")
    assert reads == [] and outside.read_bytes() == b"ext"
    (site / "file").write_bytes(b"u")
    orig_lstat = Path.lstat
    monkeypatch.setattr(
        Path,
        "lstat",
        lambda p: (
            SimpleNamespace(st_mode=orig_lstat(p).st_mode, st_file_attributes=0, st_nlink=0)
            if p == site / "file"
            else orig_lstat(p)
        ),
    )
    with pytest.raises(ValueError, match="non-unique links"):
        _regular_bytes(site, "file")
    monkeypatch.undo()

    (tmp_path / "v/out").mkdir(parents=True)
    with pytest.raises(ValueError, match="scripts directory escapes venv"):
        _scripts_directory(tmp_path / "v", tmp_path / "out")

    info_d = tmp_path / "toy-1.dist-info"
    info_d.mkdir()
    (info_d / "entry_points.txt").write_bytes(b"[console_scripts]\nchanged = toy:main\n")
    ep_orig = b"[console_scripts]\nknown = toy:main\n"
    ep_dig = base64.urlsafe_b64encode(hashlib.sha256(ep_orig).digest()).decode().rstrip("=")
    monkeypatch.setattr(configparser.ConfigParser, "read_string", lambda *_: pytest.fail("parsed"))
    with pytest.raises(ValueError, match="entry points integrity mismatch"):
        _console_scripts(
            tmp_path,
            "toy-1.dist-info",
            [["toy-1.dist-info/entry_points.txt", f"sha256={ep_dig}", str(len(ep_orig))]],
        )
    monkeypatch.undo()

    locked = _locked_versions()
    deps = {n: [] for n in locked}
    deps["jsonschema"] = [
        Requirement(n) for n in ("attrs", "jsonschema-specifications", "referencing", "rpds-py")
    ]
    deps["referencing"] = [Requirement('typing-extensions; python_version < "3.13"')]
    assert _verify_closure(locked, deps, python_version="3.11") == set(locked)
    deps.pop("typing-extensions")
    assert _verify_closure(locked, deps, python_version="3.13") == set(locked) - {
        "typing-extensions"
    }
    with pytest.raises(ValueError, match="missing active runtime dependency"):
        _verify_closure(locked, deps, python_version="3.11")
    deps["referencing"].append(Requirement('new-dep; python_version >= "3.13"'))
    with pytest.raises(ValueError, match="unrecognized or incompatible"):
        _verify_closure(locked, deps, python_version="3.13")
    with pytest.raises(ValueError, match="unrecognized project runtime requirement"):
        _verify_project_requirements(
            {"project": {"dependencies": ["PyYAML>=6,<7", "jsonschema>=4,<5", "new-dep"]}}, locked
        )


@pytest.mark.parametrize(
    "case",
    [
        "traversal",
        "absolute",
        "backslash",
        "duplicate",
        "no_hash",
        "bad_hash",
        "bad_size",
        "unknown",
        "data",
        "script",
        "unknown_metadata",
        "missing_record",
    ],
)
def test_record_rejects_invalid_inputs_without_reading_outside(tmp_path: Path, case: str) -> None:
    site = tmp_path / "site"
    (site / "toy").mkdir(parents=True)
    (site / "toy/file.py").write_bytes(b"safe\n")
    outside = tmp_path / "outside"
    outside.write_bytes(b"preserve\n")
    dig = base64.urlsafe_b64encode(hashlib.sha256(b"safe\n").digest()).decode().rstrip("=")
    rows = [["toy/file.py", f"sha256={dig}", "5"], ["toy-1.dist-info/RECORD", "", ""]]
    edits = {
        "traversal": lambda: rows[0].__setitem__(0, "../outside"),
        "absolute": lambda: rows[0].__setitem__(0, "/outside"),
        "backslash": lambda: rows[0].__setitem__(0, "toy\\file.py"),
        "duplicate": lambda: rows.append(rows[0][:]),
        "no_hash": lambda: rows[0].__setitem__(1, ""),
        "bad_hash": lambda: rows[0].__setitem__(1, "sha256=" + "0" * 43),
        "bad_size": lambda: rows[0].__setitem__(2, "99"),
        "unknown": lambda: rows[0].__setitem__(0, "unknown/file.py"),
        "data": lambda: rows[0].__setitem__(0, "toy-1.data/scripts/run"),
        "script": lambda: rows[0].__setitem__(0, "../../Scripts/unrecognized.exe"),
        "unknown_metadata": lambda: rows[0].__setitem__(0, "toy-1.dist-info/direct_url.json"),
        "missing_record": lambda: rows.pop(),
    }
    edits[case]()
    buf = io.StringIO(newline="")
    csv.writer(buf, lineterminator="\n").writerows(rows)
    with pytest.raises(ValueError):
        _record_files(site, "toy-1.dist-info", buf.getvalue(), {"toy"}, {"known"})
    assert outside.read_bytes() == b"preserve\n"


def test_record_links_scripts_and_wheelhouse_failures(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    site = tmp_path / "venv/lib/site-packages"
    (site / "toy").mkdir(parents=True)
    (site / "toy/file.py").write_bytes(b"safe\n")
    scripts = tmp_path / "venv/Scripts"
    scripts.mkdir()
    monkeypatch.setattr(sys, "prefix", str(tmp_path / "venv"))
    monkeypatch.setattr(sysconfig, "get_path", lambda _: str(scripts))
    scr = scripts / ("known.exe" if os.name == "nt" else "known")
    dig = base64.urlsafe_b64encode(hashlib.sha256(b"safe\n").digest()).decode().rstrip("=")
    raw_scr = os.path.relpath(scr, site).replace("\\", "/")
    assert (
        _record_files(
            site,
            "toy-1.dist-info",
            f"toy/file.py,sha256={dig},5\n{raw_scr},sha256=ignored,1\ntoy-1.dist-info/RECORD,,\n",
            {"toy"},
            {"known"},
        )
        == {"toy/file.py": b"safe\n"}
        and not scr.exists()
    )
    monkeypatch.undo()

    (site / "toy/file.py").unlink()
    outside = tmp_path / "outside-rec"
    outside.write_bytes(b"safe\n")
    with _link_guard(site / "toy/file.py", outside, "file_symlink"):
        with pytest.raises(ValueError, match="linked distribution path"):
            _record_files(
                site,
                "toy-1.dist-info",
                f"toy/file.py,sha256={dig},5\ntoy-1.dist-info/RECORD,,\n",
                {"toy"},
                set(),
            )

    for kind in ("symlink", "junction"):
        p = tmp_path / f"v-{kind}"
        p.mkdir()
        out = tmp_path / f"o-{kind}"
        out.mkdir()
        (out / "m").write_bytes(b"p\n")
        with _link_guard(p / "Scripts", out, kind):
            with pytest.raises(ValueError, match="scripts directory contains a link"):
                _scripts_directory(p, p / "Scripts")

    for case in ("missing", "wrong_version", "wrong_tag"):
        lk = _locked_versions()
        if case == "missing":
            lk.pop("pyyaml")
        elif case == "wrong_version":
            lk["attrs"] = "0.0.0"
        else:
            monkeypatch.setattr(sys.modules[__name__], "sys_tags", lambda: iter(()))
        monkeypatch.setattr(sys.modules[__name__], "_locked_versions", lambda lk=lk: lk)
        with pytest.raises(ValueError):
            _wheelhouse(tmp_path / f"wh-{case}")
        monkeypatch.undo()


@pytest.mark.parametrize("kind", ["symlink", "junction"])
@pytest.mark.parametrize(
    "position", ["build-lib", "package", "bundle", "wheel-pkg", "wheel-sibling"]
)
def test_build_and_wheel_reject_directory_links(
    tmp_path: Path, synthetic_source: Path, kind: str, position: str
) -> None:
    out = tmp_path / "outside"
    out.mkdir()
    marker = out / (
        "manifest.json"
        if position == "bundle"
        else ("__init__.py" if "wheel" in position else "marker.txt")
    )
    marker.write_bytes(b"preserve\n")
    links = {
        "build-lib": synthetic_source / "build/lib",
        "package": synthetic_source / "build/lib/aiflow",
        "bundle": synthetic_source / "build/lib/aiflow/_bundled_resources",
        "wheel-pkg": synthetic_source / "src/aiflow/ext_pkg",
        "wheel-sibling": synthetic_source / "src/ext_pkg",
    }
    link = links[position]
    link.parent.mkdir(parents=True, exist_ok=True)
    cmd = (
        ["bdist_wheel", "--dist-dir", str(tmp_path / "dist")]
        if "wheel" in position
        else ["build_py", "--build-lib", str(synthetic_source / "build/lib")]
    )
    exp = (
        "package source contains a link or reparse point"
        if "wheel" in position
        else "resource path contains a link or reparse point"
    )
    with _link_guard(link, out, kind):
        res = _run_raw(
            sys.executable, "-I", "setup.py", *cmd, cwd=synthetic_source, env_cwd=tmp_path
        )
        assert (
            res.returncode != 0
            and exp in res.stdout + res.stderr
            and marker.read_bytes() == b"preserve\n"
        )


@pytest.mark.parametrize(
    "case",
    [
        "linked-py",
        "pre-manifest",
        "diff-py",
        "direct-whl",
        "direct-sdist",
        "hardlink-pkg",
        "hardlink-bnd",
        "hardlink-meta",
        "traversal",
        "unknown-root",
        "unknown-pkg",
    ],
)
def test_build_non_overwriting_and_output_guards(
    tmp_path: Path, synthetic_source: Path, case: str
) -> None:
    bl, dist = synthetic_source / "build/lib", tmp_path / "dist"
    dist.mkdir()
    outside = tmp_path / "outside"
    outside.write_bytes(b"preserve\n")
    cleanup = None
    if case == "linked-py":
        (bl / "aiflow").mkdir(parents=True)
        cleanup = _link_guard(bl / "aiflow/__init__.py", outside, "file_symlink")
        cleanup.__enter__()
        cmd, exp, check_p = (
            ["build_py", "--build-lib", str(bl)],
            "resource path contains a link or reparse point",
            outside,
        )
    elif case == "pre-manifest":
        (bl / "aiflow/_bundled_resources").mkdir(parents=True)
        check_p = bl / "aiflow/_bundled_resources/manifest.json"
        check_p.write_bytes(b"existing\n")
        cmd, exp = (
            ["build_py", "--build-lib", str(bl)],
            "bundle inventory does not match the allowlist",
        )
    elif case == "diff-py":
        (bl / "aiflow").mkdir(parents=True)
        check_p = bl / "aiflow/cli.py"
        check_p.write_bytes(b"preserve\n")
        cmd, exp = (
            ["build_py", "--build-lib", str(bl)],
            "existing Python build output differs from source",
        )
    elif case in {"direct-whl", "direct-sdist"}:
        check_p = dist / (
            "aiflow-0.5.0-py3-none-any.whl" if case == "direct-whl" else "aiflow-0.5.0.tar.gz"
        )
        check_p.write_bytes(b"preserve\n")
        cmd = ["bdist_wheel" if case == "direct-whl" else "sdist", "--dist-dir", str(dist)]
        exp = (
            "wheel output already exists"
            if case == "direct-whl"
            else "source archive output already exists"
        )
    elif case.startswith("hardlink-"):
        links = {
            "hardlink-pkg": bl / "aiflow/__init__.py",
            "hardlink-bnd": bl / "aiflow/_bundled_resources/manifest.json",
            "hardlink-meta": synthetic_source / "src/aiflow.egg-info/PKG-INFO",
        }
        lnk = links[case]
        lnk.parent.mkdir(parents=True)
        try:
            os.link(outside, lnk)
        except OSError as error:
            pytest.skip(f"hard links unavailable: {error}")
        cmd = (
            ["sdist", "--dist-dir", str(dist)]
            if case == "hardlink-meta"
            else ["build_py", "--build-lib", str(bl)]
        )
        exp = (
            "metadata output contains a link or invalid file"
            if case == "hardlink-meta"
            else "resource file is not an ordinary file"
        )
        check_p = outside
    elif case == "traversal":
        (synthetic_source / "build").mkdir()
        out_dir = tmp_path / "trav-out"
        out_dir.mkdir()
        check_p = out_dir / "marker"
        check_p.write_bytes(b"preserve\n")
        cmd, exp = (
            ["build_py", "--build-lib", str(synthetic_source / "build/../../trav-out")],
            "bundle build output contains a parent traversal",
        )
    else:
        check_p = (bl if case == "unknown-root" else bl / "aiflow") / "unexpected.py"
        check_p.parent.mkdir(parents=True)
        check_p.write_bytes(b"preserve\n")
        cmd, exp = (
            ["build_py", "--build-lib", str(bl)],
            "unexpected file in existing Python build output",
        )
    before = check_p.read_bytes()
    try:
        res = _run_raw(
            sys.executable, "-I", "setup.py", *cmd, cwd=synthetic_source, env_cwd=tmp_path
        )
        assert (
            res.returncode != 0
            and exp in res.stdout + res.stderr
            and check_p.read_bytes() == before
        )
    finally:
        if cleanup is not None:
            cleanup.__exit__(None, None, None)


def test_setup_direct_guards_reuse_incremental_and_cleanup(
    tmp_path: Path, synthetic_source: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import setuptools
    from setuptools import Distribution

    with monkeypatch.context() as p:
        p.setattr(setuptools, "setup", lambda **_: None)
        cmds = runpy.run_path(str(ROOT / "setup.py"))

    orig_lstat, orig_read, orig_open = Path.lstat, Path.read_bytes, Path.open
    rb_mod_path = ROOT / "src/aiflow/resource_bundle.py"
    with monkeypatch.context() as p:
        p.setattr(
            Path,
            "lstat",
            lambda path: (
                SimpleNamespace(st_mode=orig_lstat(path).st_mode, st_file_attributes=0, st_nlink=0)
                if path == rb_mod_path
                else orig_lstat(path)
            ),
        )
        p.setattr(importlib.util, "spec_from_file_location", lambda *a, **k: pytest.fail("loaded"))
        with pytest.raises(ValueError):
            cmds["resource_module"]()

    for tk in ("metadata", "python_output"):
        out_d = tmp_path / f"out-{tk}"
        out_d.mkdir()
        tgt, src_f = out_d / "existing", tmp_path / f"src-{tk}.py"
        tgt.write_bytes(b"p\n")
        src_f.write_bytes(b"p\n")
        with monkeypatch.context() as p:
            p.setattr(
                Path,
                "lstat",
                lambda path: (
                    SimpleNamespace(
                        st_mode=orig_lstat(path).st_mode, st_file_attributes=0, st_nlink=0
                    )
                    if path == tgt
                    else orig_lstat(path)
                ),
            )
            p.setattr(
                Path,
                "read_bytes",
                lambda path: pytest.fail("read") if path == tgt else orig_read(path),
            )
            p.setattr(
                Path,
                "open",
                lambda path, *a, **k: (
                    pytest.fail("open") if path == tgt else orig_open(path, *a, **k)
                ),
            )
            with pytest.raises(ValueError):
                if tk == "metadata":
                    cmds["_guard_metadata_path"](out_d, inspect_children=True)
                else:
                    ct = cmds["ResourceBuild"]
                    p.setitem(ct.copy_file.__globals__, "resource_module", lambda: _resource_module)
                    ct(Distribution()).copy_file(str(src_f), str(tgt))

    # Repeated build reuses bundle; changed source/resource updates wheel cleanly
    args = [
        sys.executable,
        "-I",
        "setup.py",
        "build_py",
        "--build-lib",
        str(synthetic_source / "build/lib"),
    ]
    _run(*args, cwd=synthetic_source)
    bnd = synthetic_source / "build/lib/aiflow/_bundled_resources"
    for f in bnd.rglob("*"):
        if f.is_file():
            os.utime(f, ns=(946684800_000_000_000, 946684800_000_000_000))
    b_snap = {
        f.relative_to(bnd).as_posix(): (f.read_bytes(), f.stat().st_mtime_ns)
        for f in bnd.rglob("*")
        if f.is_file()
    }
    _run(*args, cwd=synthetic_source)
    assert {
        f.relative_to(bnd).as_posix(): (f.read_bytes(), f.stat().st_mtime_ns)
        for f in bnd.rglob("*")
        if f.is_file()
    } == b_snap

    first_w = _build(synthetic_source, tmp_path / "w1", "wheel", tmp_path)
    fb = first_w.read_bytes()
    with (synthetic_source / "src/aiflow/cli.py").open("ab") as s:
        s.write(b"\n# chg\n")
    with (synthetic_source / ".ai/templates/spec.md").open("ab") as s:
        s.write(b"\nchg\n")
    second_w = _build(synthetic_source, tmp_path / "w2", "wheel", tmp_path)
    assert (
        first_w.read_bytes() == fb
        and _wheel_resources(first_w, b"synthetic-only-identity")["manifest.json"]
        != _wheel_resources(second_w, b"synthetic-only-identity")["manifest.json"]
    )
    with zipfile.ZipFile(second_w) as arc:
        assert arc.read("aiflow/cli.py").endswith(b"\n# chg\n")


@pytest.mark.parametrize("kind", ["file_symlink", "dir_symlink", "dir_junction"])
def test_build_does_not_execute_linked_helper_and_staging_guards(
    tmp_path: Path, synthetic_source: Path, kind: str
) -> None:
    d = synthetic_source / "src/aiflow"
    if kind == "file_symlink":
        link, outside = d / "resource_bundle.py", tmp_path / "out-h.py"
        link.rename(tmp_path / "orig.py")
    else:
        link, out_d = d, tmp_path / "out-pkg"
        d.rename(out_d)
        outside = out_d / "resource_bundle.py"
    outside.write_bytes(b'print("SYNTHETIC_HELPER_EXECUTED")\n')
    with _link_guard(link, outside if kind == "file_symlink" else outside.parent, kind):
        res = _run_raw(
            sys.executable,
            "-I",
            "setup.py",
            "build_py",
            "--build-lib",
            str(synthetic_source / "build/lib"),
            cwd=synthetic_source,
            env_cwd=tmp_path,
        )
        assert (
            res.returncode != 0
            and "package source contains a link or reparse point" in res.stdout + res.stderr
            and "SYNTHETIC_HELPER_EXECUTED" not in res.stdout + res.stderr
        )


@pytest.mark.parametrize("cmd", ["sdist", "wheel_staging"])
@pytest.mark.parametrize("kind", ["directory", "symlink", "junction"])
def test_staging_rejects_existing_without_modification(
    tmp_path: Path, synthetic_source: Path, cmd: str, kind: str
) -> None:
    stage = synthetic_source / ("aiflow-0.5.0" if cmd == "sdist" else "build/wheel-staging")
    stage.parent.mkdir(parents=True, exist_ok=True)
    out_d = tmp_path / "out"
    out_d.mkdir()
    marker = (stage if kind == "directory" else out_d) / "marker"
    args = (
        ["sdist", "--dist-dir", str(tmp_path / "dist")]
        if cmd == "sdist"
        else ["bdist_wheel", "--bdist-dir", str(stage), "--dist-dir", str(tmp_path / "dist")]
    )
    exp = (
        "source distribution staging path already exists"
        if cmd == "sdist"
        else "wheel staging path already exists"
    )
    if kind == "directory":
        stage.mkdir()
        marker.write_bytes(b"p\n")
        res = _run_raw(
            sys.executable, "-I", "setup.py", *args, cwd=synthetic_source, env_cwd=tmp_path
        )
        assert (
            res.returncode != 0 and exp in res.stdout + res.stderr and marker.read_bytes() == b"p\n"
        )
    else:
        marker.write_bytes(b"p\n")
        with _link_guard(stage, out_d, kind):
            res = _run_raw(
                sys.executable, "-I", "setup.py", *args, cwd=synthetic_source, env_cwd=tmp_path
            )
            assert (
                res.returncode != 0
                and exp in res.stdout + res.stderr
                and marker.read_bytes() == b"p\n"
            )


@pytest.mark.parametrize("command", ["sdist", "pep517_metadata"])
@pytest.mark.parametrize("kind", ["directory_symlink", "directory_junction", "file_symlink"])
def test_metadata_refuses_links_and_cleans_egg_info_temps(
    tmp_path: Path, synthetic_source: Path, command: str, kind: str
) -> None:
    out_d = tmp_path / "outside"
    out_d.mkdir()
    marker = out_d / "PKG-INFO"
    marker.write_bytes(b"preserve\n")
    meta = synthetic_source / "src/aiflow.egg-info" if command == "sdist" else tmp_path / "metadata"
    if kind == "file_symlink":
        d = meta if command == "sdist" else meta / "aiflow-0.5.0.dist-info"
        d.mkdir(parents=True)
        link = d / "PKG-INFO"
    else:
        link = meta
    with _link_guard(link, marker if kind == "file_symlink" else out_d, kind):
        if command == "sdist":
            argv = [sys.executable, "-I", "setup.py", "sdist", "--dist-dir", str(tmp_path / "dist")]
            exp = "package source contains a link or reparse point"
        else:
            argv = [
                sys.executable,
                "-I",
                "-c",
                "import setuptools.build_meta as b,sys; "
                "b.prepare_metadata_for_build_wheel(sys.argv[1])",
                str(meta),
            ]
            exp = (
                "distribution metadata output already exists"
                if kind == "file_symlink"
                else "metadata output path contains a link or invalid directory"
            )
        res = _run_raw(*argv, cwd=synthetic_source, env_cwd=tmp_path)
        assert (
            res.returncode != 0
            and exp in res.stdout + res.stderr
            and marker.read_bytes() == b"preserve\n"
        )


@pytest.mark.parametrize("mode", ["wheel", "pep517_metadata"])
def test_egg_info_temp_directories_cleaned_preserving_siblings(
    tmp_path: Path, synthetic_source: Path, mode: str
) -> None:
    sib = synthetic_source / "build/preserve-sibling/marker.txt"
    sib.parent.mkdir(parents=True)
    sib.write_bytes(b"preserve-sibling\n")
    if mode == "wheel":
        assert _build(synthetic_source, tmp_path / "wheel-out", "wheel", tmp_path).is_file()
    else:
        meta = tmp_path / "metadata"
        meta.mkdir()
        _run(
            sys.executable,
            "-I",
            "-c",
            "import setuptools.build_meta as b,sys; "
            "b.prepare_metadata_for_build_wheel(sys.argv[1])",
            str(meta),
            cwd=synthetic_source,
        )
        assert list(meta.glob("aiflow-*.dist-info/METADATA"))
    assert (
        list((synthetic_source / "build").glob("aiflow-egg-info-*")) == []
        and sib.read_bytes() == b"preserve-sibling\n"
    )
