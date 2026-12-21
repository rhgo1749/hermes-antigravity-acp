"""Issue #267: the unified CLI's in-place auto-updater must not run under
managed spawns, so a publisher-pinned binary cannot be overwritten.

Credential-free: every env builder is exercised with synthetic raw envs and
the archive-mismatch path with a local fake tarball/launcher fixture.
"""
from __future__ import annotations

import hashlib
import importlib
import importlib.util
import io
import sys
import tarfile
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
PLUGIN_DIR = ROOT / "hermes-plugin" / "antigravity-acp"
LOGIN_SCRIPT = PLUGIN_DIR / "login.py"
USAGE_SCRIPT = PLUGIN_DIR / "parked" / "account_usage_fetch.py"

VAR = "AGY_CLI_DISABLE_AUTO_UPDATE"


def _load_plugin_package():
    name = "issue267_pkg"
    existing = sys.modules.get(name)
    if existing is not None and str(PLUGIN_DIR) in list(getattr(existing, "__path__", ())):
        return name
    pkg = types.ModuleType(name)
    pkg.__path__ = [str(PLUGIN_DIR)]
    pkg.__package__ = name
    sys.modules[name] = pkg
    return name


def _load_by_path(module_name: str, path: Path):
    spec = importlib.util.spec_from_file_location(module_name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    spec.loader.exec_module(module)
    return module


def _targz(payload: bytes, member_name: str = "antigravity") -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as tf:
        info = tarfile.TarInfo(member_name)
        info.size = len(payload)
        tf.addfile(info, io.BytesIO(payload))
    return buffer.getvalue()


def test_build_subprocess_env_forces_auto_update_disable_over_parent_false():
    transport = importlib.import_module(f"{_load_plugin_package()}.replay.acp_transport")
    env = transport.build_subprocess_env(
        raw_env={"PATH": "/bin", "HOME": "/synthetic/home", VAR: "false"},
        build_hermes_env_fn=lambda: None,
    )
    assert env[VAR] == "true"
    # The security allowlist itself is unchanged: the value is injected at
    # assembly, not admitted from the parent environment.
    assert transport._is_acp_child_env_key(VAR) is False
    assert VAR not in transport._ACP_CHILD_ENV_ALLOW_EXACT


def test_parked_build_subprocess_env_forces_auto_update_disable_over_parent_false():
    upstream = importlib.import_module(f"{_load_plugin_package()}.parked._upstream")
    env = upstream._build_subprocess_env(
        raw_env={"PATH": "/bin", "HOME": "/synthetic/home", VAR: "false"}
    )
    assert env[VAR] == "true"
    assert upstream._is_acp_child_env_key(VAR) is False


def test_login_child_env_forces_auto_update_disable_over_parent_false(monkeypatch):
    login = _load_by_path("issue267_login", LOGIN_SCRIPT)
    monkeypatch.setenv(VAR, "false")
    monkeypatch.setenv("HOME", "/synthetic/home")
    env = login._child_env(isolated_home="/synthetic/home")
    assert env[VAR] == "true"
    assert VAR not in login._ENV_KEYS


def test_account_usage_child_env_forces_auto_update_disable_over_parent_false():
    usage = _load_by_path("issue267_account_usage_fetch", USAGE_SCRIPT)
    env = usage._child_env(
        "/synthetic/lane-home",
        base={"PATH": "/bin", VAR: "false", "ACP_MUX_PAR": "/synthetic/par"},
    )
    assert env[VAR] == "true"
    assert "ACP_MUX_PAR" not in env


def test_cli_login_command_refuses_overwritten_binary_with_recovery_hint(
    tmp_path, monkeypatch
):
    """A binary diverging from its retained archive must point at recovery.

    Mirrors the pre-fix tamper fixture: the archive digest is pinned, the
    installed binary bytes differ (as after an in-place self-update), so
    ``_verify_binary_against_archive`` fails and login must refuse with a
    hint to re-extract from the retained archive or re-run the installer.
    """
    login = _load_by_path("issue267_login_tamper", LOGIN_SCRIPT)
    content = b"#!/bin/sh\n# pinned fixture binary\n"
    archive = _targz(content)
    digest = hashlib.sha256(archive).hexdigest()
    version_dir = tmp_path / ".local" / "opt" / "antigravity-acp" / "9.9.9-cli"
    version_dir.mkdir(parents=True)
    (version_dir / "cli_linux_x64.tar.gz").write_bytes(archive)
    executable = version_dir / "antigravity"
    executable.write_bytes(b"#!/bin/sh\n# overwritten by a newer release\n")
    executable.chmod(0o755)
    registry = tmp_path / "cli_registry.py"
    registry.write_text(
        'VERSION = "9.9.9-test"\n'
        '_DISTRIBUTIONS = {}\n'
        'CLI_VERSION = "9.9.9-cli"\n'
        "_CLI_DISTRIBUTIONS = {\n"
        '    ("linux", "x86_64"): type("D", (), {'
        f'"executable": "antigravity", "sha256": "{digest}", '
        '"url": "https://fake.google.invalid/cli_linux_x64.tar.gz", '
        '"args": ("acp", "--process-per-session")'
        "})(),\n"
        "}\n",
        encoding="utf-8",
    )
    launcher = tmp_path / ".local" / "bin" / "antigravity-acp-cli"
    launcher.parent.mkdir(parents=True, exist_ok=True)
    bodies = sorted(
        login._managed_launcher_bodies(
            str(executable), ("acp", "--process-per-session")
        )
    )
    launcher.write_text(bodies[-1], encoding="utf-8")
    launcher.chmod(0o755)

    monkeypatch.setenv("HERMES_ANTIGRAVITY_ACP_REGISTRY", str(registry))
    monkeypatch.setattr(login.Path, "home", lambda: tmp_path)
    with pytest.raises(login.LoginError) as excinfo:
        login._resolve_cli_login_command()
    message = str(excinfo.value)
    assert "not managed" in message
    assert "re-extract" in message
    assert "retained publisher archive" in message
    assert "re-run the project installer" in message
