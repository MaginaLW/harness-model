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
    if os.name != "nt":
        os.utime(link_path, (old_ts, old_ts), follow_symlinks=False)
    before_link_st = os.lstat(process_runner.win_long_path(link_path))
    assert process_runner.is_reparse_or_link(before_link_st)

    try:
        owned_root = _probe(tmp_path / "probe-run", tmp_parent=scratch)
        assert not owned_root.exists()
        for directory in preserved_dirs:
            assert (directory / "keep.txt").read_text(encoding="utf-8") == "keep"
        for file_path in preserved_files:
            assert file_path.is_file()
        after_link_st = os.lstat(process_runner.win_long_path(link_path))
        assert process_runner.is_reparse_or_link(after_link_st)
        assert process_runner.stat_identity(after_link_st) == process_runner.stat_identity(
            before_link_st
        )
        assert ext_file.read_text(encoding="utf-8") == "keep"
    finally:
        _remove_dir_link(link_path)


def test_basetemp_replacement_and_verify_fallback_link_protection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Replaced basetemps (pre/post init) and replaced verify fallbacks must stay intact."""
    # Track an outer-session OwnedTempDir + env flag to confirm this test never perturbs outer state
    outer_parent = _mkdir_private(tmp_path / "outer-session-parent")
    outer_sentinel = OwnedTempDir(prefix="aiflow-outer-", dir=outer_parent)
    (outer_sentinel.path / "outer.txt").write_text("outer-alive", encoding="utf-8")
    outer_keep_before = os.environ.get("AIFLOW_KEEP_TEST_TEMP")
    try:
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

        # (2) Replace basetemp BEFORE first getbasetemp() -> fails closed without rm_rf
        pre_init_dir = tmp_path / "sub-replace-pre-init"
        pre_init_dir.mkdir()
        (pre_init_dir / "conftest.py").write_bytes(PROJECT_CONFTEST.read_bytes())
        (pre_init_dir / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
        (pre_init_dir / "test_pre_init.py").write_text(
            "import json, os, pytest\n"
            "from pathlib import Path\n"
            "def test_fail_closed_before_getbasetemp(request):\n"
            "    cfg = request.config\n"
            "    target = Path(cfg.option.basetemp)\n"
            "    backup = target.parent / (target.name + '-orig')\n"
            "    os.rename(target, backup)\n"
            "    target.mkdir(mode=0o700)\n"
            "    (target / 'keep-me.txt').write_text('must-survive', encoding='utf-8')\n"
            "    out = Path(os.environ['PRE_INIT_REPORT'])\n"
            "    out.write_text(json.dumps(str(target)), encoding='utf-8')\n"
            "    with pytest.raises(pytest.UsageError, match='modified'):\n"
            "        cfg._tmp_path_factory.getbasetemp()\n"
            "    assert cfg._tmp_path_factory._basetemp is None\n",
            encoding="utf-8",
        )
        pre_scratch = _mkdir_private(tmp_path / "replace-before-init")
        pre_report = pre_init_dir / "pre-init.json"
        pre_env = {k: os.environ[k] for k in ("PATH", "SystemRoot") if k in os.environ}
        pre_env.update(
            PYTHONPATH=str(SOURCE_ROOT),
            TEMP=str(pre_scratch),
            TMP=str(pre_scratch),
            TMPDIR=str(pre_scratch),
            PYTEST_DISABLE_PLUGIN_AUTOLOAD="1",
            PYTHONDONTWRITEBYTECODE="1",
            PYTHONNOUSERSITE="1",
            PRE_INIT_REPORT=str(pre_report),
        )
        pre_res = subprocess.run(
            [
                sys.executable,
                "-m",
                "pytest",
                "-q",
                "-p",
                "no:cacheprovider",
                "-c",
                str(pre_init_dir / "pytest.ini"),
                "--confcutdir",
                str(pre_init_dir),
                str(pre_init_dir / "test_pre_init.py"),
            ],
            cwd=pre_init_dir,
            env=pre_env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
            timeout=30,
        )
        assert pre_res.returncode == 0, (pre_res.stdout, pre_res.stderr)
        pre_target = Path(json.loads(pre_report.read_text(encoding="utf-8")))
        assert (pre_target / "keep-me.txt").read_text(encoding="utf-8") == "must-survive"

        # (2b) Real subprocess: verify (i) mid-init race refuses mktemp() and leaves `tcurrent`
        # + dead symlink intact, (ii) replacement AFTER conftest.pytest_sessionfinish but BEFORE
        # pytest's native sessionfinish still preserves dead symlinks (unconditional unbind), and
        # (iii) replacement attempted during mktemp() itself is blocked (NTFS pin) or isolated
        # (POSIX dir_fd + UsageError) without touching `tcurrent`.
        race_init_dir = tmp_path / "sub-replace-mid-init"
        race_init_dir.mkdir()
        (race_init_dir / "conftest.py").write_bytes(PROJECT_CONFTEST.read_bytes())
        (race_init_dir / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
        (race_init_dir / "test_mid_init.py").write_text(
            "import json, os, sys, pytest\n"
            "from pathlib import Path\n"
            "from aiflow import process_runner\n"
            "def _find_conftest():\n"
            "    return next(\n"
            "        m for m in sys.modules.values()\n"
            "        if getattr(m, '__file__', '') and Path(m.__file__).resolve() == "
            "(Path(__file__).parent / 'conftest.py').resolve()\n"
            "    )\n"
            "def test_mktemp_pin_and_sessionfinish_unbind(request):\n"
            "    cfg = request.config\n"
            "    target = Path(cfg.option.basetemp)\n"
            "    conftest_mod = _find_conftest()\n"
            "    # (A) Prove mktemp() protects against replacement after final pre-check\n"
            "    mktemp_rename_blocked = False\n"
            "    if os.name == 'nt':\n"
            "        orig_v = process_runner.verify_owned_child_dir\n"
            "        probed = [False]\n"
            "        def _probe_nt_mktemp(*a, **kw):\n"
            "            res = orig_v(*a, **kw)\n"
            "            if not probed[0] and kw.get('pin') is not None:\n"
            "                probed[0] = True\n"
            "                try:\n"
            "                    os.rename(target, target.parent / (target.name + '-nt-race'))\n"
            "                except PermissionError:\n"
            "                    nonlocal mktemp_rename_blocked\n"
            "                    mktemp_rename_blocked = True\n"
            "            return res\n"
            "        process_runner.verify_owned_child_dir = _probe_nt_mktemp\n"
            "        try:\n"
            "            created = cfg._tmp_path_factory.mktemp('t')\n"
            "            assert created.is_dir() and created.parent == target\n"
            "        finally:\n"
            "            process_runner.verify_owned_child_dir = orig_v\n"
            "        assert mktemp_rename_blocked is True\n"
            "    else:\n"
            "        # On POSIX, simulate replacement after root_pin opens, before dir_fd mkdir\n"
            "        orig_posix_mk = conftest_mod._posix_mktemp_in_fd\n"
            "        def _race_posix_mk(root_fd, root_path, basename, *, numbered):\n"
            "            backup = root_path.parent / (root_path.name + '-px-orig')\n"
            "            os.rename(root_path, backup)\n"
            "            root_path.mkdir(mode=0o700)\n"
            "            (root_path / 'tcurrent').write_text('px-keep', encoding='utf-8')\n"
            "            return orig_posix_mk(root_fd, root_path, basename, numbered=numbered)\n"
            "        conftest_mod._posix_mktemp_in_fd = _race_posix_mk\n"
            "        try:\n"
            "            with pytest.raises(pytest.UsageError, match='modified'):\n"
            "                cfg._tmp_path_factory.mktemp('t')\n"
            "        finally:\n"
            "            conftest_mod._posix_mktemp_in_fd = orig_posix_mk\n"
            "        assert (target / 'tcurrent').read_text(encoding='utf-8') == 'px-keep'\n"
            "        assert not any(p.name.startswith('t0') for p in target.iterdir())\n"
            "        # Restore original owned dir for sessionfinish replacement check below\n"
            "        os.rename(target, target.parent / (target.name + '-px-rep'))\n"
            "        os.rename(target.parent / (target.name + '-px-orig'), target)\n"
            "        assert cfg._tmp_path_factory.getbasetemp() == target\n"
            "    # (B) Replace basetemp after conftest sessionfinish, before native cleanup\n"
            "    dead_link_created = [False]\n"
            "    class _PostUnbindReplacer:\n"
            "        @pytest.hookimpl(trylast=False)\n"
            "        def pytest_sessionfinish(self, session):\n"
            "            assert session.config._tmp_path_factory._basetemp is None\n"
            "            os.rename(target, target.parent / (target.name + '-sf-orig'))\n"
            "            target.mkdir(mode=0o700)\n"
            "            (target / 'raced.txt').write_text('raced-safe', encoding='utf-8')\n"
            "            (target / 'tcurrent').write_text('keep-tcurrent', encoding='utf-8')\n"
            "            try:\n"
            "                (target / 'dead-link').symlink_to(target / 'nonexistent-target')\n"
            "                dead_link_created[0] = True\n"
            "            except OSError:\n"
            "                dead_link_created[0] = False\n"
            "            out = Path(os.environ['MID_INIT_REPORT'])\n"
            "            out.write_text(\n"
            "                json.dumps({\n"
            "                    'target': str(target),\n"
            "                    'dead_link_created': dead_link_created[0],\n"
            "                }),\n"
            "                encoding='utf-8',\n"
            "            )\n"
            "    cfg.pluginmanager.register(_PostUnbindReplacer())\n",
            encoding="utf-8",
        )
        mid_scratch = _mkdir_private(tmp_path / "replace-mid-init")
        mid_report = race_init_dir / "mid-init.json"
        mid_env = {
            **pre_env,
            "TEMP": str(mid_scratch),
            "TMP": str(mid_scratch),
            "TMPDIR": str(mid_scratch),
            "MID_INIT_REPORT": str(mid_report),
        }
        mid_res = subprocess.run(
            [
                sys.executable,
                "-m",
                "pytest",
                "-q",
                "-p",
                "no:cacheprovider",
                "-c",
                str(race_init_dir / "pytest.ini"),
                "--confcutdir",
                str(race_init_dir),
                str(race_init_dir / "test_mid_init.py"),
            ],
            cwd=race_init_dir,
            env=mid_env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
            timeout=30,
        )
        assert mid_res.returncode == 0, (mid_res.stdout, mid_res.stderr)
        mid_payload = json.loads(mid_report.read_text(encoding="utf-8"))
        mid_target = Path(mid_payload["target"])
        assert (mid_target / "raced.txt").read_text(encoding="utf-8") == "raced-safe"
        assert (mid_target / "tcurrent").read_text(encoding="utf-8") == "keep-tcurrent"
        if os.name != "nt":
            assert mid_payload["dead_link_created"] is True
        if mid_payload["dead_link_created"]:
            assert (mid_target / "dead-link").is_symlink()
            (mid_target / "dead-link").unlink()

        # (3) Isolated subprocess: uninitialized basetemp replacement + verify fallback link guard
        uninit_parent = _mkdir_private(tmp_path / "uninit-parent")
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

        iso_script = (
            "import importlib.util, os, sys\n"
            "from pathlib import Path\n"
            "from types import SimpleNamespace\n"
            "conftest_path, uninit_parent, fb_link, fb_real = sys.argv[1:5]\n"
            "spec = importlib.util.spec_from_file_location('iso_conftest', conftest_path)\n"
            "mod = importlib.util.module_from_spec(spec)\n"
            "spec.loader.exec_module(mod)\n"
            "stash = {}\n"
            "class _S:\n"
            "    def __setitem__(self, k, v): stash[k] = v\n"
            "    def get(self, k, d=None): return stash.get(k, d)\n"
            "cfg = SimpleNamespace(option=SimpleNamespace(basetemp=None), stash=_S())\n"
            "mod.pytest_configure(cfg)\n"
            "created = Path(cfg.option.basetemp)\n"
            "created_old = created.parent / (created.name + '-old')\n"
            "os.rename(created, created_old)\n"
            "created.mkdir(mode=0o700)\n"
            "(created / 'fresh.txt').write_text('do-not-delete', encoding='utf-8')\n"
            "mod.pytest_unconfigure(cfg)\n"
            "assert (created / 'fresh.txt').read_text(encoding='utf-8') == 'do-not-delete'\n"
            "assert created_old.is_dir()\n"
            "td_link = SimpleNamespace(name=fb_link)\n"
            "td_real = SimpleNamespace(name=fb_real)\n"
            "fake_verify = SimpleNamespace(_FALLBACK_TEMPDIRS=[td_link, td_real])\n"
            "sys.modules['test_verify_command'] = fake_verify\n"
            "stash.clear()\n"
            "empty_cfg = SimpleNamespace(option=SimpleNamespace(basetemp=None), stash=_S())\n"
            "mod.pytest_unconfigure(empty_cfg)\n"
            "assert td_link not in fake_verify._FALLBACK_TEMPDIRS\n"
            "assert td_real in fake_verify._FALLBACK_TEMPDIRS\n"
        )
        iso_env = {k: os.environ[k] for k in ("PATH", "SystemRoot") if k in os.environ}
        iso_env.update(
            PYTHONPATH=str(SOURCE_ROOT),
            TEMP=str(uninit_parent),
            TMP=str(uninit_parent),
            TMPDIR=str(uninit_parent),
            PYTHONDONTWRITEBYTECODE="1",
            PYTHONNOUSERSITE="1",
        )
        try:
            iso_res = subprocess.run(
                [
                    sys.executable,
                    "-c",
                    iso_script,
                    str(PROJECT_CONFTEST),
                    str(uninit_parent),
                    str(fallback_path),
                    str(unverified_real_td.name),
                ],
                cwd=REPO_ROOT,
                env=iso_env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=False,
                timeout=30,
            )
            assert iso_res.returncode == 0, (iso_res.stdout, iso_res.stderr)
            assert ext_marker.read_text(encoding="utf-8") == "intact"
            assert unverified_real_marker.read_text(encoding="utf-8") == "real"
        finally:
            _remove_dir_link(fallback_path)
            unverified_real_td.cleanup()

        # Verify outer session registry and AIFLOW_KEEP_TEST_TEMP were completely untouched
        assert (outer_sentinel.path / "outer.txt").read_text(encoding="utf-8") == "outer-alive"
        assert outer_sentinel._entry in test_support._OWNED_TEMPDIRS
        assert os.environ.get("AIFLOW_KEEP_TEST_TEMP") == outer_keep_before
    finally:
        outer_sentinel.cleanup(force=True)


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

    # (6) _prepare_task rejects pre-existing sidecar and never claims externally replaced files
    monkeypatch.undo()
    monkeypatch.syspath_prepend(str(PROJECT_CONFTEST.parent / "integration"))
    monkeypatch.setattr(im, "_IR_CREATED", [])
    pre_ir = ir_root / "ir-preexist01"
    pre_facts = ir_root / "ir-preexist01-facts.json"
    pre_facts.write_text('{"external": true}', encoding="utf-8")
    monkeypatch.setattr(
        im.tempfile,
        "mkdtemp",
        lambda prefix="", dir=None: (pre_ir.mkdir(mode=0o700), str(pre_ir))[1],
    )
    fake_engine = SimpleNamespace(
        git=ir_root, run=lambda *_a, **_k: (_ for _ in ()).throw(AssertionError())
    )
    with pytest.raises(FileExistsError):
        im._prepare_task(fake_engine, fake_factory)
    assert im._cleanup_ir_created(force=True) is True
    assert not pre_ir.exists()
    assert pre_facts.read_text(encoding="utf-8") == '{"external": true}'

    # External file replacing an owned sidecar during failed engine.run is preserved on cleanup
    ext_ir = ir_root / "ir-extfail001"
    monkeypatch.setattr(
        im.tempfile,
        "mkdtemp",
        lambda prefix="", dir=None: (ext_ir.mkdir(mode=0o700), str(ext_ir))[1],
    )
    ext_prepared = ir_root / "ir-extfail001-prepared.json"

    def _failing_engine_run(*_a, **_k):
        old_p = ir_root / "ir-extfail001-prepared-moved.json"
        os.rename(ext_prepared, old_p)
        ext_prepared.write_text('{"foreign": true}', encoding="utf-8")
        raise RuntimeError("prepare failed")

    with pytest.raises(RuntimeError, match="prepare failed"):
        im._prepare_task(SimpleNamespace(git=ir_root, run=_failing_engine_run), fake_factory)
    assert im._cleanup_ir_created(force=True) is True
    assert not ext_ir.exists()
    assert ext_prepared.read_text(encoding="utf-8") == '{"foreign": true}'
    assert not (ir_root / "ir-extfail001-facts.json").exists()

    # (7) _clone_prepared_task records sidecar fd identity before write; write failure cleans up
    write_fail_uuid = UUID("bbbbbbbb-cccc-dddd-eeee-ffffffffffff")
    monkeypatch.setattr(im, "uuid4", lambda: write_fail_uuid)
    seed_rev = tmp_path / "seed-prepared.json"
    seed_rev.write_text('{"ok": true}', encoding="utf-8")
    seed_with_rev = SimpleNamespace(
        engine=None, root=valid_seed_dir, prepared={"review": str(seed_rev)}
    )
    real_fdopen = im.os.fdopen

    class _FailingWriter:
        def __init__(self, real_handle):
            self._handle = real_handle

        def __enter__(self):
            return self

        def write(self, data: bytes) -> int:
            self._handle.write(data[:2])
            raise OSError("disk full on sidecar write")

        def __exit__(self, *_exc):
            self._handle.close()

    with monkeypatch.context() as mp:
        mp.setattr(
            im.os,
            "fdopen",
            lambda fd, mode, closefd=True: _FailingWriter(real_fdopen(fd, mode, closefd=closefd)),
        )
        with pytest.raises(OSError, match="disk full on sidecar write"):
            im._clone_prepared_task(seed_with_rev, fake_factory)
    partial_sidecar = ir_root / f"ir-{write_fail_uuid.hex[:12]}-prepared.json"
    partial_clone_dir = ir_root / f"ir-{write_fail_uuid.hex[:12]}"
    assert partial_sidecar.is_file() and partial_clone_dir.is_dir()
    assert im._cleanup_ir_created(force=True) is True
    assert not partial_sidecar.exists() and not partial_clone_dir.exists()

    # (8) os.fdopen constructor failure still closes raw fd exactly once and cleans up sidecar;
    # scope os.open/close/fdopen patches inside monkeypatch.context() so POSIX dir_fd cleanup works
    fdopen_fail_uuid = UUID("cccccccc-dddd-eeee-ffff-000000000000")
    monkeypatch.setattr(im, "uuid4", lambda: fdopen_fail_uuid)
    opened_fds: list[int] = []
    closed_fds: list[int] = []
    real_open = im.os.open
    real_close = im.os.close

    def _track_open(path, flags, mode=0o777, *, dir_fd=None):
        fd = real_open(path, flags, mode, dir_fd=dir_fd)
        opened_fds.append(fd)
        return fd

    def _track_close(fd):
        closed_fds.append(fd)
        return real_close(fd)

    with monkeypatch.context() as mp:
        mp.setattr(im.os, "open", _track_open)
        mp.setattr(im.os, "close", _track_close)
        mp.setattr(
            im.os,
            "fdopen",
            lambda *_a, **_k: (_ for _ in ()).throw(OSError("fdopen failed")),
        )
        with pytest.raises(OSError, match="fdopen failed"):
            im._clone_prepared_task(seed_with_rev, fake_factory)
    assert len(opened_fds) == 1 and closed_fds == opened_fds
    fdopen_sidecar = ir_root / f"ir-{fdopen_fail_uuid.hex[:12]}-prepared.json"
    fdopen_clone_dir = ir_root / f"ir-{fdopen_fail_uuid.hex[:12]}"
    assert fdopen_sidecar.is_file() and fdopen_clone_dir.is_dir()
    assert im._cleanup_ir_created(force=True) is True
    assert not fdopen_sidecar.exists() and not fdopen_clone_dir.exists()


def test_basetemp_cleans_internal_readonly_hardlinks_but_preserves_external(
    tmp_path: Path,
) -> None:
    """Strictly internal git-clone hardlinks are cleaned; external hardlinks stay read-only."""
    # (1) Strictly internal read-only hardlinks (like local `git clone` .git/objects) are removed
    scratch_internal = _mkdir_private(tmp_path / "internal-hl-scratch")
    internal_body = (
        "import json, os, stat\n"
        "from pathlib import Path\n"
        "def test_internal_ro_hardlinks(tmp_path_factory):\n"
        "    root = tmp_path_factory.getbasetemp()\n"
        "    a = root / 'repo-a' / '.git' / 'objects' / '01' / 'abc'\n"
        "    b = root / 'repo-b' / '.git' / 'objects' / '01' / 'abc'\n"
        "    a.parent.mkdir(parents=True)\n"
        "    b.parent.mkdir(parents=True)\n"
        "    a.write_bytes(b'git-obj')\n"
        "    os.link(a, b)\n"
        "    a.chmod(stat.S_IREAD)\n"
        "    assert a.lstat().st_nlink == 2\n"
        "    out = Path(os.environ['AIFLOW_TEMP_PROBE'])\n"
        "    out.write_text(json.dumps(str(root)), encoding='utf-8')\n"
    )
    internal_root = _probe(
        tmp_path / "run-internal-hl", tmp_parent=scratch_internal, test_body=internal_body
    )
    assert not internal_root.exists()
    assert list(scratch_internal.iterdir()) == []

    # (2) External read-only hardlink on Windows must NOT have its READONLY attribute cleared
    if os.name == "nt":
        scratch_ext = _mkdir_private(tmp_path / "external-hl-scratch")
        external_dir = _mkdir_private(tmp_path / "external-hl-target")
        ext_file = external_dir / "immutable.txt"
        ext_file.write_bytes(b"outside")
        ext_file.chmod(stat.S_IREAD)
        ext_body = (
            "import json, os\n"
            "from pathlib import Path\n"
            "def test_external_ro_hardlink(tmp_path_factory):\n"
            "    root = tmp_path_factory.getbasetemp()\n"
            f"    os.link({str(ext_file)!r}, str(root / 'linked.txt'))\n"
            "    out = Path(os.environ['AIFLOW_TEMP_PROBE'])\n"
            "    out.write_text(json.dumps(str(root)), encoding='utf-8')\n"
        )
        ext_root = _probe(tmp_path / "run-ext-hl", tmp_parent=scratch_ext, test_body=ext_body)
        try:
            ext_st = os.lstat(process_runner.win_long_path(ext_file))
            assert bool(getattr(ext_st, "st_file_attributes", 0) & 0x1)
            assert ext_file.read_bytes() == b"outside"
        finally:
            ext_file.chmod(stat.S_IWRITE | stat.S_IREAD)
            if ext_root.exists():
                p_id = test_support._dir_identity(scratch_ext.resolve())
                c_id = test_support._dir_identity(ext_root)
                if p_id is not None and c_id is not None:
                    test_support.remove_test_tree(
                        scratch_ext.resolve(),
                        ext_root,
                        parent_identity=p_id,
                        expected_identity=c_id,
                    )

        # (3) Link moved out of basetemp AFTER scan must skip unlock and keep moved file READONLY
        conftest = _load_conftest_module("conftest_hl_race")
        race_parent = _mkdir_private(tmp_path / "hl-race-parent").resolve()
        race_root = _mkdir_private(race_parent / "aiflow-pytest-hlrace01")
        moved_outside = _mkdir_private(tmp_path / "hl-moved-outside")
        link_a = race_root / "sub-a" / "obj"
        link_b = race_root / "sub-b" / "obj"
        link_a.parent.mkdir(mode=0o700)
        link_b.parent.mkdir(mode=0o700)
        link_a.write_bytes(b"race-obj")
        os.link(link_a, link_b)
        link_a.chmod(stat.S_IREAD)
        moved_target = moved_outside / "escaped.obj"
        real_scandir = conftest.os.scandir
        moved_done = [False]

        def _scandir_then_move(path):
            ctx = real_scandir(path)
            if not moved_done[0] and os.path.normcase(str(path)).endswith("sub-b"):
                moved_done[0] = True

                class _MovingScandir:
                    def __enter__(self):
                        return ctx.__enter__()

                    def __exit__(self, *exc):
                        res = ctx.__exit__(*exc)
                        os.rename(link_b, moved_target)
                        return res

                return _MovingScandir()
            return ctx

        race_entry = conftest._OwnedBaseTemp(
            race_parent,
            race_root,
            conftest._dir_identity(race_parent),
            conftest._dir_identity(race_root),
        )
        old_scandir = conftest.os.scandir
        conftest.os.scandir = _scandir_then_move
        try:
            assert conftest._unlock_internal_readonly_hardlinks_windows(race_entry) is False
            assert moved_done[0] is True
            escaped_st = os.lstat(process_runner.win_long_path(moved_target))
            assert bool(getattr(escaped_st, "st_file_attributes", 0) & 0x1)
            assert moved_target.read_bytes() == b"race-obj"
        finally:
            conftest.os.scandir = old_scandir
            if moved_target.exists():
                moved_target.chmod(stat.S_IWRITE | stat.S_IREAD)
            if link_a.exists():
                link_a.chmod(stat.S_IWRITE | stat.S_IREAD)

        # (4) Once Phase 2 opens all ancestor & link handles (FILE_LIST_DIRECTORY/FILE_READ_DATA
        # without FILE_SHARE_DELETE), NTFS itself blocks renaming either a link or its parent dir.
        pin_parent = _mkdir_private(tmp_path / "hl-pin-parent").resolve()
        pin_root = _mkdir_private(pin_parent / "aiflow-pytest-hlpin001")
        pin_outside = _mkdir_private(tmp_path / "hl-pin-outside")
        pin_a = pin_root / "dir-a" / "obj"
        pin_b = pin_root / "dir-b" / "obj"
        pin_a.parent.mkdir(mode=0o700)
        pin_b.parent.mkdir(mode=0o700)
        pin_a.write_bytes(b"pinned-obj")
        os.link(pin_a, pin_b)
        pin_a.chmod(stat.S_IREAD)

        rename_results: list[tuple[str, bool]] = []
        orig_win_id = process_runner.win_handle_identity
        pin_calls = [0]

        def _probe_rename_while_pinned(handle: int):
            pin_calls[0] += 1
            # On the final handle identity check (all ancestor dirs + all link handles open),
            # prove NTFS rejects renaming both pin_b and pin_b.parent.
            res = orig_win_id(handle)
            if pin_calls[0] == 5:
                for label, src, dst in (
                    ("link", pin_b, pin_outside / "stolen-link"),
                    ("parent", pin_b.parent, pin_outside / "stolen-dir"),
                ):
                    blocked = False
                    try:
                        os.rename(src, dst)
                    except PermissionError:
                        blocked = True
                    rename_results.append((label, blocked))
            return res

        pin_entry = conftest._OwnedBaseTemp(
            pin_parent,
            pin_root,
            conftest._dir_identity(pin_parent),
            conftest._dir_identity(pin_root),
        )
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(process_runner, "win_handle_identity", _probe_rename_while_pinned)
            assert conftest._unlock_internal_readonly_hardlinks_windows(pin_entry) is True
        assert rename_results == [("link", True), ("parent", True)]
        assert pin_b.is_file() and not (pin_outside / "stolen-link").exists()
        assert not bool(
            getattr(os.lstat(process_runner.win_long_path(pin_a)), "st_file_attributes", 0) & 0x1
        )
