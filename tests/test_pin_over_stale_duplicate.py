"""Pin-over-stale-duplicate guard and preflight regression tests (issue #214).

Covers the shared ``_is_stale_duplicate_command`` predicate, both engines'
``create_client()`` enforcement matrix (stale same-basename duplicate path,
bare basename, same-realpath symlink alias, distinct-basename custom wrapper),
and the credential-free ``install_acp.stale_launcher_report`` preflight with
its status/verify wiring.  Everything runs against temporary directories —
no host paths, no credentials, no network, no spawns.
"""

from __future__ import annotations

import importlib.util
import json
import sys
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
PLUGIN_DIR = ROOT / "hermes-plugin" / "antigravity-acp"
PARKED_DIR = PLUGIN_DIR / "parked"


def _stub_providers(monkeypatch, registered: list | None = None) -> None:
    class StubProviderProfile:
        def __init__(self, **kwargs):
            self.__dict__.update(kwargs)

    providers = types.ModuleType("providers")
    providers.register_provider = (registered.append if registered is not None else lambda _p: None)
    providers.list_providers = lambda: []
    providers_base = types.ModuleType("providers.base")
    providers_base.ProviderProfile = StubProviderProfile
    monkeypatch.setitem(sys.modules, "providers", providers)
    monkeypatch.setitem(sys.modules, "providers.base", providers_base)


def _bootstrap_parked_package(monkeypatch) -> None:
    """Package alias for the parked directory (distinct from design_c's name)."""
    pkg = types.ModuleType("antigravity_acp_stale_dup_parked")
    pkg.__file__ = str(PARKED_DIR / "__init__.py")
    pkg.__path__ = [str(PARKED_DIR)]
    pkg.__package__ = "antigravity_acp_stale_dup_parked"
    monkeypatch.setitem(sys.modules, "antigravity_acp_stale_dup_parked", pkg)


@pytest.fixture()
def parked_entry(monkeypatch):
    _stub_providers(monkeypatch)
    _bootstrap_parked_package(monkeypatch)
    for name in [n for n in sys.modules if n.startswith("antigravity_acp_stale_dup_parked.")]:
        monkeypatch.delitem(sys.modules, name, raising=False)
    from antigravity_acp_stale_dup_parked import _plugin_entry

    return _plugin_entry


def _make_profile(module, pin: str, args: tuple[str, ...] = ("--flag",)):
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
        process_command=pin,
        process_args=args,
    )


# ---------------------------------------------------------------------------
# 1. Shared predicate matrix
# ---------------------------------------------------------------------------


def test_helper_stale_same_basename_different_realpath(parked_entry, tmp_path) -> None:
    pin = tmp_path / "bin" / "antigravity-acp-mux"
    pin.parent.mkdir()
    pin.write_text("#!/bin/sh\n", encoding="utf-8")
    stale = tmp_path / "legacy-bin" / "antigravity-acp-mux"
    stale.parent.mkdir()
    stale.write_text("#!/bin/sh\nold\n", encoding="utf-8")
    assert parked_entry._is_stale_duplicate_command(str(stale), str(pin)) is True


def test_helper_identical_literal_and_same_realpath_symlink_pass(parked_entry, tmp_path) -> None:
    pin = tmp_path / "bin" / "antigravity-acp-mux"
    pin.parent.mkdir()
    pin.write_text("#!/bin/sh\n", encoding="utf-8")
    assert parked_entry._is_stale_duplicate_command(str(pin), str(pin)) is False
    alias_dir = tmp_path / "alias-bin"
    alias_dir.mkdir()
    alias = alias_dir / "antigravity-acp-mux"
    alias.symlink_to(pin)
    assert parked_entry._is_stale_duplicate_command(str(alias), str(pin)) is False


def test_helper_bare_basename_and_relative_path_are_stale(parked_entry, tmp_path) -> None:
    pin = tmp_path / "bin" / "antigravity-acp-official"
    pin.parent.mkdir()
    pin.write_text("#!/bin/sh\n", encoding="utf-8")
    assert parked_entry._is_stale_duplicate_command("antigravity-acp-official", str(pin)) is True
    assert (
        parked_entry._is_stale_duplicate_command("bin/antigravity-acp-official", str(pin)) is True
    )


def test_helper_distinct_basename_and_bare_pin_never_match(parked_entry, tmp_path) -> None:
    pin = tmp_path / "bin" / "antigravity-acp-mux"
    pin.parent.mkdir()
    pin.write_text("#!/bin/sh\n", encoding="utf-8")
    assert parked_entry._is_stale_duplicate_command("/tmp/custom-agy-wrapper", str(pin)) is False
    # A bare (non-absolute) pin keeps its own resolution contract untouched.
    assert parked_entry._is_stale_duplicate_command("/legacy/antigravity-acp-mux", "antigravity-acp-mux") is False
    assert parked_entry._is_stale_duplicate_command(None, str(pin)) is False
    assert parked_entry._is_stale_duplicate_command("", str(pin)) is False


# ---------------------------------------------------------------------------
# 2. Parked-MCP engine create_client enforcement
# ---------------------------------------------------------------------------


@pytest.fixture()
def clear_command_env(monkeypatch) -> None:
    monkeypatch.delenv("HERMES_ANTIGRAVITY_ACP_MCP_COMMAND", raising=False)
    monkeypatch.delenv("HERMES_ANTIGRAVITY_ACP_COMMAND", raising=False)


def test_parked_create_client_enforces_pin_over_stale_duplicate(
    parked_entry, clear_command_env, tmp_path, caplog
) -> None:
    pin = tmp_path / "bin" / "antigravity-acp-mux"
    pin.parent.mkdir()
    pin.write_text("#!/bin/sh\n", encoding="utf-8")
    stale = tmp_path / "legacy-bin" / "antigravity-acp-mux"
    stale.parent.mkdir()
    stale.write_text("#!/bin/sh\nold\n", encoding="utf-8")
    profile = _make_profile(parked_entry, str(pin))

    with caplog.at_level("WARNING"):
        client = profile.create_client(command=str(stale), args=["--leak"])
        assert client._command == str(pin)
        assert client._args == ["--flag"]
        leaked_acp = profile.create_client(acp_command=str(stale), acp_args=["--leak"])
        assert leaked_acp._command == str(pin)
        assert leaked_acp._args == ["--flag"]

    text = caplog.text
    assert "ignoring stale duplicate command" in text
    assert "ignoring stale duplicate acp_command" in text


def test_parked_create_client_enforces_pin_over_bare_basename(
    parked_entry, clear_command_env, tmp_path, caplog
) -> None:
    pin = tmp_path / "bin" / "antigravity-acp-official"
    pin.parent.mkdir()
    pin.write_text("#!/bin/sh\n", encoding="utf-8")
    profile = _make_profile(parked_entry, str(pin))

    with caplog.at_level("WARNING"):
        client = profile.create_client(acp_command="antigravity-acp-official", acp_args=["--x"])
        assert client._command == str(pin)
        assert client._args == ["--flag"]
    assert "ignoring stale duplicate acp_command" in caplog.text


def test_parked_create_client_preserves_symlink_alias_and_custom_wrapper(
    parked_entry, clear_command_env, tmp_path, caplog
) -> None:
    pin = tmp_path / "bin" / "antigravity-acp-mux"
    pin.parent.mkdir()
    pin.write_text("#!/bin/sh\n", encoding="utf-8")
    alias_dir = tmp_path / "alias-bin"
    alias_dir.mkdir()
    alias = alias_dir / "antigravity-acp-mux"
    alias.symlink_to(pin)
    profile = _make_profile(parked_entry, str(pin))

    with caplog.at_level("WARNING"):
        aliased = profile.create_client(command=str(alias), args=["--a"])
        assert aliased._command == str(alias)  # same realpath as the pin: untouched
        wrapper = profile.create_client(acp_command="/tmp/custom-agy-wrapper", acp_args=["--mux"])
        assert wrapper._command == "/tmp/custom-agy-wrapper"  # distinct basename: preserved
    assert "stale duplicate" not in caplog.text


# ---------------------------------------------------------------------------
# 3. Replay engine create_client enforcement
# ---------------------------------------------------------------------------


def _load_replay_module(monkeypatch):
    registered: list = []
    _stub_providers(monkeypatch, registered)
    module_name = "antigravity_acp_stale_dup_replay"
    for name in list(sys.modules):
        if name == module_name or name.startswith(module_name + "."):
            monkeypatch.delitem(sys.modules, name, raising=False)
    spec = importlib.util.spec_from_file_location(
        module_name,
        PLUGIN_DIR / "__init__.py",
        submodule_search_locations=[str(PLUGIN_DIR)],
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, module_name, module)
    spec.loader.exec_module(module)
    return module


@pytest.fixture()
def replay_setup(monkeypatch, tmp_path):
    """Loaded plugin module + spy client class + pinned profile attributes."""
    monkeypatch.delenv("HERMES_ANTIGRAVITY_ACP_MCP_COMMAND", raising=False)
    monkeypatch.delenv("HERMES_ANTIGRAVITY_ACP_COMMAND", raising=False)
    module = _load_replay_module(monkeypatch)

    class SpyClient:
        instances: list["SpyClient"] = []

        def __init__(self, **kwargs):
            self.kwargs = kwargs
            SpyClient.instances.append(self)

    import importlib

    client_mod = importlib.import_module(f"{module.__name__}.client")
    monkeypatch.setattr(client_mod, "AntigravityACPClient", SpyClient)
    SpyClient.instances = []

    pin = tmp_path / "bin" / "antigravity-acp-mux"
    pin.parent.mkdir()
    pin.write_text("#!/bin/sh\n", encoding="utf-8")
    profile = module.antigravity_acp_replay
    monkeypatch.setattr(profile, "process_command", str(pin))
    monkeypatch.setattr(profile, "process_args", ("--flag",))
    return module, SpyClient, profile, pin


def test_replay_create_client_enforces_pin_over_stale_duplicate(
    replay_setup, tmp_path, caplog
) -> None:
    _module, spy, profile, pin = replay_setup
    stale = tmp_path / "legacy-bin" / "antigravity-acp-mux"
    stale.parent.mkdir()
    stale.write_text("#!/bin/sh\nold\n", encoding="utf-8")

    with caplog.at_level("WARNING"):
        profile.create_client(command=str(stale), args=["--leak"])
        assert spy.instances[-1].kwargs["command"] == str(pin)
        assert spy.instances[-1].kwargs["args"] == ["--flag"]
        profile.create_client(acp_command=str(stale), acp_args=["--leak"])
        assert "acp_command" not in spy.instances[-1].kwargs
        assert spy.instances[-1].kwargs["command"] == str(pin)

    text = caplog.text
    assert "antigravity-acp-replay: ignoring stale duplicate command" in text
    assert "antigravity-acp-replay: ignoring stale duplicate acp_command" in text


def test_replay_create_client_enforces_pin_over_bare_basename(replay_setup, caplog) -> None:
    _module, spy, profile, pin = replay_setup
    with caplog.at_level("WARNING"):
        profile.create_client(acp_command="antigravity-acp-mux", acp_args=["--x"])
        assert "acp_command" not in spy.instances[-1].kwargs
        assert spy.instances[-1].kwargs["command"] == str(pin)
    assert "ignoring stale duplicate acp_command" in caplog.text


def test_replay_create_client_preserves_symlink_alias_and_custom_wrapper(
    replay_setup, tmp_path, caplog
) -> None:
    _module, spy, profile, pin = replay_setup
    alias_dir = tmp_path / "alias-bin"
    alias_dir.mkdir()
    alias = alias_dir / "antigravity-acp-mux"
    alias.symlink_to(pin)

    with caplog.at_level("WARNING"):
        profile.create_client(command=str(alias), args=["--a"])
        assert spy.instances[-1].kwargs["command"] == str(alias)  # same realpath: untouched
        profile.create_client(acp_command="/tmp/custom-agy-wrapper", acp_args=["--mux"])
        assert spy.instances[-1].kwargs["acp_command"] == "/tmp/custom-agy-wrapper"
    assert "stale duplicate" not in caplog.text


# ---------------------------------------------------------------------------
# 4. install_acp stale-launcher preflight report + wiring
# ---------------------------------------------------------------------------


def _load_install_acp():
    path = ROOT / "scripts" / "install_acp.py"
    spec = importlib.util.spec_from_file_location("install_acp_stale_test", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _fake_home(tmp_path: Path, pin_command: str, env_block: dict | None = None) -> tuple[Path, Path]:
    home = tmp_path / "hermes-home"
    profile_dir = home / "profiles" / "p1" / "plugins" / "model-providers" / "antigravity-acp"
    profile_dir.mkdir(parents=True)
    declared: dict = {"process_command": pin_command}
    if env_block is not None:
        declared["env"] = env_block
    (profile_dir / "launch_config.json").write_text(json.dumps(declared), encoding="utf-8")
    return home, profile_dir


def test_report_flags_path_duplicate_and_stale_body(tmp_path, monkeypatch) -> None:
    module = _load_install_acp()
    bundle = tmp_path / "bundle-bin"
    bundle.mkdir()
    pin = bundle / "antigravity-acp-mux"
    pin.write_text("#!/bin/sh\n", encoding="utf-8")
    (bundle / "acp_mux.py").write_text("MARKER = 'ACP_MUX_RUNTIME'\n", encoding="utf-8")
    legacy = tmp_path / "legacy-bin"
    legacy.mkdir()
    (legacy / "antigravity-acp-mux").write_text("#!/bin/sh\nold\n", encoding="utf-8")

    home, _ = _fake_home(tmp_path, str(pin), {"ACP_MUX_RUNTIME": "cli"})
    monkeypatch.setenv("PATH", str(legacy))
    report = module.stale_launcher_report(home)
    assert len(report["duplicates"]) == 1
    assert str(legacy / "antigravity-acp-mux") in report["duplicates"][0]
    assert str(pin) in report["duplicates"][0]
    assert report["stale_bodies"] == []


def test_report_flags_stale_body_without_marker(tmp_path, monkeypatch) -> None:
    module = _load_install_acp()
    bundle = tmp_path / "bundle-bin"
    bundle.mkdir()
    pin = bundle / "antigravity-acp-mux"
    pin.write_text("#!/bin/sh\n", encoding="utf-8")
    (bundle / "acp_mux.py").write_text("def main():\n    return 0  # pre-CLI body, no runtime env\n", encoding="utf-8")

    home, _ = _fake_home(tmp_path, str(pin), {"ACP_MUX_RUNTIME": "cli"})
    monkeypatch.setenv("PATH", str(bundle))  # the pin's own directory resolves to itself: not a duplicate
    report = module.stale_launcher_report(home)
    assert report["duplicates"] == []
    assert len(report["stale_bodies"]) == 1
    assert "ACP_MUX_RUNTIME" in report["stale_bodies"][0]


def test_report_clean_when_marker_present_and_no_duplicates(tmp_path, monkeypatch) -> None:
    module = _load_install_acp()
    bundle = tmp_path / "bundle-bin"
    bundle.mkdir()
    pin = bundle / "antigravity-acp-mux"
    pin.write_text("#!/bin/sh\n", encoding="utf-8")
    (bundle / "acp_mux.py").write_text("RUNTIME_ENV = 'ACP_MUX_RUNTIME'\n", encoding="utf-8")

    home, _ = _fake_home(tmp_path, str(pin), {"ACP_MUX_RUNTIME": "cli"})
    monkeypatch.setenv("PATH", str(bundle))
    assert module.stale_launcher_report(home) == {"duplicates": [], "stale_bodies": []}


def test_report_skips_non_mux_pins_and_bare_commands(tmp_path, monkeypatch) -> None:
    module = _load_install_acp()
    bundle = tmp_path / "bundle-bin"
    bundle.mkdir()
    official = bundle / "antigravity-acp-official"
    official.write_text("#!/bin/sh\n", encoding="utf-8")

    home, _ = _fake_home(tmp_path, str(official), {"ACP_MUX_RUNTIME": "cli"})
    monkeypatch.setenv("PATH", str(bundle))
    # Official-shaped pin: no mux body check even with a declared CLI env.
    assert module.stale_launcher_report(home) == {"duplicates": [], "stale_bodies": []}

    bare_tmp = tmp_path / "bare-home"
    bare_tmp.mkdir()
    bare_home, _ = _fake_home(bare_tmp, "antigravity-acp-mux")
    assert module.stale_launcher_report(bare_home) == {"duplicates": [], "stale_bodies": []}


def test_verify_fails_loudly_on_stale_body(tmp_path, monkeypatch) -> None:
    module = _load_install_acp()
    bundle = tmp_path / "bundle-bin"
    bundle.mkdir()
    pin = bundle / "antigravity-acp-mux"
    pin.write_text("#!/bin/sh\n", encoding="utf-8")
    (bundle / "acp_mux.py").write_text("def main():\n    return 0\n", encoding="utf-8")
    home, _ = _fake_home(tmp_path, str(pin), {"ACP_MUX_RUNTIME": "cli"})

    monkeypatch.setattr(
        module.official_installer, "verify",
        lambda prefix, bin_dir, runtime_prefix=None, *, runtime="standalone": {"launcher": "/unused"}
    )
    monkeypatch.setattr(module.provider_installer, "verify", lambda home_, **kw: [])
    monkeypatch.setattr(
        module, "_provider_command",
        lambda bin_dir, *, require_existing, runtime="standalone": str(pin)
    )
    monkeypatch.setenv("PATH", str(tmp_path / "empty-path"))

    with pytest.raises(RuntimeError, match=r"issue #214 stale duplicate bundle"):
        module.verify(home, tmp_path / "prefix", tmp_path / "bin", all_profiles=True)


def test_status_branch_prints_duplicate_warnings(tmp_path, monkeypatch, capsys) -> None:
    module = _load_install_acp()
    bundle = tmp_path / "bundle-bin"
    bundle.mkdir()
    pin = bundle / "antigravity-acp-mux"
    pin.write_text("#!/bin/sh\n", encoding="utf-8")
    legacy = tmp_path / "legacy-bin"
    legacy.mkdir()
    (legacy / "antigravity-acp-mux").write_text("#!/bin/sh\nold\n", encoding="utf-8")
    home, _ = _fake_home(tmp_path, str(pin))

    monkeypatch.setattr(
        module,
        "status",
        lambda *a, **kw: {
            "official_server": True,
            "official_launcher": True,
            "provider_registered": True,
            "provider_executable": True,
        },
    )
    monkeypatch.setenv("PATH", str(legacy))
    rc = module.main(["status", "--hermes-home", str(home), "--all-profiles"])
    out = capsys.readouterr().out
    assert rc == 0
    assert "stale-duplicate warning:" in out
    assert str(legacy / "antigravity-acp-mux") in out


def test_stale_par_pins_report_flags_stale_version_and_accepts_versionless(tmp_path, monkeypatch, capsys) -> None:
    module = _load_install_acp()
    bundle = tmp_path / "bundle-bin"
    bundle.mkdir()
    pin = bundle / "antigravity-acp-mux"
    pin.write_text("#!/bin/sh\n", encoding="utf-8")
    (bundle / "acp_mux.py").write_text("RUNTIME_ENV = 'ACP_MUX_RUNTIME'\n", encoding="utf-8")

    # 1. Stale hardcoded version directory (even if file exists on disk from old install)
    old_par = tmp_path / "opt" / "0.0.1" / "antigravity"
    old_par.parent.mkdir(parents=True)
    old_par.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    home, _ = _fake_home(
        tmp_path,
        str(pin),
        {"ACP_MUX_RUNTIME": "cli", "ACP_MUX_PAR": str(old_par)},
    )
    monkeypatch.setenv("PATH", str(bundle))
    assert module.stale_launcher_report(home) == {"duplicates": [], "stale_bodies": []}
    stale_pars = module.stale_par_pins_report(home, bin_dir=bundle)
    assert len(stale_pars) == 1
    assert "0.0.1" in stale_pars[0]

    monkeypatch.setattr(
        module,
        "status",
        lambda *a, **kw: {
            "official_server": True,
            "official_launcher": True,
            "provider_registered": True,
            "provider_executable": True,
        },
    )
    rc = module.main(["status", "--hermes-home", str(home), "--bin-dir", str(bundle), "--all-profiles"])
    out = capsys.readouterr().out
    assert rc == 0
    assert "stale-par-pin warning:" in out

    monkeypatch.setattr(
        module.official_installer,
        "verify",
        lambda prefix, bin_dir, runtime_prefix=None, *, runtime="cli": {"launcher": "/unused"},
    )
    monkeypatch.setattr(module.provider_installer, "verify", lambda home_, **kw: [])
    monkeypatch.setattr(
        module,
        "_provider_command",
        lambda bin_dir, *, require_existing, runtime="cli": str(pin),
    )
    with pytest.raises(RuntimeError, match=r"pinned ACP_MUX_PAR verification failed"):
        module.verify(home, tmp_path / "prefix", bundle, all_profiles=True)

    # 2. Versionless managed launcher pointing to current CLI_VERSION is clean
    cur_bin = tmp_path / "opt" / module.CLI_VERSION / "antigravity"
    cur_bin.parent.mkdir(parents=True)
    cur_bin.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    managed = bundle / "antigravity-acp-cli"
    managed.write_text(
        f"#!/bin/sh\n# managed by hermes-antigravity-acp\nexec '{cur_bin}' 'acp' '--process-per-session' \"$@\"\n",
        encoding="utf-8",
    )
    home_managed, _ = _fake_home(
        tmp_path / "managed-home",
        str(pin),
        {"ACP_MUX_RUNTIME": "cli", "ACP_MUX_PAR": str(managed)},
    )
    assert module.stale_par_pins_report(home_managed, bin_dir=bundle) == []

    # 3. Omitting ACP_MUX_PAR is clean
    home_omitted, _ = _fake_home(
        tmp_path / "omitted-home",
        str(pin),
        {"ACP_MUX_RUNTIME": "cli"},
    )
    assert module.stale_par_pins_report(home_omitted, bin_dir=bundle) == []
