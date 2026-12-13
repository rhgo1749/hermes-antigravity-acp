"""Declared launch-config mux env passthrough (issue #212) — spawn-side units.

The load-time schema rejection matrix lives beside the existing fail-closed
``launch_config`` tests in ``tests/design_c/test_c_plugin_opt_in.py``.  This
file pins the runtime contract both engines share: declared values merge into
the mux child environment after narrowing, only for mux launch targets, and
dynamic per-request / engine-owned keys always win over them.

Bootstrap mirrors ``tests/test_issue182_isolated_home_policy.py``: the plugin
root ``__init__.py`` needs the Hermes providers registry, so the package is
exposed WITHOUT executing it and submodule imports resolve through ``__path__``.
"""

from __future__ import annotations

import importlib
import sys
import threading
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
PLUGIN_DIR = ROOT / "hermes-plugin" / "antigravity-acp"
PKG = "antigrav…nroot"

_MUX_COMMAND_NAME = "antigravity-acp-mux"
_NON_MUX_COMMAND = "/opt/bin/antigravity-acp-official"
_DECLARED = {
    "ACP_MUX_RUNTIME": "cli",
    "ACP_MUX_PAR": "/opt/antigravity-acp/1.5.29/antigravity",
}


def _bootstrap_engines():
    pkg = sys.modules.get(PKG)
    if pkg is None or str(PLUGIN_DIR) not in list(getattr(pkg, "__path__", ())):
        pkg = types.ModuleType(PKG)
        pkg.__file__ = str(PLUGIN_DIR / "__init__.py")
        pkg.__path__ = [str(PLUGIN_DIR)]
        pkg.__package__ = PKG
        sys.modules[PKG] = pkg
    parked_client = importlib.import_module(f"{PKG}.parked.client")
    transport = importlib.import_module(f"{PKG}.replay.acp_transport")
    return parked_client, transport


@pytest.fixture(scope="module")
def engines():
    return _bootstrap_engines()


# --- Parked-MCP spawn factory -------------------------------------------------


class _CapturedSpawn(Exception):
    pass


def test_parked_spawn_merges_declared_env_under_dynamic_keys(engines, monkeypatch, tmp_path):
    parked_client, _ = engines
    captured: list[dict] = []

    class StubConnection:
        def __init__(self, command, args, cwd, *, mux_env=None, base_env=None):
            captured.append({"mux_env": dict(mux_env or {})})
            raise _CapturedSpawn("captured")

    monkeypatch.setattr(parked_client, "AcpConnection", StubConnection)
    spawn = parked_client._spawn_factory(
        str(tmp_path / "bin" / _MUX_COMMAND_NAME), [], launch_env=dict(_DECLARED)
    )
    with pytest.raises(_CapturedSpawn):
        spawn("lane-1", str(tmp_path), model="fake-model-b-high")

    assert captured == [{
        "mux_env": {
            **_DECLARED,
            "ACP_MUX_AFFINITY": "lane-1",
            "ACP_MUX_MODEL": "fake-model-b-high",
        },
    }]


def test_parked_spawn_without_declaration_keeps_dynamic_keys_only(engines, monkeypatch, tmp_path):
    parked_client, _ = engines
    captured: list[dict] = []

    class StubConnection:
        def __init__(self, command, args, cwd, *, mux_env=None, base_env=None):
            captured.append({"mux_env": dict(mux_env or {})})
            raise _CapturedSpawn("captured")

    monkeypatch.setattr(parked_client, "AcpConnection", StubConnection)
    spawn = parked_client._spawn_factory(str(tmp_path / "bin" / _MUX_COMMAND_NAME), [])
    with pytest.raises(_CapturedSpawn):
        spawn("", str(tmp_path))

    assert captured == [{"mux_env": {}}]


def test_parked_spawn_declared_env_without_mux_target_fails_closed(engines, tmp_path):
    parked_client, _ = engines
    spawn = parked_client._spawn_factory(_NON_MUX_COMMAND, [], launch_env=dict(_DECLARED))
    with pytest.raises(
        RuntimeError, match="declares mux env without a mux launch target"
    ):
        spawn("lane-1", str(tmp_path))


# --- Replay engine spawn -------------------------------------------------------


class _StopEarly(RuntimeError):
    pass


def _capture_replay_spawn(engines, monkeypatch, tmp_path, **overrides):
    """Run one replay spawn and return the captured child env (or raise)."""
    _, transport = engines
    captured: dict[str, str] = {}

    def fake_popen(argv, **kwargs):
        captured.update(kwargs["env"])
        raise _StopEarly("captured")

    monkeypatch.setattr(
        transport.cgroup_containment.Containment, "begin", classmethod(lambda cls: None)
    )
    monkeypatch.setattr(transport.conversation_registry, "_ttl_seconds", lambda: 900.0)
    monkeypatch.setattr(transport.conversation_registry, "_max_entries", lambda: 512)
    monkeypatch.setattr(transport.subprocess, "Popen", fake_popen)

    kwargs = {
        "acp_command": str(tmp_path / "bin" / _MUX_COMMAND_NAME),
        "acp_args": [],
        "acp_cwd": str(tmp_path),
        "llm_backend_postprocessing": False,
        "trace_enabled": False,
        "active_process_lock": threading.Lock(),
        "active_processes": set(),
        "on_started": None,
        "build_subprocess_env_fn": lambda *, launch_is_mux=False: {"PATH": "/bin"},
        "read_par_pin_fn": lambda: None,
        "windows_hide_flags_fn": lambda: 0,
    }
    kwargs.update(overrides)
    return captured, kwargs


def test_replay_spawn_merges_declared_env_after_narrowing(engines, monkeypatch, tmp_path):
    _, transport = engines
    captured, kwargs = _capture_replay_spawn(engines, monkeypatch, tmp_path)
    kwargs["launch_env"] = dict(_DECLARED)
    kwargs["affinity_key"] = "lane-1"
    kwargs["model"] = "fake-model-b-high"
    with pytest.raises(_StopEarly):
        transport.spawn_acp_process(**kwargs)

    assert captured["PATH"] == "/bin"
    assert captured["ACP_MUX_RUNTIME"] == "cli"
    assert captured["ACP_MUX_PAR"] == _DECLARED["ACP_MUX_PAR"]
    # Dynamic per-request keys coexist with the declared static values.
    assert captured["ACP_MUX_AFFINITY"] == "lane-1"
    assert captured["ACP_MUX_MODEL"] == "fake-model-b-high"


def test_replay_spawn_par_pin_channel_outranks_declared_value(engines, monkeypatch, tmp_path):
    _, transport = engines
    captured, kwargs = _capture_replay_spawn(engines, monkeypatch, tmp_path)
    kwargs["launch_env"] = dict(_DECLARED)
    kwargs["read_par_pin_fn"] = lambda: "/opt/pinned/antigravity"
    with pytest.raises(_StopEarly):
        transport.spawn_acp_process(**kwargs)

    # The existing par.txt runtime channel keeps last-write-wins (issue #212
    # comment item 4); the declared value never shadows a live operator pin.
    assert captured["ACP_MUX_PAR"] == "/opt/pinned/antigravity"


def test_replay_spawn_declared_env_without_mux_target_fails_closed(engines, monkeypatch, tmp_path):
    _, transport = engines
    _, kwargs = _capture_replay_spawn(engines, monkeypatch, tmp_path)
    kwargs["acp_command"] = _NON_MUX_COMMAND
    kwargs["launch_env"] = dict(_DECLARED)
    with pytest.raises(
        RuntimeError, match="declares mux env without a mux launch target"
    ):
        transport.spawn_acp_process(**kwargs)


def test_replay_spawn_rejects_unlisted_declared_key(engines, monkeypatch, tmp_path):
    # Defense in depth on the direct-call path: the same allowlist contract the
    # load-time schema and the Parked-MCP MUX_ENV_KEYS gate enforce.
    _, transport = engines
    _, kwargs = _capture_replay_spawn(engines, monkeypatch, tmp_path)
    kwargs["launch_env"] = {"ACP_MUX_TOKEN": "planted"}
    with pytest.raises(ValueError, match="not a permitted mux control variable"):
        transport.spawn_acp_process(**kwargs)


def test_replay_spawn_without_declaration_is_unchanged(engines, monkeypatch, tmp_path):
    _, transport = engines
    captured, kwargs = _capture_replay_spawn(engines, monkeypatch, tmp_path)
    with pytest.raises(_StopEarly):
        transport.spawn_acp_process(**kwargs)

    mux_keys = {k for k in captured if k.startswith("ACP_MUX_")}
    # Engine-owned bookkeeping keys only; no declared runtime selection leaked in.
    assert "ACP_MUX_RUNTIME" not in mux_keys
    assert "ACP_MUX_PAR" not in mux_keys