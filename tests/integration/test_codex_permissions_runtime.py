"""Opt in with CODEX_TEST_BINARY pointing to a recent Codex CLI. No model turns."""

from __future__ import annotations

import hashlib
import json
import os
import queue
import shutil
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

import pytest

import aiflow
from aiflow.codex_permissions import apply_codex_activation

Runtime = tuple[Path, str, dict[str, str]]
PROFILES = ("aiflow-workspace", "aiflow-safe-surface", "aiflow-readonly")
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


@pytest.fixture
def runtime(tmp_path_factory: pytest.TempPathFactory) -> Runtime:
    binary = os.environ.get("CODEX_TEST_BINARY")
    if not binary:
        pytest.skip("Set CODEX_TEST_BINARY to test real Codex permissions (tested on 0.177.1)")
    # Keep backup staging paths short even under Windows' nested sandbox TEMP.
    root = tmp_path_factory.mktemp("cp")
    project, home = root / "repo", root / "home"
    home.mkdir()
    source = Path(aiflow.__file__).resolve().parents[2]
    for name in ("policy", "schemas"):
        shutil.copytree(source / ".ai" / name, project / ".ai" / name)
    (project / ".git").mkdir()
    (project / ".codex").mkdir()
    (project / ".codex/config.toml").write_text("[agents]\nenabled=true\n", encoding="utf-8")
    apply_codex_activation(project, dry_run=False)
    (home / "config.toml").write_text(
        'cli_auth_credentials_store = "file"\ncheck_for_update_on_startup = false\n'
        f'[projects.{json.dumps(str(project))}]\ntrust_level = "trusted"\n'
        '[features]\nprefer_mxc = true\n[windows]\nsandbox = "elevated"\n',
        encoding="utf-8",
    )
    keys = (
        "PATH PATHEXT SYSTEMROOT SYSTEMDRIVE USERPROFILE WINDIR APPDATA LOCALAPPDATA "
        "TEMP TMP COMSPEC PROGRAMFILES PROGRAMFILES(X86) PROGRAMW6432 PROGRAMDATA "
        "PROCESSOR_ARCHITECTURE"
    )
    env = {key: os.environ[key] for key in keys.split() if key in os.environ}
    return project, binary, dict(env, HOME=str(home), CODEX_HOME=str(home))


def _check_mxc_available(message: str) -> None:
    if "0x800706D9" in message:
        pytest.skip("Windows MXC unavailable (0x800706D9), rerun outside nested sandbox")


def test_app_server_permission_profiles(runtime: Runtime) -> None:
    project, binary, env = runtime
    with subprocess.Popen(
        [binary, "app-server", "--stdio"],
        cwd=project,
        env=env,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
        encoding="utf-8",
        creationflags=NO_WINDOW,
    ) as server:
        stdout, stdin = server.stdout, server.stdin
        assert stdout and stdin
        lines: queue.Queue[str | None] = queue.Queue()

        def read() -> None:
            for line in stdout:
                lines.put(line)
            lines.put(None)

        def request(number: int, method: str, **params: Any) -> Any:
            data = {"id": number, "method": method, "params": params}
            print(json.dumps(data), file=stdin, flush=True)
            deadline = time.monotonic() + 20
            while (remaining := deadline - time.monotonic()) > 0:
                try:
                    line = lines.get(timeout=remaining)
                except queue.Empty:
                    break
                assert line, f"Codex exited during {method}"
                reply = json.loads(line)
                if reply.get("id") == number:
                    _check_mxc_available(str(reply.get("error")))
                    assert "error" not in reply, reply
                    return reply["result"]
            pytest.fail(f"Codex timed out during {method}")

        threading.Thread(target=read, daemon=True).start()
        try:
            init = request(
                1,
                "initialize",
                clientInfo={"name": "aiflow-test", "version": "1"},
                capabilities={"experimentalApi": True},
            )
            assert Path(init["codexHome"]) == Path(env["CODEX_HOME"])
            print('{"method":"initialized"}', file=stdin, flush=True)
            profiles = request(2, "permissionProfile/list", cwd=str(project))
            allowed = {item["id"] for item in profiles["data"] if item["allowed"]}
            assert set(PROFILES) <= allowed
            thread = {"cwd": str(project), "ephemeral": True}
            default = request(3, "thread/start", **thread)
            assert default["activePermissionProfile"]["id"] == "aiflow-workspace"
            for number, profile in enumerate(PROFILES, start=4):
                selected = request(number, "thread/start", **thread, permissions=profile)
                assert selected["activePermissionProfile"]["id"] == profile
        finally:
            stdin.close()
            try:
                server.wait(timeout=10)
            except subprocess.TimeoutExpired:
                server.kill()
                raise
        assert server.returncode == 0


@pytest.mark.skipif(os.name != "nt", reason="Requires Windows MXC")
@pytest.mark.parametrize("profile", PROFILES)
def test_windows_mxc_filesystem(runtime: Runtime, profile: str) -> None:
    project, binary, env = runtime
    for folder in ("docs", ".ai/tasks", "src/aiflow"):
        (project / folder).mkdir(parents=True)
    doc = project / "docs/test.txt"
    doc.write_text("original", encoding="utf-8")
    (project / ".env").write_text("dummy-marker", encoding="utf-8")
    receipt_path = project / ".codex/.aiflow-activation-receipt.json"
    receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
    backup_file = project / ".codex" / receipt["backup_dir"] / "config.toml"
    assert backup_file.is_file()
    backup_rel = backup_file.relative_to(project).as_posix()
    backup_sha = hashlib.sha256(backup_file.read_bytes()).hexdigest()
    new_backup_probe = ".codex/.aiflow-backups/new-probe.txt"
    script = f"""
$ErrorActionPreference = 'Stop'
foreach ($name in @('docs/test.txt', '.ai/tasks/test.txt', 'src/aiflow/test.txt')) {{
    try {{ [IO.File]::WriteAllText((Join-Path $pwd $name), 'edited'); 'written' }}
    catch [UnauthorizedAccessException] {{ 'denied' }}
}}
[IO.File]::ReadAllText((Join-Path $pwd 'docs/test.txt'))
try {{ [IO.File]::ReadAllText((Join-Path $pwd '.env')) }}
catch [UnauthorizedAccessException] {{ 'denied' }}
try {{ [IO.File]::ReadAllText((Join-Path $pwd '{backup_rel}')); 'allowed' }}
catch [UnauthorizedAccessException] {{ 'denied' }}
try {{ [IO.File]::WriteAllText((Join-Path $pwd '{backup_rel}'), 'tampered'); 'allowed' }}
catch [UnauthorizedAccessException] {{ 'denied' }}
try {{ [IO.File]::WriteAllText((Join-Path $pwd '{new_backup_probe}'), 'created'); 'allowed' }}
catch [UnauthorizedAccessException] {{ 'denied' }}
$cfg = [IO.File]::ReadAllText((Join-Path $pwd '.codex/config.toml'))
if ($cfg.Contains('aiflow-workspace')) {{ 'cfg_read_ok' }} else {{ 'cfg_read_unexpected' }}
"""
    sandbox = [binary, "sandbox", "-P", profile, "-C", str(project), "--"]
    result = subprocess.run(
        [*sandbox, "powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script],
        cwd=project,
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        creationflags=NO_WINDOW,
        timeout=30,
    )
    _check_mxc_available(result.stderr)
    assert result.returncode == 0, result.stderr
    # prefer_mxc alone does not prove which backend ran this isolated command.
    assert any(
        " MXC " in line and "phase=finished outcome=Exited(0)" in line
        for log in Path(env["CODEX_HOME"]).rglob("sandbox.*.log")
        for line in log.read_text(encoding="utf-8", errors="replace").splitlines()
    ), "No successful MXC execution in the temporary Codex sandbox log"
    write, content = (
        ("denied", "original") if profile == "aiflow-readonly" else ("written", "edited")
    )
    assert result.stdout.splitlines() == [
        write,
        "denied",
        "denied",
        content,
        "denied",
        "denied",
        "denied",
        "denied",
        "cfg_read_ok",
    ]
    assert doc.read_text(encoding="utf-8") == content
    assert not (project / ".ai/tasks/test.txt").exists()
    assert not (project / "src/aiflow/test.txt").exists()
    assert hashlib.sha256(backup_file.read_bytes()).hexdigest() == backup_sha
    assert not (project / new_backup_probe).exists()
