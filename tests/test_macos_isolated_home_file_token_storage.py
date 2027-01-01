"""Cross-surface regression tests for macOS isolated-home file token storage & auto-compact allowlist."""

from __future__ import annotations

import importlib
import importlib.util
import sys
import types
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PLUGIN_DIR = ROOT / "hermes-plugin" / "antigravity-acp"


def _load_plugin_package() -> str:
    name = "macos_iso_pkg"
    existing = sys.modules.get(name)
    if existing is not None and str(PLUGIN_DIR) in list(getattr(existing, "__path__", ())):
        return name
    pkg = types.ModuleType(name)
    pkg.__path__ = [str(PLUGIN_DIR)]
    pkg.__package__ = name
    sys.modules[name] = pkg
    return name


def _load_by_path(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


def test_macos_isolated_home_forces_file_token_storage_across_all_surfaces(
    monkeypatch, tmp_path: Path
) -> None:
    iso_dir = tmp_path / "isolated-home"
    iso_dir.mkdir()
    iso = str(iso_dir)
    pkg = _load_plugin_package()
    upstream = importlib.import_module(f"{pkg}.parked._upstream")
    transport = importlib.import_module(f"{pkg}.replay.acp_transport")
    login_mod = _load_by_path("_test_macos_login", PLUGIN_DIR / "login.py")
    usage_mod = _load_by_path("_test_macos_usage_fetch", PLUGIN_DIR / "parked" / "account_usage_fetch.py")
    mux_mod = _load_by_path("_test_macos_mux", ROOT / "scripts" / "acp_mux.py")

    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setenv("AGY_CLI_FORCE_FILE_TOKEN_STORAGE", "0")
    monkeypatch.setenv("AGY_CLI_AUTO_COMPACT_OVERRIDE", "800K")

    raw_iso = {
        "PATH": "/usr/bin:/bin",
        "HOME": "/tmp/host-home",
        "HERMES_ANTIGRAVITY_ACP_ISOLATED_HOME": iso,
        "AGY_CLI_FORCE_FILE_TOKEN_STORAGE": "0",
        "AGY_CLI_AUTO_COMPACT_OVERRIDE": "800K",
    }
    raw_no_iso = {
        "PATH": "/usr/bin:/bin",
        "HOME": "/tmp/host-home",
        "HERMES_ANTIGRAVITY_ACP_ISOLATED_HOME": "0",
        "AGY_CLI_AUTO_COMPACT_OVERRIDE": "800K",
    }

    # 1. Parked _upstream.build_subprocess_env
    monkeypatch.setattr(upstream, "hermes_runtime_present", lambda: False)
    monkeypatch.setattr(upstream, "apply_subprocess_home_env", lambda env: None)
    env_parked = upstream._build_subprocess_env(raw_iso)
    assert env_parked["AGY_CLI_FORCE_FILE_TOKEN_STORAGE"] == "1"
    assert env_parked["AGY_CLI_AUTO_COMPACT_OVERRIDE"] == "800K"
    env_parked_no_iso = upstream._build_subprocess_env(raw_no_iso)
    assert "AGY_CLI_FORCE_FILE_TOKEN_STORAGE" not in env_parked_no_iso
    assert env_parked_no_iso["AGY_CLI_AUTO_COMPACT_OVERRIDE"] == "800K"

    # 2. Replay acp_transport.build_subprocess_env
    monkeypatch.setattr(transport, "hermes_runtime_present", lambda: False)
    monkeypatch.setattr(transport, "apply_subprocess_home_env", lambda env: None)
    env_replay = transport.build_subprocess_env(raw_iso)
    assert env_replay["AGY_CLI_FORCE_FILE_TOKEN_STORAGE"] == "1"
    assert env_replay["AGY_CLI_AUTO_COMPACT_OVERRIDE"] == "800K"
    env_replay_no_iso = transport.build_subprocess_env(raw_no_iso)
    assert "AGY_CLI_FORCE_FILE_TOKEN_STORAGE" not in env_replay_no_iso
    assert env_replay_no_iso["AGY_CLI_AUTO_COMPACT_OVERRIDE"] == "800K"

    # 3. login._child_env
    env_login = login_mod._child_env(isolated_home=iso)
    assert env_login["AGY_CLI_FORCE_FILE_TOKEN_STORAGE"] == "1"
    env_login_no_iso = login_mod._child_env(isolated_home="")
    assert "AGY_CLI_FORCE_FILE_TOKEN_STORAGE" not in env_login_no_iso

    # 4. parked/account_usage_fetch._usage_child_env
    env_usage = usage_mod._child_env(
        iso, base={"PATH": "/usr/bin", "AGY_CLI_FORCE_FILE_TOKEN_STORAGE": "0"}
    )
    assert env_usage["AGY_CLI_FORCE_FILE_TOKEN_STORAGE"] == "1"

    # 5. scripts/acp_mux._pin_lane_home_env
    mux_env = {"PATH": "/usr/bin", "AGY_CLI_FORCE_FILE_TOKEN_STORAGE": "0"}
    mux_mod._pin_lane_home_env(mux_env, iso)
    assert mux_env["AGY_CLI_FORCE_FILE_TOKEN_STORAGE"] == "1"


def test_non_darwin_does_not_inject_macos_file_token_storage(monkeypatch, tmp_path: Path) -> None:
    iso_dir = tmp_path / "isolated-home"
    iso_dir.mkdir()
    iso = str(iso_dir)
    pkg = _load_plugin_package()
    upstream = importlib.import_module(f"{pkg}.parked._upstream")
    transport = importlib.import_module(f"{pkg}.replay.acp_transport")
    login_mod = _load_by_path("_test_linux_login", PLUGIN_DIR / "login.py")
    usage_mod = _load_by_path("_test_linux_usage_fetch", PLUGIN_DIR / "parked" / "account_usage_fetch.py")
    mux_mod = _load_by_path("_test_linux_mux", ROOT / "scripts" / "acp_mux.py")

    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.delenv("AGY_CLI_FORCE_FILE_TOKEN_STORAGE", raising=False)
    monkeypatch.setattr(upstream, "hermes_runtime_present", lambda: False)
    monkeypatch.setattr(upstream, "apply_subprocess_home_env", lambda env: None)
    monkeypatch.setattr(transport, "hermes_runtime_present", lambda: False)
    monkeypatch.setattr(transport, "apply_subprocess_home_env", lambda env: None)

    raw_iso = {"PATH": "/usr/bin:/bin", "HOME": "/tmp/host-home", "HERMES_ANTIGRAVITY_ACP_ISOLATED_HOME": iso}
    assert "AGY_CLI_FORCE_FILE_TOKEN_STORAGE" not in upstream._build_subprocess_env(raw_iso)
    assert "AGY_CLI_FORCE_FILE_TOKEN_STORAGE" not in transport.build_subprocess_env(raw_iso)
    assert "AGY_CLI_FORCE_FILE_TOKEN_STORAGE" not in login_mod._child_env(isolated_home=iso)
    assert "AGY_CLI_FORCE_FILE_TOKEN_STORAGE" not in usage_mod._child_env(iso, base={"PATH": "/usr/bin"})
    mux_env = {"PATH": "/usr/bin"}
    mux_mod._pin_lane_home_env(mux_env, iso)
    assert "AGY_CLI_FORCE_FILE_TOKEN_STORAGE" not in mux_env
