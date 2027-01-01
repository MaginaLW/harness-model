"""Fixtures shared by aiflow command-line tests."""

from __future__ import annotations

import atexit
import os
import stat
import subprocess
import sys
import tempfile
import warnings
from collections.abc import Callable
from pathlib import Path

import pytest

REPOSITORY_ROOT = Path(__file__).resolve().parents[1]
SOURCE_ROOT = REPOSITORY_ROOT / "src"


class _OwnedBaseTemp:
    __slots__ = ("parent", "path", "parent_identity", "expected_identity")

    def __init__(
        self,
        parent: Path,
        path: Path,
        parent_identity: tuple[int, int],
        expected_identity: tuple[int, int],
    ) -> None:
        self.parent = parent
        self.path = path
        self.parent_identity = parent_identity
        self.expected_identity = expected_identity


_OWNED_BASETEMP = pytest.StashKey[_OwnedBaseTemp]()
_PENDING_BASETEMP_RETRIES: list[_OwnedBaseTemp] = []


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


def _basetemp_still_owned(entry: _OwnedBaseTemp) -> bool:
    from aiflow.process_runner import verify_owned_child_dir

    checked = verify_owned_child_dir(
        entry.parent,
        entry.path,
        parent_identity=entry.parent_identity,
        expected_identity=entry.expected_identity,
    )
    return checked is not None and checked[0] != "absent"


def _remove_owned_basetemp(entry: _OwnedBaseTemp, *, attempts: int = 3) -> bool:
    from aiflow.process_runner import remove_owned_tree

    return remove_owned_tree(
        entry.parent,
        entry.path,
        parent_identity=entry.parent_identity,
        expected_identity=entry.expected_identity,
        attempts=attempts,
    )


def _retry_pending_basetemps() -> None:
    if os.environ.get("AIFLOW_KEEP_TEST_TEMP") == "1":
        return
    still_stuck: list[_OwnedBaseTemp] = []
    while _PENDING_BASETEMP_RETRIES:
        entry = _PENDING_BASETEMP_RETRIES.pop()
        if not _remove_owned_basetemp(entry) and _basetemp_still_owned(entry):
            still_stuck.append(entry)
    if still_stuck:
        _PENDING_BASETEMP_RETRIES.extend(reversed(still_stuck))
        paths = ", ".join(str(entry.path) for entry in still_stuck)
        warnings.warn(
            f"Owned pytest basetemp could not be removed: {paths}",
            ResourceWarning,
            stacklevel=2,
        )


atexit.register(_retry_pending_basetemps)


def _cleanup_verify_fallbacks(fallbacks: list[object]) -> None:
    """Guard locked test_verify_command fallbacks against link replacement without resolving."""
    from aiflow.process_runner import is_reparse_or_link, remove_owned_tree, win_long_path

    kept: list[object] = []
    while fallbacks:
        td = fallbacks.pop()
        raw_name = getattr(td, "name", None)
        if not isinstance(raw_name, (str, os.PathLike)):
            continue
        raw_path = Path(raw_name)
        try:
            st = os.lstat(win_long_path(raw_path))
        except FileNotFoundError:
            continue
        except OSError:
            kept.append(td)
            continue
        if is_reparse_or_link(st) or not stat.S_ISDIR(st.st_mode):
            # Never follow a replaced symlink/junction or touch its external target.
            continue
        parent_id = getattr(td, "parent_identity", None)
        expected_id = getattr(td, "expected_identity", None)
        if parent_id is not None and expected_id is not None:
            if not remove_owned_tree(
                raw_path.parent,
                raw_path,
                parent_identity=parent_id,
                expected_identity=expected_id,
            ):
                from aiflow.process_runner import verify_owned_child_dir

                checked = verify_owned_child_dir(
                    raw_path.parent,
                    raw_path,
                    parent_identity=parent_id,
                    expected_identity=expected_id,
                )
                if checked is not None and checked[0] != "absent":
                    kept.append(td)
        else:
            # No trusted creation-time identity on locked TemporaryDirectory: skip extra cleanup.
            kept.append(td)
    fallbacks.extend(reversed(kept))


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
            owned_id = _dir_identity(owned)
            if parent_id is not None and owned_id is not None:
                config.stash[_OWNED_BASETEMP] = _OwnedBaseTemp(
                    parent=owned.parent,
                    path=owned,
                    parent_identity=parent_id,
                    expected_identity=owned_id,
                )


@pytest.hookimpl(tryfirst=True)
def pytest_sessionstart(session: pytest.Session) -> None:
    """Track pytest's one-time getbasetemp() directory recreation with strict identity."""
    config = session.config
    owned_entry = config.stash.get(_OWNED_BASETEMP, None) if hasattr(config, "stash") else None
    factory = getattr(config, "_tmp_path_factory", None)
    if owned_entry is None or factory is None:
        return
    if getattr(factory, "_basetemp", None) is not None:
        return
    orig_getbasetemp = factory.getbasetemp

    def _tracked_getbasetemp() -> Path:
        was_uninitialized = getattr(factory, "_basetemp", None) is None
        if was_uninitialized and not _basetemp_still_owned(owned_entry):
            raise pytest.UsageError(
                f"Isolated test temporary root was modified before initialization: "
                f"{owned_entry.path}"
            )
        result = orig_getbasetemp()
        if was_uninitialized and result == owned_entry.path:
            recreated_id = _dir_identity(owned_entry.path)
            if recreated_id is not None:
                owned_entry.expected_identity = recreated_id
        return result

    factory.getbasetemp = _tracked_getbasetemp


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
    for mod_name in ("test_installed_mutations", "tests.integration.test_installed_mutations"):
        mod = sys.modules.get(mod_name)
        ir_cleanup = getattr(mod, "_cleanup_ir_created", None)
        if callable(ir_cleanup):
            ir_cleanup()
    for mod_name in ("test_verify_command", "tests.integration.test_verify_command"):
        mod = sys.modules.get(mod_name)
        fallbacks = getattr(mod, "_FALLBACK_TEMPDIRS", None)
        if isinstance(fallbacks, list) and fallbacks:
            _cleanup_verify_fallbacks(fallbacks)
    owned_entry = config.stash.get(_OWNED_BASETEMP, None) if hasattr(config, "stash") else None
    if owned_entry is not None:
        if not _remove_owned_basetemp(owned_entry) and _basetemp_still_owned(owned_entry):
            _PENDING_BASETEMP_RETRIES.append(owned_entry)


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
