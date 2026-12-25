"""Unified launcher resolver contract (issues #272 / #273).

The resolver is the single source of truth for the paired ``(command,
args)`` every engine surface spawns. These tests pin the priority order,
the command/args pairing (an explicit command never inherits another
target's args), and the fresh-install shape: ``antigravity-acp-cli`` only,
no ``launch_config.json``, no ``antigravity-acp-official``.
"""

from __future__ import annotations

import importlib.util
import os
import sys
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
PLUGIN_DIR = ROOT / "hermes-plugin" / "antigravity-acp"
PARKED_DIR = PLUGIN_DIR / "parked"

_COMMAND_ENVS = ("HERMES_ANTIGRAVITY_ACP_MCP_COMMAND", "HERMES_ANTIGRAVITY_ACP_COMMAND")


@pytest.fixture(autouse=True)
def _clear_command_env(monkeypatch):
    for name in _COMMAND_ENVS:
        monkeypatch.delenv(name, raising=False)


def _load_launcher_module():
    spec = importlib.util.spec_from_file_location(
        "launcher_under_test", PARKED_DIR / "launcher.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _bootstrap_parked_package(monkeypatch, package_name: str) -> None:
    pkg = types.ModuleType(package_name)
    pkg.__file__ = str(PARKED_DIR / "__init__.py")
    pkg.__path__ = [str(PARKED_DIR)]
    pkg.__package__ = package_name
    monkeypatch.setitem(sys.modules, package_name, pkg)
    for name in [n for n in sys.modules if n.startswith(package_name + ".")]:
        monkeypatch.delitem(sys.modules, name, raising=False)


def _stub_providers(monkeypatch, registered: list | None = None) -> None:
    class StubProviderProfile:
        def __init__(self, **kwargs):
            self.__dict__.update(kwargs)

    providers = types.ModuleType("providers")
    providers.register_provider = (
        registered.append if registered is not None else lambda _p: None
    )
    providers.list_providers = lambda: []
    providers_base = types.ModuleType("providers.base")
    providers_base.ProviderProfile = StubProviderProfile
    monkeypatch.setitem(sys.modules, "providers", providers)
    monkeypatch.setitem(sys.modules, "providers.base", providers_base)


def _make_local_launcher(home: Path, stem: str) -> Path:
    name = stem + ".cmd" if os.name == "nt" else stem
    launcher = home / ".local" / "bin" / name
    launcher.parent.mkdir(parents=True, exist_ok=True)
    launcher.write_text("#!/bin/sh\n", encoding="utf-8")
    return launcher


# ---------------------------------------------------------------------------
# Resolver priority and pairing
# ---------------------------------------------------------------------------


def test_env_override_beats_stored_and_managed(monkeypatch, tmp_path) -> None:
    launcher_mod = _load_launcher_module()
    _make_local_launcher(tmp_path, "antigravity-acp-cli")
    monkeypatch.setenv("HERMES_ANTIGRAVITY_ACP_MCP_COMMAND", "/env/mcp-launcher")
    monkeypatch.setenv("HERMES_ANTIGRAVITY_ACP_COMMAND", "/env/shared-launcher")
    assert launcher_mod.resolve_launcher(
        home=tmp_path,
        which=lambda _n: None,
        stored_command="/stored/launcher",
        stored_args=["--stored"],
    ) == ("/env/mcp-launcher", [])

    monkeypatch.delenv("HERMES_ANTIGRAVITY_ACP_MCP_COMMAND")
    assert launcher_mod.resolve_launcher(
        home=tmp_path, which=lambda _n: None
    ) == ("/env/shared-launcher", [])


def test_stored_config_beats_managed_and_keeps_its_args(tmp_path) -> None:
    launcher_mod = _load_launcher_module()
    _make_local_launcher(tmp_path, "antigravity-acp-cli")
    assert launcher_mod.resolve_launcher(
        home=tmp_path,
        which=lambda _n: None,
        stored_command="/stored/launcher",
        stored_args=["--pin"],
    ) == ("/stored/launcher", ["--pin"])


def test_pinned_absolute_beats_managed_but_bare_pin_reresolves(tmp_path) -> None:
    launcher_mod = _load_launcher_module()
    cli = _make_local_launcher(tmp_path, "antigravity-acp-cli")
    assert launcher_mod.resolve_launcher(
        home=tmp_path,
        which=lambda _n: None,
        pinned_command="/pinned/launcher",
        pinned_args=["--pinned"],
    ) == ("/pinned/launcher", ["--pinned"])
    # A bare pinned name is a default, not a pin: re-resolve to the CLI.
    assert launcher_mod.resolve_launcher(
        home=tmp_path,
        which=lambda _n: None,
        pinned_command="antigravity-acp-official",
        pinned_args=["--stale"],
    ) == (str(cli), [])


def test_managed_cli_beats_official_on_user_bin_and_path(tmp_path) -> None:
    launcher_mod = _load_launcher_module()
    official = _make_local_launcher(tmp_path, "antigravity-acp-official")
    # CLI only on PATH, official only in ~/.local/bin: CLI still wins.
    assert launcher_mod.resolve_launcher(
        home=tmp_path,
        which=lambda name: "/usr/local/bin/antigravity-acp-cli"
        if name.startswith("antigravity-acp-cli")
        else None,
    ) == ("/usr/local/bin/antigravity-acp-cli", [])
    # Nothing on PATH: the official user-bin launcher is the fallback tier.
    assert launcher_mod.resolve_launcher(
        home=tmp_path, which=lambda _n: None
    ) == (str(official), [])
    # No managed launcher at all: bare default-runtime name, no args.
    empty = tmp_path / "empty-home"
    expected = "antigravity-acp-cli.cmd" if os.name == "nt" else "antigravity-acp-cli"
    assert launcher_mod.resolve_launcher(
        home=empty, which=lambda _n: None
    ) == (expected, [])


def test_construction_time_skips_env_override(tmp_path) -> None:
    launcher_mod = _load_launcher_module()
    cli = _make_local_launcher(tmp_path, "antigravity-acp-cli")
    import os as _os

    _os.environ["HERMES_ANTIGRAVITY_ACP_MCP_COMMAND"] = "/env/launcher"
    try:
        assert launcher_mod.resolve_launcher(
            home=tmp_path, which=lambda _n: None, env_override=False
        ) == (str(cli), [])
    finally:
        del _os.environ["HERMES_ANTIGRAVITY_ACP_MCP_COMMAND"]


# ---------------------------------------------------------------------------
# Parked client: explicit commands never inherit default args
# ---------------------------------------------------------------------------


@pytest.fixture()
def parked_client(monkeypatch, tmp_path):
    _stub_providers(monkeypatch)
    _bootstrap_parked_package(monkeypatch, "antigravity_acp_resolver_client")
    from antigravity_acp_resolver_client import client

    return client, tmp_path


def test_client_explicit_command_gets_no_default_args(parked_client, monkeypatch) -> None:
    client_mod, tmp_path = parked_client
    _make_local_launcher(tmp_path, "antigravity-acp-cli")
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))

    explicit = client_mod.AntigravityAcpMcpClient(command="/explicit/launcher")
    assert explicit._command == "/explicit/launcher"
    assert explicit._args == []

    acp_explicit = client_mod.AntigravityAcpMcpClient(
        acp_command="/explicit/acp", acp_args=["--kept"]
    )
    assert acp_explicit._command == "/explicit/acp"
    assert acp_explicit._args == ["--kept"]

    default = client_mod.AntigravityAcpMcpClient()
    assert default._command == str(tmp_path / ".local" / "bin" / "antigravity-acp-cli")
    assert default._args == []


def test_client_turn_env_override_replaces_command_and_args(
    parked_client, monkeypatch
) -> None:
    client_mod, _tmp_path = parked_client
    client = client_mod.AntigravityAcpMcpClient(
        command="/original/launcher", args=["--original"]
    )
    captured: dict = {}

    def fake_registry(command, args, **kwargs):
        captured["command"] = command
        captured["args"] = list(args)

        class FakeRegistry:
            def get(self, _key):
                return FakeConversation()

            def guest(self):  # pragma: no cover - not exercised
                raise AssertionError("guest path must not run")

        return FakeRegistry()

    class FakeConversation:
        stateless = False

        def run(self, *_args, **_kwargs):
            return {
                "tool_calls": [],
                "text": "ok",
                "reasoning": "",
                "finish_reason": "stop",
                "usage": None,
            }

    monkeypatch.setattr(
        client_mod, "_profile_raw_env", lambda: {"HERMES_ANTIGRAVITY_ACP_COMMAND": "/env/launcher"}
    )
    monkeypatch.setattr(
        client_mod,
        "_capture_turn_env",
        lambda *, command, args, raw_env: (raw_env, "", "", {}),
    )
    monkeypatch.setattr(client_mod, "_registry", fake_registry)
    monkeypatch.setattr(client_mod, "_conversation_affinity", lambda *_a: "key")

    client._create_chat_completion(model="fake-model-a", messages=[])
    assert captured == {"command": "/env/launcher", "args": []}


# ---------------------------------------------------------------------------
# install_acp.verify: the installed plugin's own resolution is checked
# ---------------------------------------------------------------------------


def _load_install_acp_module():
    spec = importlib.util.spec_from_file_location(
        "install_acp_launcher_test", ROOT / "scripts" / "install_acp.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_verify_checks_installed_plugin_launcher_resolution(
    monkeypatch, tmp_path
) -> None:
    module = _load_install_acp_module()
    user_home = tmp_path / "user-home"
    hermes_home = tmp_path / "hermes-home"
    bin_dir = user_home / ".local" / "bin"
    bin_dir.mkdir(parents=True)
    cli_launcher = bin_dir / "antigravity-acp-cli"
    cli_launcher.write_text("#!/bin/sh\n", encoding="utf-8")
    cli_launcher.chmod(0o755)
    hermes_home.mkdir(parents=True)
    module.provider_installer.install(
        module.provider_installer.SOURCE,
        hermes_home,
        apply=True,
        files=module.provider_installer.REQUIRED,
        all_profiles=False,
    )
    monkeypatch.setenv("HOME", str(user_home))
    monkeypatch.setenv("PATH", os.pathsep.join([str(bin_dir), "/usr/bin", "/bin"]))
    monkeypatch.setattr(
        module.official_installer,
        "verify",
        lambda *_a, **_k: {"launcher": str(cli_launcher)},
    )
    monkeypatch.setattr(module.provider_installer, "verify", lambda *_a, **_k: [])
    monkeypatch.setattr(
        module, "_provider_command", lambda *_a, **_k: str(cli_launcher)
    )

    class _OkResult:
        returncode = 0
        stdout = ""
        stderr = ""

    monkeypatch.setattr(module.subprocess, "run", lambda *_a, **_k: _OkResult())

    # cli-only, no launch_config.json: the plugin must resolve the cli.
    assert not (hermes_home / "plugins" / "model-providers" / "antigravity-acp" / "launch_config.json").exists()
    module.verify(hermes_home, tmp_path / "prefix", bin_dir, all_profiles=False)

    # Swap to an official-only install: the plugin now resolves a launcher
    # this runtime never installed, and verify must fail loudly (#272).
    cli_launcher.unlink()
    official = bin_dir / "antigravity-acp-official"
    official.write_text("#!/bin/sh\n", encoding="utf-8")
    official.chmod(0o755)
    monkeypatch.setattr(
        module.official_installer,
        "verify",
        lambda *_a, **_k: {"launcher": str(official)},
    )
    with pytest.raises(RuntimeError, match="installed plugin launcher verification failed"):
        module.verify(hermes_home, tmp_path / "prefix", bin_dir, all_profiles=False)


@pytest.fixture()
def parked_entry(monkeypatch):
    _stub_providers(monkeypatch)
    _bootstrap_parked_package(monkeypatch, "antigravity_acp_resolver_entry")
    from antigravity_acp_resolver_entry import _plugin_entry

    return _plugin_entry


def _bare_profile(module):
    return module.AntigravityAcpMcpProfile(
        name="antigravity-acp",
        aliases=(),
        display_name="Antigravity ACP",
        description="test",
        api_mode="chat_completions",
        env_vars=(),
        base_url="acp://antigravity",
        auth_type="external_process",
        supports_vision=True,
        process_command="antigravity-acp-official",
        process_args=("--stale-flag",),
    )


def test_profile_create_client_resolves_cli_only_install(
    parked_entry, monkeypatch, tmp_path
) -> None:
    cli = _make_local_launcher(tmp_path, "antigravity-acp-cli")
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    profile = _bare_profile(parked_entry)
    client = profile.create_client()
    assert client._command == str(cli)
    assert client._args == []


def test_profile_env_override_does_not_leak_profile_args(
    parked_entry, monkeypatch
) -> None:
    monkeypatch.setenv("HERMES_ANTIGRAVITY_ACP_MCP_COMMAND", "/env/launcher")
    profile = _bare_profile(parked_entry)
    client = profile.create_client()
    assert client._command == "/env/launcher"
    assert client._args == []


def test_profile_discover_models_resolves_cli_only_install(
    parked_entry, monkeypatch, tmp_path
) -> None:
    cli = _make_local_launcher(tmp_path, "antigravity-acp-cli")
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    captured: dict = {}

    class FakeConnection:
        def __init__(self, command, args, cwd, **kwargs):
            captured["command"] = command
            captured["args"] = list(args)
            self.cwd = cwd

        def start(self):
            pass

        def initialize(self, **_kwargs):
            pass

        def request(self, _method, _params, **_kwargs):
            return {
                "sessionId": "sid-1",
                "models": {"availableModels": [{"modelId": "fake-model-a", "name": "Fake A"}]},
            }

        def close_session(self, _sid):
            pass

        def close(self):
            pass

    import importlib

    acp_connection = importlib.import_module("antigravity_acp_resolver_entry.acp_connection")
    monkeypatch.setattr(acp_connection, "AcpConnection", FakeConnection)
    monkeypatch.setattr(parked_entry, "_profile_raw_env", lambda: {})
    monkeypatch.setattr(
        parked_entry,
        "_capture_turn_env",
        lambda *, command, args, raw_env: (raw_env, "", "", {}),
    )
    profile = _bare_profile(parked_entry)
    assert profile.discover_models() == [{"id": "fake-model-a", "label": "Fake A"}]
    assert captured == {"command": str(cli), "args": []}


def test_path_agy_fallback_precedence_and_log(tmp_path, caplog) -> None:
    import logging

    launcher_mod = _load_launcher_module()
    empty = tmp_path / "empty-home"
    managed_name = "antigravity-acp-official.cmd" if os.name == "nt" else "antigravity-acp-official"

    # 1. No managed launcher anywhere -> falls back to PATH `agy` with CLI args and logs it.
    with caplog.at_level(logging.INFO):
        resolved = launcher_mod.resolve_launcher(
            home=empty,
            which=lambda name: "/usr/bin/agy" if name == "agy" else None,
        )
    assert resolved == ("/usr/bin/agy", ["acp", "--process-per-session"])
    assert any("unmanaged PATH agy" in rec.getMessage() for rec in caplog.records)

    # 2. Managed launcher on PATH beats PATH `agy`.
    assert launcher_mod.resolve_launcher(
        home=empty,
        which=lambda name: f"/usr/local/bin/{name}" if name in (managed_name, "agy") else None,
    ) == (f"/usr/local/bin/{managed_name}", [])

    # 3. Managed launcher in ~/.local/bin beats PATH `agy`.
    local_official = _make_local_launcher(tmp_path, "antigravity-acp-official")
    assert launcher_mod.resolve_launcher(
        home=tmp_path,
        which=lambda name: "/usr/bin/agy" if name == "agy" else None,
    ) == (str(local_official), [])

    # 4. Env override, stored config, and absolute pin all beat PATH `agy`.
    assert launcher_mod.resolve_launcher(
        home=empty,
        source_env={"HERMES_ANTIGRAVITY_ACP_MCP_COMMAND": "/env/bin"},
        which=lambda name: "/usr/bin/agy" if name == "agy" else None,
    ) == ("/env/bin", [])
    assert launcher_mod.resolve_launcher(
        home=empty,
        stored_command="/stored/bin",
        stored_args=["--stored"],
        which=lambda name: "/usr/bin/agy" if name == "agy" else None,
    ) == ("/stored/bin", ["--stored"])
    assert launcher_mod.resolve_launcher(
        home=empty,
        pinned_command="/pinned/bin",
        pinned_args=["--pinned"],
        which=lambda name: "/usr/bin/agy" if name == "agy" else None,
    ) == ("/pinned/bin", ["--pinned"])


def test_profile_create_client_and_discover_use_path_agy_fallback(
    parked_entry, monkeypatch, tmp_path
) -> None:
    import importlib
    import shutil as _shutil

    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.setattr(
        _shutil, "which", lambda name: "/usr/bin/agy" if name == "agy" else None
    )

    profile = _bare_profile(parked_entry)
    client = profile.create_client()
    assert client._command == "/usr/bin/agy"
    assert client._args == ["acp", "--process-per-session"]

    captured: dict = {}

    class FakeConnection:
        def __init__(self, command, args, cwd, **kwargs):
            captured["command"] = command
            captured["args"] = list(args)
            self.cwd = cwd

        def start(self):
            pass

        def initialize(self, **_kwargs):
            pass

        def request(self, _method, _params, **_kwargs):
            return {
                "sessionId": "sid-agy",
                "models": {"availableModels": [{"modelId": "fake-model-a", "name": "Fake A"}]},
            }

        def close_session(self, _sid):
            pass

        def close(self):
            pass

    acp_connection = importlib.import_module("antigravity_acp_resolver_entry.acp_connection")
    monkeypatch.setattr(acp_connection, "AcpConnection", FakeConnection)
    monkeypatch.setattr(parked_entry, "_profile_raw_env", lambda: {})
    monkeypatch.setattr(
        parked_entry,
        "_capture_turn_env",
        lambda *, command, args, raw_env: (raw_env, "", "", {}),
    )
    assert profile.discover_models() == [{"id": "fake-model-a", "label": "Fake A"}]
    assert captured == {"command": "/usr/bin/agy", "args": ["acp", "--process-per-session"]}
