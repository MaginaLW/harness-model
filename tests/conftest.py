"""Fixtures shared by aiflow command-line tests."""

from __future__ import annotations

import contextlib
import os
import re
import stat
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from pathlib import Path

import pytest

REPOSITORY_ROOT = Path(__file__).resolve().parents[1]
SOURCE_ROOT = REPOSITORY_ROOT / "src"
_OWNED_BASETEMP = pytest.StashKey[tuple[Path, Path, tuple[int, int]]]()
_STALE_AGE_SECONDS = 48 * 3600
_STALE_DIR_RE = re.compile(
    r"^(?:"
    r"aiflow-(?:check|pytest|tpl|base-tpl|model-seed|neg-mat-seed|neg-tx-seed-r\d+|ir)-.+"
    r"|(?:gate|verify)-cmd-seeds-.+"
    r"|ir-[0-9a-f]{12}"
    r")$"
)
_STALE_SIDECAR_RE = re.compile(
    r"^(?:aiflow-ir-.+|ir-[0-9a-f]{12}|ir[a-z0-9_]{8})-(?:prepared|facts)\.json$"
)


def _dir_identity(path: Path) -> tuple[int, int] | None:
    """Return verified real-directory (st_dev, st_ino) via lstat, or None."""
    from aiflow.process_runner import is_reparse_or_link, stat_identity, win_long_path

    try:
        st = os.lstat(win_long_path(path))
    except OSError:
        return None
    if not stat.S_ISDIR(st.st_mode) or is_reparse_or_link(st):
        return None
    return stat_identity(st)


def _remove_owned_temp_dir(
    parent: Path,
    path: Path,
    *,
    parent_identity: tuple[int, int] | None = None,
    expected_identity: tuple[int, int] | None = None,
    attempts: int = 3,
) -> bool:
    """Remove one verified real temp directory via process_runner.remove_owned_tree."""
    from aiflow.process_runner import remove_owned_tree

    p_id = parent_identity if parent_identity is not None else _dir_identity(parent)
    c_id = expected_identity if expected_identity is not None else _dir_identity(path)
    if p_id is None or c_id is None:
        return False
    return remove_owned_tree(
        parent,
        path,
        parent_identity=p_id,
        expected_identity=c_id,
        attempts=attempts,
    )


def _sweep_stale_temp(
    root: Path,
    *,
    max_age_seconds: float = _STALE_AGE_SECONDS,
    now: float | None = None,
    skip: Path | None = None,
) -> None:
    """Best-effort cleanup of stale aiflow temp leftovers older than max_age_seconds."""
    root_id = _dir_identity(root)
    if root_id is None:
        return
    cutoff = (time.time() if now is None else now) - max_age_seconds
    skip_resolved: Path | None = None
    if skip is not None:
        with contextlib.suppress(OSError):
            skip_resolved = skip.resolve()
    try:
        with os.scandir(root) as entries:
            for entry in entries:
                name = entry.name
                is_dir_match = _STALE_DIR_RE.match(name) is not None
                is_sidecar_match = not is_dir_match and _STALE_SIDECAR_RE.match(name) is not None
                if not is_dir_match and not is_sidecar_match:
                    continue
                try:
                    st = entry.stat(follow_symlinks=False)
                except OSError:
                    continue
                if (
                    st.st_mtime >= cutoff
                    or stat.S_ISLNK(st.st_mode)
                    or (getattr(st, "st_file_attributes", 0) & 0x400)
                ):
                    continue
                entry_path = root / name
                if skip_resolved is not None:
                    try:
                        if entry_path.resolve() == skip_resolved:
                            continue
                    except OSError:
                        continue
                if is_dir_match and stat.S_ISDIR(st.st_mode):
                    entry_id = _dir_identity(entry_path)
                    if entry_id is not None:
                        _remove_owned_temp_dir(
                            root,
                            entry_path,
                            parent_identity=root_id,
                            expected_identity=entry_id,
                            attempts=1,
                        )
                elif is_sidecar_match and stat.S_ISREG(st.st_mode):
                    with contextlib.suppress(OSError):
                        entry_path.unlink(missing_ok=True)
    except OSError:
        return


@pytest.hookimpl(tryfirst=True)
def pytest_configure(config: pytest.Config) -> None:
    """Keep each test invocation out of another invocation's numbered temp tree."""
    sys.dont_write_bytecode = True
    if config.option.basetemp is None:
        try:
            owned = Path(tempfile.mkdtemp(prefix="aiflow-pytest-")).resolve()
        except OSError as error:
            raise pytest.UsageError("Could not create an isolated test temporary root") from error
        config.option.basetemp = str(owned)
        if hasattr(config, "stash"):
            parent_id = _dir_identity(owned.parent)
            if parent_id is not None:
                config.stash[_OWNED_BASETEMP] = (owned.parent, owned, parent_id)
        if os.environ.get("AIFLOW_KEEP_TEST_TEMP") != "1" and not owned.parent.name.startswith(
            "aiflow-check-"
        ):
            _sweep_stale_temp(owned.parent, skip=owned)


@pytest.hookimpl(trylast=True)
def pytest_unconfigure(config: pytest.Config) -> None:
    """Remove conftest-owned temporary roots unless explicitly retained for debugging."""
    if os.environ.get("AIFLOW_KEEP_TEST_TEMP") == "1":
        return
    for mod_name in ("tests._support", "_support"):
        mod = sys.modules.get(mod_name)
        cleanup_fn = getattr(mod, "cleanup_owned_tempdirs", None)
        if callable(cleanup_fn):
            cleanup_fn()
    for mod_name in ("test_verify_command", "tests.integration.test_verify_command"):
        mod = sys.modules.get(mod_name)
        fallbacks = getattr(mod, "_FALLBACK_TEMPDIRS", None)
        if isinstance(fallbacks, list) and fallbacks:
            while fallbacks:
                td = fallbacks.pop()
                td_path = Path(td.name).resolve()
                _remove_owned_temp_dir(td_path.parent, td_path)
                with contextlib.suppress(OSError):
                    td.cleanup()
    owned_entry = config.stash.get(_OWNED_BASETEMP, None) if hasattr(config, "stash") else None
    if owned_entry is not None:
        parent, owned, parent_id = owned_entry
        # pytest.TempPathFactory.getbasetemp() recreates basetemp (rm_rf + mkdir),
        # so re-verify owned as a real non-link dir under the pinned parent identity.
        _remove_owned_temp_dir(parent, owned, parent_identity=parent_id)


@pytest.fixture
def tmp_path(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Keep nested task originals short within the unchanged owned test root."""
    return tmp_path_factory.mktemp("t")


@pytest.fixture
def run_aiflow() -> Callable[[str], subprocess.CompletedProcess[str]]:
    """Run the module with only the repository source tree on PYTHONPATH."""

    def run(*arguments: str) -> subprocess.CompletedProcess[str]:
        environment = os.environ.copy()
        environment.pop("PYTHONPATH", None)
        environment["PYTHONPATH"] = str(SOURCE_ROOT)
        return subprocess.run(
            [sys.executable, "-m", "aiflow", *arguments],
            cwd=REPOSITORY_ROOT,
            env=environment,
            capture_output=True,
            check=False,
            text=True,
            timeout=10,
        )

    return run
