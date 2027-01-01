"""Exercise the test suite's temporary-root policy through real pytest runs."""

from __future__ import annotations

import importlib.util
import json
import os
import stat
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from aiflow import process_runner
from tests import _support as test_support
from tests._support import OwnedTempDir, cleanup_owned_tempdirs

PROJECT_CONFTEST = Path(__file__).resolve().parents[1] / "conftest.py"
SOURCE_ROOT = Path(__file__).resolve().parents[2] / "src"


def _mkdir_private(path: Path) -> Path:
    path.mkdir(mode=0o700, exist_ok=True)
    if os.name != "nt":
        os.chmod(path, 0o700)
    return path


def _probe(
    directory: Path,
    *,
    basetemp: Path | None = None,
    tmp_parent: Path | None = None,
    keep_temp: bool = False,
) -> Path:
    directory.mkdir()
    (directory / "conftest.py").write_bytes(PROJECT_CONFTEST.read_bytes())
    (directory / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    (directory / "test_probe.py").write_text(
        "import json, os\nfrom pathlib import Path\ndef test_observe(tmp_path_factory):\n"
        "    root = tmp_path_factory.getbasetemp()\n"
        "    marker = root / 'owned.txt'\n"
        "    marker.write_text('owned', encoding='utf-8')\n"
        "    assert marker.read_text(encoding='utf-8') == 'owned'\n"
        "    out = Path(os.environ['AIFLOW_TEMP_PROBE'])\n"
        "    out.write_text(json.dumps(str(root)), encoding='utf-8')\n",
        encoding="utf-8",
    )
    scratch = _mkdir_private(tmp_parent or (directory / "environment"))
    legacy = directory / "legacy-numbered"
    legacy.mkdir()
    report = directory / "observed.json"
    env = {k: os.environ[k] for k in ("PATH", "SystemRoot") if k in os.environ}
    py_paths = [str(SOURCE_ROOT)] if SOURCE_ROOT.is_dir() else []
    if existing_py := os.environ.get("PYTHONPATH"):
        py_paths.append(existing_py)
    if py_paths:
        env["PYTHONPATH"] = os.pathsep.join(py_paths)
    env.update(
        TEMP=str(scratch),
        TMP=str(scratch),
        TMPDIR=str(scratch),
        PYTEST_DEBUG_TEMPROOT=str(legacy),
        PYTEST_DISABLE_PLUGIN_AUTOLOAD="1",
        PYTHONDONTWRITEBYTECODE="1",
        PYTHONNOUSERSITE="1",
        AIFLOW_TEMP_PROBE=str(report),
    )
    if keep_temp:
        env["AIFLOW_KEEP_TEST_TEMP"] = "1"
    args = [
        sys.executable,
        "-m",
        "pytest",
        "-q",
        "-p",
        "no:cacheprovider",
        "-c",
        str(directory / "pytest.ini"),
        "--confcutdir",
        str(directory),
    ]
    if basetemp is not None:
        args.extend(["--basetemp", str(basetemp)])
    res = subprocess.run(
        [*args, str(directory / "test_probe.py")],
        cwd=directory,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
        timeout=30,
    )
    assert res.returncode == 0, (res.stdout, res.stderr)
    root = Path(json.loads(report.read_text(encoding="utf-8")))
    if basetemp is not None or keep_temp:
        assert (root / "owned.txt").read_text(encoding="utf-8") == "owned"
    else:
        assert not root.exists()
    return root


def _load_conftest_module(name: str = "isolated_project_conftest"):
    spec = importlib.util.spec_from_file_location(name, PROJECT_CONFTEST)
    assert spec and spec.loader
    conftest = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(conftest)
    return conftest


def test_temp_root_isolation_and_failure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    scratch = tmp_path / "environment"
    first, second = (
        _probe(tmp_path / "first", tmp_parent=scratch),
        _probe(tmp_path / "second", tmp_parent=scratch),
    )
    assert first != second
    for root, run in ((first, "first"), (second, "second")):
        assert (
            root.parent == scratch.resolve()
            and root.name.startswith("aiflow-pytest-")
            and len(root.name) < 40
            and not root.exists()
            and not list((tmp_path / run / "legacy-numbered").iterdir())
        )
    assert list(scratch.iterdir()) == []

    kept = _probe(tmp_path / "kept", tmp_parent=scratch, keep_temp=True)
    assert kept.is_dir() and kept.parent == scratch.resolve()
    assert test_support.remove_test_tree(scratch.resolve(), kept)
    assert list(scratch.iterdir()) == []

    chosen = tmp_path / "explicit-root"
    assert _probe(tmp_path / "run", basetemp=chosen) == chosen.resolve()
    assert (chosen / "owned.txt").is_file()
    assert not list((tmp_path / "run/environment").iterdir()) and not list(
        (tmp_path / "run/legacy-numbered").iterdir()
    )

    conftest = _load_conftest_module()
    calls: list[int] = []
    monkeypatch.setattr(
        conftest.tempfile,
        "mkdtemp",
        lambda **_k: (calls.append(1), (_ for _ in ()).throw(OSError("unavail")))[1],
    )
    cfg = SimpleNamespace(option=SimpleNamespace(basetemp=None))
    with pytest.raises(pytest.UsageError, match="Could not create an isolated test temporary root"):
        conftest.pytest_configure(cfg)
    assert len(calls) == 1 and cfg.option.basetemp is None


def test_stale_temp_sweep_respects_age_prefix_and_junctions(tmp_path: Path) -> None:
    conftest = _load_conftest_module("conftest_sweep_test")
    root = _mkdir_private(tmp_path / "temp-root")
    # Place virtual `now` 50h ahead so a freshly created Windows junction is >48h old without utime
    now = time.time() + (50 * 3600)
    old_ts = now - (49 * 3600)
    fresh_ts = now - (4 * 3600)

    def _age(path: Path, ts: float) -> None:
        os.utime(path, (ts, ts))

    # Stale owned directories (including read-only .git object) & sidecars -> removed
    stale_check = root / "aiflow-check-old00001"
    git_obj = stale_check / ".git" / "objects" / "aa" / "bb"
    git_obj.parent.mkdir(parents=True)
    git_obj.write_bytes(b"ro")
    git_obj.chmod(stat.S_IREAD)
    _age(stale_check, old_ts)

    stale_pytest = root / "aiflow-pytest-old00001"
    stale_pytest.mkdir()
    _age(stale_pytest, old_ts)

    stale_ir = root / "ir-0123456789ab"
    stale_ir.mkdir()
    _age(stale_ir, old_ts)

    stale_tpl = root / "aiflow-tpl-old00001"
    stale_tpl.mkdir()
    _age(stale_tpl, old_ts)

    stale_prepared = root / "ir-0123456789ab-prepared.json"
    stale_prepared.write_text("{}", encoding="utf-8")
    _age(stale_prepared, old_ts)

    stale_facts = root / "irabcd1234-facts.json"
    stale_facts.write_text("{}", encoding="utf-8")
    _age(stale_facts, old_ts)

    # Fresh (<48h) owned entries -> preserved
    fresh_check = root / "aiflow-check-fresh001"
    fresh_check.mkdir()
    _age(fresh_check, fresh_ts)
    fresh_sidecar = root / "ir-abcdef012345-prepared.json"
    fresh_sidecar.write_text("{}", encoding="utf-8")
    _age(fresh_sidecar, fresh_ts)

    # Explicitly skipped entry even if old -> preserved
    skipped = root / "aiflow-pytest-current1"
    skipped.mkdir()
    _age(skipped, old_ts)

    # Stale unrelated entries -> preserved
    opencode = root / "opencode"
    opencode.mkdir()
    _age(opencode, old_ts)
    generic_ir = root / "ir12345678"
    generic_ir.mkdir()
    _age(generic_ir, old_ts)
    bad_ir_hex = root / "ir-not-twelve-hex"
    bad_ir_hex.mkdir()
    _age(bad_ir_hex, old_ts)
    other_file = root / "unrelated-facts.json"
    other_file.write_text("{}", encoding="utf-8")
    _age(other_file, old_ts)

    # Stale junction/symlink with matching prefix -> skipped, external target intact
    external = tmp_path / "external-must-keep"
    external.mkdir()
    ext_file = external / "important.txt"
    ext_file.write_text("keep", encoding="utf-8")
    link_path = root / "aiflow-check-junc0001"
    if os.name == "nt":
        res = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(link_path), str(external)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        assert res.returncode == 0, res.stderr
    else:
        link_path.symlink_to(external, target_is_directory=True)
    # Age junction/link if supported; even with old mtime it must be skipped
    if os.name != "nt":
        os.utime(link_path, (old_ts, old_ts), follow_symlinks=False)

    conftest._sweep_stale_temp(root, max_age_seconds=48 * 3600, now=now, skip=skipped)

    for removed in (stale_check, stale_pytest, stale_ir, stale_tpl, stale_prepared, stale_facts):
        assert not removed.exists(), f"expected stale entry removed: {removed.name}"
    for preserved in (
        fresh_check,
        fresh_sidecar,
        skipped,
        opencode,
        generic_ir,
        bad_ir_hex,
        other_file,
    ):
        assert preserved.exists(), f"expected entry preserved: {preserved.name}"
    assert ext_file.read_text(encoding="utf-8") == "keep"
    if os.name == "nt" and link_path.exists():
        link_path.rmdir()


def test_owned_tempdir_and_ir_cleanup_registry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Isolate session-global registries so other test modules' cached seeds stay intact
    monkeypatch.setattr(test_support, "_OWNED_TEMPDIRS", [])
    # OwnedTempDir + cleanup_owned_tempdirs handles read-only + >260 char paths
    scratch = _mkdir_private(tmp_path / "owned-root")
    owned = OwnedTempDir(prefix="aiflow-tpl-", dir=scratch)
    ro_git = owned.path / ".git" / "objects" / "pack" / "p.pack"
    ro_git.parent.mkdir(parents=True)
    ro_git.write_bytes(b"pack")
    ro_git.chmod(stat.S_IREAD)
    deep = process_runner.win_long_path(owned.path)
    for i in range(10):
        deep = os.path.join(deep, f"nest_{i:02d}_" + "z" * 24)
    os.makedirs(deep, exist_ok=True)
    df = os.path.join(deep, "f.txt")
    with open(df, "wb") as handle:
        handle.write(b"z")
    os.chmod(df, stat.S_IREAD)
    cleanup_owned_tempdirs(force=True)
    assert not owned.path.exists()

    # Installed-mutation ir* registry removes directory + -prepared.json + -facts.json
    monkeypatch.syspath_prepend(str(PROJECT_CONFTEST.parent / "integration"))
    import test_installed_mutations as im

    monkeypatch.setattr(im, "_IR_CREATED", [])
    ir_root = _mkdir_private(tmp_path / "ir-parent")
    ir_dir = ir_root / "ir-0123456789ab"
    ir_ro = ir_dir / ".git" / "objects" / "00" / "11"
    ir_ro.parent.mkdir(parents=True)
    ir_ro.write_bytes(b"git")
    ir_ro.chmod(stat.S_IREAD)
    prep_json = ir_root / "ir-0123456789ab-prepared.json"
    facts_json = ir_root / "ir-0123456789ab-facts.json"
    prep_json.write_text("{}", encoding="utf-8")
    facts_json.write_text("{}", encoding="utf-8")
    with im._IR_LOCK:
        im._IR_CREATED.append(ir_dir)
    im._cleanup_ir_created()
    assert not ir_dir.exists() and not prep_json.exists() and not facts_json.exists()
    # Idempotent second call
    im._cleanup_ir_created()

    # Partial failure inside _clone_prepared_task still registers target for cleanup
    fake_seed = SimpleNamespace(
        engine=None, root=tmp_path / "missing-seed", prepared={"review": str(tmp_path / "no.json")}
    )
    fake_factory = SimpleNamespace(getbasetemp=lambda: ir_root / "aiflow-pytest-fake")
    with pytest.raises(OSError):
        im._clone_prepared_task(fake_seed, fake_factory)
    with im._IR_LOCK:
        assert len(im._IR_CREATED) == 1
        failed_target = im._IR_CREATED[0]
    failed_target.mkdir()
    (failed_target.parent / f"{failed_target.name}-facts.json").write_text("{}", encoding="utf-8")
    im._cleanup_ir_created()
    assert not failed_target.exists()
    assert not (failed_target.parent / f"{failed_target.name}-facts.json").exists()
