"""Exercise the test suite's temporary-root policy through real pytest runs."""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

PROJECT_CONFTEST = Path(__file__).resolve().parents[1] / "conftest.py"


def _probe(
    directory: Path, *, basetemp: Path | None = None, tmp_parent: Path | None = None
) -> Path:
    directory.mkdir()
    (directory / "conftest.py").write_bytes(PROJECT_CONFTEST.read_bytes())
    (directory / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    (directory / "test_probe.py").write_text(
        "import json, os\nfrom pathlib import Path\ndef test_observe(tmp_path_factory):\n"
        "    root = tmp_path_factory.getbasetemp()\n"
        "    (root / 'owned.txt').write_text('owned', encoding='utf-8')\n"
        "    out = Path(os.environ['AIFLOW_TEMP_PROBE'])\n"
        "    out.write_text(json.dumps(str(root)), encoding='utf-8')\n",
        encoding="utf-8",
    )
    scratch = tmp_parent or (directory / "environment")
    scratch.mkdir(exist_ok=True)
    legacy = directory / "legacy-numbered"
    legacy.mkdir()
    report = directory / "observed.json"
    env = {k: os.environ[k] for k in ("PATH", "SystemRoot") if k in os.environ}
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
    assert (root / "owned.txt").read_text(encoding="utf-8") == "owned"
    return root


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
            and not list((tmp_path / run / "legacy-numbered").iterdir())
        )

    chosen = tmp_path / "explicit-root"
    assert _probe(tmp_path / "run", basetemp=chosen) == chosen.resolve()
    assert not list((tmp_path / "run/environment").iterdir()) and not list(
        (tmp_path / "run/legacy-numbered").iterdir()
    )

    spec = importlib.util.spec_from_file_location("isolated_project_conftest", PROJECT_CONFTEST)
    assert spec and spec.loader
    conftest = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(conftest)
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
