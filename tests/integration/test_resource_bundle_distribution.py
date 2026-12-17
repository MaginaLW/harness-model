"""Build and inspect distributions without borrowing the source checkout at runtime."""

from __future__ import annotations

import base64
import concurrent.futures
import csv
import hashlib
import importlib
import importlib.metadata
import io
import json
import os
import runpy
import shutil
import stat
import subprocess
import sys
import sysconfig
import tarfile
import tomllib
import zipfile
from email.parser import BytesParser, Parser
from pathlib import Path, PurePosixPath
from types import SimpleNamespace

import pytest
from packaging.requirements import Requirement
from packaging.tags import parse_tag, sys_tags
from packaging.utils import canonicalize_name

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


def _b64sha(data: bytes) -> str:
    return base64.urlsafe_b64encode(hashlib.sha256(data).digest()).decode().rstrip("=")


def _is_link(info: os.stat_result) -> bool:
    return stat.S_ISLNK(info.st_mode) or bool(getattr(info, "st_file_attributes", 0) & 0x400)


def _check_dir(base: Path, rel: PurePosixPath | None, err: str) -> None:
    cur = base
    for part in (None, *(rel.parts if rel else ())):
        if part is not None:
            cur /= part
        info = cur.lstat()
        if not stat.S_ISDIR(info.st_mode) or _is_link(info):
            raise ValueError(err)


def _regular_bytes(root: Path, relative: str) -> bytes:
    path, parts = root, PurePosixPath(relative).parts
    if not stat.S_ISDIR(root.lstat().st_mode) or _is_link(root.lstat()):
        raise ValueError("invalid distribution root")
    for idx, part in enumerate(parts):
        path /= part
        info = path.lstat()
        if _is_link(info):
            raise ValueError("linked distribution path")
        if idx < len(parts) - 1:
            if not stat.S_ISDIR(info.st_mode):
                raise ValueError("distribution ancestor is not a directory")
        elif not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError("distribution file is not regular or non-unique links")
    return path.read_bytes()


def _wheelhouse(root: Path) -> dict[str, str]:
    lock = tomllib.loads((ROOT / "uv.lock").read_text(encoding="utf-8"))
    locked = {
        canonicalize_name(p["name"]): p["version"]
        for p in lock["package"]
        if canonicalize_name(p["name"]) in RUNTIME_TOPS
    }
    if set(locked) != set(RUNTIME_TOPS):
        raise ValueError("missing locked runtime dependency")
    site = Path(sysconfig.get_path("purelib"))
    assert site.resolve().is_relative_to(Path(sys.prefix).resolve())
    _check_dir(
        Path(sys.prefix), PurePosixPath(*site.relative_to(Path(sys.prefix)).parts), "linked site"
    )
    root.mkdir()
    dependencies: dict[str, list[Requirement]] = {}
    pending = ["pyyaml", "jsonschema"]
    while pending:
        name = pending.pop()
        if name in dependencies:
            continue
        dist = importlib.metadata.distribution(name)
        dist_info = Path(str(dist._path)).name
        raw = _regular_bytes(site, f"{dist_info}/RECORD").decode("utf-8")
        rows = list(csv.reader(io.StringIO(raw, newline="")))
        files: dict[str, bytes] = {}
        for row in rows:
            rel, dig, sz = row
            p = PurePosixPath(rel)
            if p.parts[0] not in RUNTIME_TOPS[name] | {dist_info} or rel == f"{dist_info}/RECORD":
                continue
            if p.suffix == ".pyc" and "__pycache__" in p.parts:
                continue
            data = _regular_bytes(site, rel)
            if dig != f"sha256={_b64sha(data)}" or int(sz) != len(data):
                raise ValueError("distribution file digest mismatch")
            files[rel] = data
        meta = BytesParser().parsebytes(files[f"{dist_info}/METADATA"])
        assert canonicalize_name(meta["Name"]) == name and meta["Version"] == locked[name]
        tags = BytesParser().parsebytes(files[f"{dist_info}/WHEEL"]).get_all("Tag", [])
        compat = [t for t in tags if parse_tag(t).intersection(sys_tags())]
        dependencies[name] = [Requirement(v) for v in meta.get_all("Requires-Dist", [])]
        for req in dependencies[name]:
            if req.marker is not None and not req.marker.evaluate({"extra": ""}):
                continue
            dep = canonicalize_name(req.name)
            assert dep in locked and not req.url and req.specifier.contains(locked[dep])
            pending.append(dep)
        fname = f"{name.replace('-', '_')}-{locked[name]}-{compat[0]}.whl"
        with zipfile.ZipFile(root / fname, "w", zipfile.ZIP_DEFLATED) as arc:
            w_rows = []
            for p_str, data in sorted(files.items()):
                arc.writestr(p_str, data)
                w_rows.append((p_str, f"sha256={_b64sha(data)}", str(len(data))))
            out = io.StringIO(newline="")
            csv.writer(out, lineterminator="\n").writerows(
                [*w_rows, (f"{dist_info}/RECORD", "", "")]
            )
            arc.writestr(f"{dist_info}/RECORD", out.getvalue())
    return {name: locked[name] for name in dependencies}


def _environment(cwd: Path) -> dict[str, str]:
    home, tmp = cwd / "empty-home", cwd / "temp"
    home.mkdir(exist_ok=True)
    tmp.mkdir(exist_ok=True)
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
        **{k: str(tmp) for k in ("TMPDIR", "TMP", "TEMP")},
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
    assert res.returncode == 0, f"{arguments!r}\n{res.stdout}\n{res.stderr}"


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
    for name in (".ai/repository-id", ".ai/tasks/TASK-9999/task.yaml", "tests/p.py", "docs/h.md"):
        p = root / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(identity + b"\n")


def _unpack_sdist(sdist: Path, destination: Path) -> Path:
    destination.mkdir()
    prefix: str | None = None
    with tarfile.open(sdist, "r:gz") as arc:
        for item in arc.getmembers():
            parts = PurePosixPath(item.name).parts
            assert parts and not PurePosixPath(item.name).is_absolute() and ".." not in parts
            prefix = parts[0] if prefix is None else prefix
            assert parts[0] == prefix
            tgt = destination.joinpath(*parts)
            if item.isdir():
                tgt.mkdir(parents=True, exist_ok=True)
            elif item.isfile():
                tgt.parent.mkdir(parents=True, exist_ok=True)
                stream = arc.extractfile(item)
                assert stream is not None
                with tgt.open("xb") as out:
                    shutil.copyfileobj(stream, out)
    assert prefix is not None
    return destination / prefix


def _build(source: Path, output: Path, kind: str, cwd: Path) -> Path:
    output.mkdir()
    if source.is_file():
        source = _unpack_sdist(source, output.parent / f"{output.name}-source")
    cmd = [sys.executable, "-I", "-m", "build", "--no-isolation", f"--{kind}", "--outdir"]
    res = _run_raw(*cmd, str(output), str(source), cwd=cwd)
    assert res.returncode == 0, f"{cmd!r}\n{res.stdout}\n{res.stderr}"
    combined = f"{res.stdout}\n{res.stderr}"
    assert not ("README.md" in combined and "cannot be found" in combined), combined
    files = list(output.glob("*.whl" if kind == "wheel" else "*.tar.gz"))
    assert len(files) == 1
    return files[0]


def _installed_bundle(
    wheel: Path,
    wheelhouse: Path,
    locked: dict[str, str],
    target: Path,
    cwd: Path,
    *,
    seed_venv: Path | None = None,
) -> dict:
    assert not cwd.resolve().is_relative_to(ROOT.resolve())
    if seed_venv is None:
        _run(sys.executable, "-I", "-m", "venv", str(target), cwd=cwd)
    else:
        shutil.copytree(seed_venv, target, symlinks=True)
    python = target / ("Scripts/python.exe" if sys.platform == "win32" else "bin/python")
    pip_args = [str(python), "-I", "-m", "pip", "install", "--no-index", "--find-links"]
    _run(*pip_args, str(wheelhouse), str(wheel), cwd=cwd)
    _run(str(python), "-I", "-m", "pip", "check", cwd=cwd)
    assert (
        "usage: aiflow"
        in _run_raw(str(python), "-I", "-B", "-m", "aiflow", "--help", cwd=cwd).stdout
    )
    code = (
        "import json, sys, aiflow, importlib.resources as r; from pathlib import Path; "
        "import aiflow.resource_bundle as rb; root=Path(sys.argv[1]).resolve(); "
        "assert Path(aiflow.__file__).resolve().is_relative_to(root); "
        "m, c = rb.read_bundle(r.files('aiflow').joinpath('_bundled_resources')); "
        "print(json.dumps({'manifest': m, 'paths': sorted(c)}))"
    )
    res = _run_raw(str(python), "-I", "-B", "-c", code, str(target), cwd=cwd)
    assert res.returncode == 0, res.stderr
    return json.loads(res.stdout)


def _assert_sdist_readme(sdist: Path, source_readme: bytes, *, identity: bytes) -> None:
    with tarfile.open(sdist, "r:gz") as arc:
        members = arc.getmembers()
        prefix: str | None = None
        for item in members:
            parts = PurePosixPath(item.name).parts
            assert parts and not PurePosixPath(item.name).is_absolute() and ".." not in parts
            prefix = parts[0] if prefix is None else prefix
            assert parts[0] == prefix
            if item.isfile():
                stream = arc.extractfile(item)
                assert stream is not None and identity not in stream.read()
        assert prefix is not None
        top_readmes = [m for m in members if PurePosixPath(m.name).parts == (prefix, "README.md")]
        all_readmes = [m for m in members if PurePosixPath(m.name).name == "README.md"]
        assert len(top_readmes) == 1 and len(all_readmes) == 1 and top_readmes[0].isfile()
        readme_stream = arc.extractfile(top_readmes[0])
        assert readme_stream is not None and readme_stream.read() == source_readme


def _assert_wheel_readme(wheel: Path, expected_readme: str, *, identity: bytes) -> dict[str, bytes]:
    with zipfile.ZipFile(wheel) as arc:
        names = arc.namelist()
        assert all(identity not in arc.read(n) for n in names if not n.endswith("/"))
        meta_names = [n for n in names if n.endswith(".dist-info/METADATA")]
        assert len(meta_names) == 1
        meta = Parser().parsestr(arc.read(meta_names[0]).decode("utf-8"))
        assert meta["Description-Content-Type"] == "text/markdown"
        payload = meta.get_payload()
        assert isinstance(payload, str) and payload.strip() != ""
        assert payload.replace("\r\n", "\n") == expected_readme
        return {n.removeprefix(BUNDLE): arc.read(n) for n in names if n.startswith(BUNDLE)}


def test_offline_distributions_editable_and_incomplete_sdist(tmp_path: Path) -> None:
    wh = tmp_path / "wh"
    locked = _wheelhouse(wh)
    seed_venv = tmp_path / "seed-venv"
    _run(sys.executable, "-I", "-m", "venv", str(seed_venv), cwd=tmp_path)
    identity = (ROOT / ".ai/repository-id").read_bytes().strip()
    expected_readme_bytes = (ROOT / "README.md").read_bytes()
    expected_readme_text = expected_readme_bytes.decode("utf-8").replace("\r\n", "\n")
    assert expected_readme_text.strip() != ""
    manifests, resources = [], []
    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        futs = []
        for mode in ("lf", "crlf"):
            src, cwd = tmp_path / mode, tmp_path / f"work-{mode}"
            _source(src, crlf=mode == "crlf", identity=identity)
            cwd.mkdir()
            direct = _build(src, tmp_path / f"{mode}-direct", "wheel", cwd)
            resources.append(_assert_wheel_readme(direct, expected_readme_text, identity=identity))
            sdist = _build(src, tmp_path / f"{mode}-sdist", "sdist", cwd)
            _assert_sdist_readme(sdist, expected_readme_bytes, identity=identity)
            rebuilt = _build(sdist, tmp_path / f"{mode}-rebuilt", "wheel", cwd)
            resources.append(_assert_wheel_readme(rebuilt, expected_readme_text, identity=identity))
            dw, rw = tmp_path / f"w-{mode}-d", tmp_path / f"w-{mode}-r"
            dw.mkdir()
            rw.mkdir()
            futs.append(
                pool.submit(
                    _installed_bundle,
                    direct,
                    wh,
                    locked,
                    tmp_path / f"{mode}-di",
                    dw,
                    seed_venv=seed_venv,
                )
            )
            futs.append(
                pool.submit(
                    _installed_bundle,
                    rebuilt,
                    wh,
                    locked,
                    tmp_path / f"{mode}-ri",
                    rw,
                    seed_venv=seed_venv,
                )
            )
        manifests = [f.result() for f in futs]
    assert all(r == resources[0] for r in resources) and all(m == manifests[0] for m in manifests)

    ed_src = tmp_path / "ed-src"
    _source(ed_src, crlf=False, identity=b"synthetic")
    out = tmp_path / "ed-whl"
    out.mkdir()
    _run(
        sys.executable,
        "-I",
        "-c",
        "import setuptools.build_meta as b,sys; b.build_editable(sys.argv[1])",
        str(out),
        cwd=ed_src,
    )
    assert list(out.glob("*.whl")) and not (ed_src / "src/aiflow/_bundled_resources").exists()

    unpacked = _unpack_sdist(
        _build(ed_src, tmp_path / "sdist", "sdist", tmp_path), tmp_path / "inc-sdist"
    )
    (unpacked / ".ai/templates/spec.md").unlink()
    bad_out = tmp_path / "inc-wheel"
    bad_out.mkdir()
    res = _run_raw(
        sys.executable,
        "-I",
        "-m",
        "build",
        "--no-isolation",
        "--wheel",
        "--outdir",
        str(bad_out),
        str(unpacked),
        cwd=tmp_path,
    )
    assert res.returncode != 0 and "resource path is unavailable" in res.stdout + res.stderr


def test_setup_guards_links_and_cleanup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import setuptools

    src = tmp_path / "src"
    _source(src, crlf=False, identity=b"synthetic")
    bl = src / "build/lib"
    (bl / "aiflow").mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.write_bytes(b"preserve\n")
    try:
        (bl / "aiflow/__init__.py").symlink_to(outside)
    except OSError:
        pass
    else:
        res = _run_raw(
            sys.executable,
            "-I",
            "setup.py",
            "build_py",
            "--build-lib",
            str(bl),
            cwd=src,
            env_cwd=tmp_path,
        )
        assert (
            res.returncode != 0
            and "resource path contains a link or reparse point" in res.stdout + res.stderr
        )
        (bl / "aiflow/__init__.py").unlink()
    (bl / "aiflow/unexpected.py").write_bytes(b"x\n")
    res2 = _run_raw(
        sys.executable,
        "-I",
        "setup.py",
        "build_py",
        "--build-lib",
        str(bl),
        cwd=src,
        env_cwd=tmp_path,
    )
    assert (
        res2.returncode != 0
        and "unexpected file in existing Python build output" in res2.stdout + res2.stderr
    )
    assert outside.read_bytes() == b"preserve\n"

    with monkeypatch.context() as p:
        p.setattr(setuptools, "setup", lambda **_: None)
        cmds = runpy.run_path(str(ROOT / "setup.py"))
        orig_lstat = Path.lstat
        p.setattr(
            Path,
            "lstat",
            lambda path: (
                SimpleNamespace(st_mode=orig_lstat(path).st_mode, st_file_attributes=0, st_nlink=0)
                if path == ROOT / "src/aiflow/resource_bundle.py"
                else orig_lstat(path)
            ),
        )
        with pytest.raises(ValueError):
            cmds["resource_module"]()

    sib = src / "build/preserve-sibling/marker.txt"
    sib.parent.mkdir(parents=True)
    sib.write_bytes(b"preserve-sibling\n")
    assert _build(src, tmp_path / "wheel-out", "wheel", tmp_path).is_file()
    assert (
        list((src / "build").glob("aiflow-egg-info-*")) == []
        and sib.read_bytes() == b"preserve-sibling\n"
    )

    missing_readme_src = tmp_path / "missing-readme-src"
    _source(missing_readme_src, crlf=False, identity=b"synthetic")
    (missing_readme_src / "README.md").unlink()
    missing_out = tmp_path / "missing-readme-sdist"
    missing_out.mkdir()
    res_missing = _run_raw(
        sys.executable,
        "-I",
        "-m",
        "build",
        "--no-isolation",
        "--sdist",
        "--outdir",
        str(missing_out),
        str(missing_readme_src),
        cwd=tmp_path,
    )
    assert (
        res_missing.returncode != 0
        and "resource path is unavailable" in res_missing.stdout + res_missing.stderr
    )

    dangling_src = tmp_path / "dangling-readme-src"
    _source(dangling_src, crlf=False, identity=b"synthetic")
    (dangling_src / "README.md").unlink()
    try:
        (dangling_src / "README.md").symlink_to(tmp_path / "nonexistent-readme-target.md")
    except OSError:
        pass
    else:
        dangling_out = tmp_path / "dangling-readme-sdist"
        dangling_out.mkdir()
        res_dangling = _run_raw(
            sys.executable,
            "-I",
            "-m",
            "build",
            "--no-isolation",
            "--sdist",
            "--outdir",
            str(dangling_out),
            str(dangling_src),
            cwd=tmp_path,
        )
        assert (
            res_dangling.returncode != 0
            and "resource path contains a link or reparse point"
            in res_dangling.stdout + res_dangling.stderr
        )
