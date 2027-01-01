"""Exercise the test suite's temporary-root policy through real pytest runs."""

from __future__ import annotations

import importlib.util
import json
import os
import stat
import subprocess
import sys
import tempfile
import time
import warnings
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID

import pytest

from aiflow import process_runner
from tests import _support as test_support
from tests._support import OwnedTempDir, cleanup_owned_tempdirs

PROJECT_CONFTEST = Path(__file__).resolve().parents[1] / "conftest.py"
SOURCE_ROOT = Path(__file__).resolve().parents[2] / "src"
REPO_ROOT = Path(__file__).resolve().parents[2]


def _mkdir_private(path: Path) -> Path:
    path.mkdir(mode=0o700, exist_ok=True)
    if os.name != "nt":
        os.chmod(path, 0o700)
    return path


def _make_dir_link(link_path: Path, target: Path) -> None:
    if os.name == "nt":
        res = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(link_path), str(target)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        assert res.returncode == 0, res.stderr
    else:
        link_path.symlink_to(target, target_is_directory=True)


def _remove_dir_link(link_path: Path) -> None:
    if os.name == "nt":
        if link_path.exists():
            link_path.rmdir()
    elif link_path.is_symlink():
        link_path.unlink()


def _probe(
    directory: Path,
    *,
    basetemp: Path | None = None,
    tmp_parent: Path | None = None,
    keep_temp: bool = False,
    test_body: str | None = None,
) -> Path:
    directory.mkdir()
    (directory / "conftest.py").write_bytes(PROJECT_CONFTEST.read_bytes())
    (directory / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    (directory / "test_probe.py").write_text(
        test_body
        or (
            "import json, os\nfrom pathlib import Path\ndef test_observe(tmp_path_factory):\n"
            "    root = tmp_path_factory.getbasetemp()\n"
            "    marker = root / 'owned.txt'\n"
            "    marker.write_text('owned', encoding='utf-8')\n"
            "    assert marker.read_text(encoding='utf-8') == 'owned'\n"
            "    out = Path(os.environ['AIFLOW_TEMP_PROBE'])\n"
            "    out.write_text(json.dumps(str(root)), encoding='utf-8')\n"
        ),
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
    if test_body is None:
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
    scratch = _mkdir_private(tmp_path / "environment")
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
    scratch_id = test_support._dir_identity(scratch.resolve())
    kept_id = test_support._dir_identity(kept)
    assert scratch_id is not None and kept_id is not None
    assert test_support.remove_test_tree(
        scratch.resolve(),
        kept,
        parent_identity=scratch_id,
        expected_identity=kept_id,
    )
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


def test_unowned_same_prefix_entries_and_links_are_preserved(tmp_path: Path) -> None:
    """Startup/teardown must never sweep unowned same-prefix dirs, sidecars, or links."""
    scratch = _mkdir_private(tmp_path / "shared-temp")
    old_ts = time.time() - (72 * 3600)

    def _age(path: Path) -> None:
        os.utime(path, (old_ts, old_ts))

    preserved_dirs = [
        scratch / "aiflow-check-notes",
        scratch / "aiflow-pytest-manual-backup",
        scratch / "aiflow-tpl-old00001",
        scratch / "ir-0123456789ab",
    ]
    for directory in preserved_dirs:
        directory.mkdir()
        (directory / "keep.txt").write_text("keep", encoding="utf-8")
        _age(directory)

    preserved_files = [
        scratch / "aiflow-ir-0123456789ab-prepared.json",
        scratch / "aiflow-ir-0123456789ab-facts.json",
        scratch / "ir-0123456789ab-prepared.json",
        scratch / "irabcd1234-facts.json",
    ]
    for file_path in preserved_files:
        file_path.write_text("{}", encoding="utf-8")
        _age(file_path)

    external = tmp_path / "external-must-keep"
    external.mkdir()
    ext_file = external / "important.txt"
    ext_file.write_text("keep", encoding="utf-8")
    link_path = scratch / "aiflow-check-junc0001"
    _make_dir_link(link_path, external)

    try:
        owned_root = _probe(tmp_path / "probe-run", tmp_parent=scratch)
        assert not owned_root.exists()
        for directory in preserved_dirs:
            assert (directory / "keep.txt").read_text(encoding="utf-8") == "keep"
        for file_path in preserved_files:
            assert file_path.is_file()
        assert ext_file.read_text(encoding="utf-8") == "keep"
    finally:
        _remove_dir_link(link_path)


def test_basetemp_replacement_and_verify_fallback_link_protection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Replaced basetemps (real dir or link) and replaced verify fallbacks must stay intact."""
    # (1) Real subprocess: replace basetemp after getbasetemp() with a new real directory
    scratch = _mkdir_private(tmp_path / "replace-after-init")
    replace_body = (
        "import json, os\n"
        "from pathlib import Path\n"
        "def test_replace_basetemp(tmp_path_factory):\n"
        "    root = tmp_path_factory.getbasetemp()\n"
        "    backup = root.parent / (root.name + '-moved')\n"
        "    os.rename(root, backup)\n"
        "    root.mkdir(mode=0o700)\n"
        "    (root / 'sentinel.txt').write_text('replacement', encoding='utf-8')\n"
        "    out = Path(os.environ['AIFLOW_TEMP_PROBE'])\n"
        "    out.write_text(json.dumps(str(root)), encoding='utf-8')\n"
    )
    replaced = _probe(tmp_path / "sub-replace", tmp_parent=scratch, test_body=replace_body)
    assert (replaced / "sentinel.txt").read_text(encoding="utf-8") == "replacement"
    moved = replaced.parent / f"{replaced.name}-moved"
    assert moved.is_dir()

    # (2) Uninitialized basetemp replaced with a different real dir before pytest_unconfigure
    conftest = _load_conftest_module("conftest_replace_uninit")
    uninit_parent = _mkdir_private(tmp_path / "uninit-parent")
    monkeypatch.setenv("TEMP", str(uninit_parent))
    monkeypatch.setenv("TMP", str(uninit_parent))
    monkeypatch.setenv("TMPDIR", str(uninit_parent))
    monkeypatch.delenv("AIFLOW_KEEP_TEST_TEMP", raising=False)
    monkeypatch.setattr(conftest.tempfile, "tempdir", str(uninit_parent))

    stash: dict[object, object] = {}

    class _FakeStash:
        def __setitem__(self, key: object, value: object) -> None:
            stash[key] = value

        def get(self, key: object, default: object = None) -> object:
            return stash.get(key, default)

    cfg = SimpleNamespace(option=SimpleNamespace(basetemp=None), stash=_FakeStash())
    conftest.pytest_configure(cfg)
    created = Path(cfg.option.basetemp)
    assert created.is_dir()
    created_old = created.parent / f"{created.name}-old"
    os.rename(created, created_old)
    created.mkdir(mode=0o700)
    (created / "fresh.txt").write_text("do-not-delete", encoding="utf-8")
    conftest.pytest_unconfigure(cfg)
    assert (created / "fresh.txt").read_text(encoding="utf-8") == "do-not-delete"
    assert created_old.is_dir()

    # (3) Locked test_verify_command._FALLBACK_TEMPDIRS link replacement protection
    external = _mkdir_private(tmp_path / "verify-external-target")
    ext_marker = external / "safe.txt"
    ext_marker.write_text("intact", encoding="utf-8")
    fallback_parent = _mkdir_private(tmp_path / "verify-fallback-parent")
    fallback_td = tempfile.TemporaryDirectory(
        prefix="verify-cmd-seeds-", dir=fallback_parent, ignore_cleanup_errors=True
    )
    fallback_path = Path(fallback_td.name)
    fallback_path.rmdir()
    _make_dir_link(fallback_path, external)

    unverified_real_td = tempfile.TemporaryDirectory(
        prefix="verify-cmd-seeds-", dir=fallback_parent, ignore_cleanup_errors=True
    )
    unverified_real_marker = Path(unverified_real_td.name) / "kept.txt"
    unverified_real_marker.write_text("real", encoding="utf-8")

    fake_verify_mod = SimpleNamespace(_FALLBACK_TEMPDIRS=[fallback_td, unverified_real_td])
    monkeypatch.setitem(sys.modules, "test_verify_command", fake_verify_mod)
    try:
        empty_cfg = SimpleNamespace(option=SimpleNamespace(basetemp=None), stash=_FakeStash())
        stash.clear()
        conftest.pytest_unconfigure(empty_cfg)
        assert ext_marker.read_text(encoding="utf-8") == "intact"
        assert fallback_td not in fake_verify_mod._FALLBACK_TEMPDIRS
        # Plain TemporaryDirectory without creation-time identity is skipped (not claimed)
        assert unverified_real_td in fake_verify_mod._FALLBACK_TEMPDIRS
        assert unverified_real_marker.read_text(encoding="utf-8") == "real"
    finally:
        _remove_dir_link(fallback_path)
        unverified_real_td.cleanup()


def test_owned_tempdir_retry_cache_invalidation_and_keep_flag(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Isolate session-global registry so other modules' cached seeds stay intact
    monkeypatch.setattr(test_support, "_OWNED_TEMPDIRS", [])

    # (1) OwnedTempDir handles read-only .git objects + >260 char paths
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
    assert cleanup_owned_tempdirs(force=True) is True
    assert not owned.path.exists()

    # (2) First cleanup failure retains still-owned entry; retry deletes it cleanly
    retry_dir = OwnedTempDir(prefix="aiflow-retry-", dir=scratch)
    real_remove = test_support.remove_test_tree
    attempts = [0]

    def _fail_once(*args, **kwargs):
        attempts[0] += 1
        if attempts[0] == 1:
            return False
        return real_remove(*args, **kwargs)

    monkeypatch.setattr(test_support, "remove_test_tree", _fail_once)
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        assert cleanup_owned_tempdirs(force=True, warn_remaining=True) is False
    assert any(issubclass(w.category, ResourceWarning) for w in caught)
    assert retry_dir.path.is_dir()
    assert len(test_support._OWNED_TEMPDIRS) == 1
    assert cleanup_owned_tempdirs(force=True) is True
    assert not retry_dir.path.exists()
    assert test_support._OWNED_TEMPDIRS == []

    # (3) Replaced OwnedTempDir is neither deleted nor retained
    tampered = OwnedTempDir(prefix="aiflow-tamper-", dir=scratch)
    tampered_old = tampered.path.parent / f"{tampered.path.name}-old"
    os.rename(tampered.path, tampered_old)
    tampered.path.mkdir(mode=0o700)
    (tampered.path / "other.txt").write_text("other", encoding="utf-8")
    assert cleanup_owned_tempdirs(force=True) is True
    assert (tampered.path / "other.txt").read_text(encoding="utf-8") == "other"
    assert tampered_old.is_dir()
    assert test_support._OWNED_TEMPDIRS == []

    # (4) Real subprocess exit with AIFLOW_KEEP_TEST_TEMP=1 preserves all automatic cleanup targets
    keep_root = _mkdir_private(tmp_path / "keep-all-root")
    keep_report = tmp_path / "keep-report.json"
    keep_script = (
        "import json, os\n"
        "from pathlib import Path\n"
        "from tests._support import OwnedTempDir\n"
        "import tests.integration.test_gate_command as gc\n"
        "import tests.integration.test_installed_mutations as im\n"
        "root = Path(os.environ['KEEP_ROOT'])\n"
        "owned = OwnedTempDir(prefix='aiflow-tpl-', dir=root)\n"
        "gate_td = OwnedTempDir(prefix='gate-cmd-seeds-', dir=root)\n"
        "gc._GATE_FALLBACK_TEMPDIRS.append(gate_td)\n"
        "if not gc._GATE_ATEXIT:\n"
        "    import atexit; atexit.register(gc._cleanup_fallback); gc._GATE_ATEXIT = True\n"
        "ir_dir = root / 'ir-abcdef012345'\n"
        "ir_dir.mkdir(mode=0o700)\n"
        "sc = root / 'ir-abcdef012345-prepared.json'\n"
        "sc.write_text('{}', encoding='utf-8')\n"
        "rec = im._OwnedIrRecord(\n"
        "    parent=root.resolve(),\n"
        "    target=ir_dir.resolve(),\n"
        "    parent_identity=im._dir_identity(root.resolve()),\n"
        "    target_identity=im._dir_identity(ir_dir.resolve()),\n"
        "    sidecars=[(sc.resolve(), im._file_identity(sc.resolve()))],\n"
        ")\n"
        "with im._IR_LOCK:\n"
        "    im._IR_CREATED.append(rec)\n"
        "Path(os.environ['KEEP_REPORT']).write_text(\n"
        "    json.dumps({'owned': str(owned.path), 'gate': str(gate_td.path),\n"
        "                'ir': str(ir_dir), 'sidecar': str(sc)}), encoding='utf-8')\n"
    )
    sub_env = {k: os.environ[k] for k in ("PATH", "SystemRoot") if k in os.environ}
    sub_env.update(
        PYTHONPATH=os.pathsep.join(
            [str(REPO_ROOT), str(SOURCE_ROOT), str(REPO_ROOT / "tests" / "integration")]
        ),
        TEMP=str(keep_root),
        TMP=str(keep_root),
        TMPDIR=str(keep_root),
        AIFLOW_KEEP_TEST_TEMP="1",
        KEEP_ROOT=str(keep_root),
        KEEP_REPORT=str(keep_report),
        PYTHONDONTWRITEBYTECODE="1",
        PYTHONNOUSERSITE="1",
    )
    keep_res = subprocess.run(
        [sys.executable, "-c", keep_script],
        cwd=REPO_ROOT,
        env=sub_env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
        timeout=30,
    )
    assert keep_res.returncode == 0, (keep_res.stdout, keep_res.stderr)
    kept_paths = json.loads(keep_report.read_text(encoding="utf-8"))
    for key in ("owned", "gate", "ir"):
        assert Path(kept_paths[key]).is_dir(), f"expected retained dir for {key}"
    assert Path(kept_paths["sidecar"]).is_file()

    # (5) Two consecutive pytest.main() sessions in the same interpreter refresh cleared caches
    two_sessions_root = _mkdir_private(tmp_path / "two-sessions")
    two_sessions_temp = _mkdir_private(tmp_path / "two-sessions-temp")
    (two_sessions_root / "conftest.py").write_bytes(PROJECT_CONFTEST.read_bytes())
    (two_sessions_root / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    (two_sessions_root / "test_cached_seed.py").write_text(
        "from pathlib import Path\n"
        "from tests.e2e.scenario_support import create_test_repo\n"
        "def test_seed_copy(tmp_path: Path) -> None:\n"
        "    repo = create_test_repo(tmp_path / 'repo')\n"
        "    assert (repo / 'tracked.txt').read_text(encoding='utf-8') == 'initial\\n'\n",
        encoding="utf-8",
    )
    two_script = (
        "import sys, pytest\n"
        "from pathlib import Path\n"
        "from tests.e2e import scenario_support\n"
        "root = Path(sys.argv[1])\n"
        "args = ['-q', '-p', 'no:cacheprovider', '-c', str(root / 'pytest.ini'),\n"
        "        '--confcutdir', str(root), str(root / 'test_cached_seed.py')]\n"
        "assert pytest.main(args) == 0\n"
        "assert scenario_support._BASE_TEMPLATE == []\n"
        "assert pytest.main(args) == 0\n"
        "assert scenario_support._BASE_TEMPLATE == []\n"
    )
    two_env = {k: os.environ[k] for k in ("PATH", "SystemRoot") if k in os.environ}
    two_env.update(
        PYTHONPATH=os.pathsep.join([str(REPO_ROOT), str(SOURCE_ROOT)]),
        TEMP=str(two_sessions_temp),
        TMP=str(two_sessions_temp),
        TMPDIR=str(two_sessions_temp),
        PYTEST_DISABLE_PLUGIN_AUTOLOAD="1",
        PYTHONDONTWRITEBYTECODE="1",
        PYTHONNOUSERSITE="1",
    )
    two_res = subprocess.run(
        [sys.executable, "-c", two_script, str(two_sessions_root)],
        cwd=REPO_ROOT,
        env=two_env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
        timeout=60,
    )
    assert two_res.returncode == 0, (two_res.stdout, two_res.stderr)
    assert list(two_sessions_temp.iterdir()) == []


def test_ir_cleanup_ownership_partial_copy_and_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.syspath_prepend(str(PROJECT_CONFTEST.parent / "integration"))
    import test_installed_mutations as im

    monkeypatch.setattr(im, "_IR_CREATED", [])
    ir_root = _mkdir_private(tmp_path / "ir-parent").resolve()
    parent_id = test_support._dir_identity(ir_root)
    assert parent_id is not None

    # (1) Owned IR dir + owned sidecars removed; unowned sidecar preserved
    ir_dir = ir_root / "ir-0123456789ab"
    ir_ro = ir_dir / ".git" / "objects" / "00" / "11"
    ir_ro.parent.mkdir(parents=True)
    ir_ro.write_bytes(b"git")
    ir_ro.chmod(stat.S_IREAD)
    dir_id = test_support._dir_identity(ir_dir)
    assert dir_id is not None
    prep_json = ir_root / "ir-0123456789ab-prepared.json"
    facts_json = ir_root / "ir-0123456789ab-facts.json"
    prep_json.write_text("{}", encoding="utf-8")
    facts_json.write_text("{}", encoding="utf-8")
    prep_id = im._file_identity(prep_json)
    assert prep_id is not None
    # Only prep_json is recorded as owned; facts_json is unowned and must be preserved
    rec = im._OwnedIrRecord(
        parent=ir_root,
        target=ir_dir,
        parent_identity=parent_id,
        target_identity=dir_id,
        sidecars=[(prep_json, prep_id)],
    )
    with im._IR_LOCK:
        im._IR_CREATED.append(rec)
    assert im._cleanup_ir_created(force=True) is True
    assert not ir_dir.exists() and not prep_json.exists()
    assert facts_json.is_file()
    assert im._cleanup_ir_created(force=True) is True

    # (2) Missing seed fails before creating or registering target -> later dir/sidecar preserved
    fake_factory = SimpleNamespace(getbasetemp=lambda: ir_root / "aiflow-pytest-fake")
    fixed_uuid = UUID("11111111-2222-3333-4444-555555555555")
    monkeypatch.setattr(im, "uuid4", lambda: fixed_uuid)
    missing_seed = SimpleNamespace(
        engine=None, root=tmp_path / "missing-seed", prepared={"review": str(tmp_path / "no.json")}
    )
    with pytest.raises(FileNotFoundError):
        im._clone_prepared_task(missing_seed, fake_factory)
    assert im._IR_CREATED == []
    later_unowned = ir_root / f"ir-{fixed_uuid.hex[:12]}"
    later_unowned.mkdir(mode=0o700)
    (later_unowned / "mine.txt").write_text("keep", encoding="utf-8")
    assert im._cleanup_ir_created(force=True) is True
    assert (later_unowned / "mine.txt").read_text(encoding="utf-8") == "keep"

    # (3) Pre-existing target collision raises FileExistsError and preserves existing dir
    valid_seed_dir = _mkdir_private(tmp_path / "valid-seed")
    (valid_seed_dir / "a.txt").write_text("seed", encoding="utf-8")
    valid_seed = SimpleNamespace(
        engine=None, root=valid_seed_dir, prepared={"review": str(tmp_path / "no.json")}
    )
    with pytest.raises(FileExistsError):
        im._clone_prepared_task(valid_seed, fake_factory)
    assert im._IR_CREATED == []
    assert (later_unowned / "mine.txt").read_text(encoding="utf-8") == "keep"

    # (4) Partial mid-copy failure after exclusive mkdir cleans up created partial target
    partial_uuid = UUID("aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee")
    monkeypatch.setattr(im, "uuid4", lambda: partial_uuid)

    def _partial_copytree(_src: Path, dst: Path, **_kw) -> Path:
        (Path(dst) / "partial.txt").write_text("half", encoding="utf-8")
        raise OSError("mid-copy disk error")

    monkeypatch.setattr(im.shutil, "copytree", _partial_copytree)
    with pytest.raises(OSError, match="mid-copy disk error"):
        im._clone_prepared_task(valid_seed, fake_factory)
    assert len(im._IR_CREATED) == 1
    partial_target = im._IR_CREATED[0].target
    assert (partial_target / "partial.txt").is_file()

    # (5) First cleanup failure retains still-owned IR record; retry removes it cleanly
    real_remove = im.remove_test_tree
    ir_calls = [0]

    def _fail_ir_once(*args, **kwargs):
        ir_calls[0] += 1
        if ir_calls[0] == 1:
            return False
        return real_remove(*args, **kwargs)

    monkeypatch.setattr(im, "remove_test_tree", _fail_ir_once)
    assert im._cleanup_ir_created(force=True) is False
    assert partial_target.is_dir() and len(im._IR_CREATED) == 1
    assert im._cleanup_ir_created(force=True) is True
    assert not partial_target.exists() and im._IR_CREATED == []
