"""Issue #286: cross-surface poisoned-env contract for Windows isolated homes.

On Windows, the unified Antigravity CLI reads settings from
``%USERPROFILE%\\.gemini\\antigravity-cli\\settings.json`` instead of
``HOME``/``GEMINI_HOME``. Leaving host ``USERPROFILE``/``HOMEDRIVE``/
``HOMEPATH`` values in an isolated child env leaks host settings (such as
``toolPermission: always-proceed``) and breaks isolated-home scoping.

This module runs on both Linux and Windows CI by simulating ``os.name == "nt"``
and ``ntpath.splitdrive`` through a lightweight per-module ``os`` proxy so
``pathlib.Path`` remains valid on POSIX hosts (Python 3.12+ raises
``UnsupportedOperation`` if ``os.name`` is flipped globally before creating a
``Path``).
"""
from __future__ import annotations

import ast
import importlib
import importlib.util
import ntpath
import os
import sys
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
PLUGIN_DIR = ROOT / "hermes-plugin" / "antigravity-acp"
LOGIN_SCRIPT = PLUGIN_DIR / "login.py"
USAGE_SCRIPT = PLUGIN_DIR / "parked" / "account_usage_fetch.py"
MUX_SCRIPT = ROOT / "scripts" / "acp_mux.py"
MUX_GUARD_SCRIPT = ROOT / "scripts" / "antigravity-acp-mux.py"

POISON_TOKEN = "host-sentinel"
HOST_HOME = r"Z:\host-sentinel\profile"
HOST_GEMINI = r"Z:\host-sentinel\profile\.gemini"
HOST_USERPROFILE = r"Z:\host-sentinel\profile"
HOST_HOMEDRIVE = "Z:"
HOST_HOMEPATH = r"\host-sentinel\profile"
HOST_APPDATA = r"Z:\host-sentinel\AppData\Roaming"
HOST_LOCALAPPDATA = r"Z:\host-sentinel\AppData\Local"

DRIVE_ISO_HOME = r"C:\isolated\profile"
BARE_DRIVE_ISO_HOME = "D:"
UNC_ISO_HOME = r"\\server\share\profile"

PROFILE_VARS = ("HOME", "GEMINI_HOME", "USERPROFILE", "HOMEDRIVE", "HOMEPATH")


class _NtPathProxy:
    def __getattr__(self, name: str):
        if name == "splitdrive":
            return ntpath.splitdrive
        return getattr(os.path, name)


class _NtOsProxy:
    """Expose ``os.name == 'nt'`` and ``ntpath.splitdrive`` to one module only."""

    def __init__(self) -> None:
        self.name = "nt"
        self.path = _NtPathProxy()

    def __getattr__(self, name: str):
        return getattr(os, name)


def _load_plugin_package() -> str:
    name = "issue286_pkg"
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


def _poisoned_env() -> dict[str, str]:
    return {
        "PATH": "/bin",
        "HOME": HOST_HOME,
        "GEMINI_HOME": HOST_GEMINI,
        "USERPROFILE": HOST_USERPROFILE,
        "HOMEDRIVE": HOST_HOMEDRIVE,
        "HOMEPATH": HOST_HOMEPATH,
        "APPDATA": HOST_APPDATA,
        "LOCALAPPDATA": HOST_LOCALAPPDATA,
    }


def _apply_poison_os_environ(monkeypatch: pytest.MonkeyPatch) -> None:
    for key, value in _poisoned_env().items():
        monkeypatch.setenv(key, value)
    monkeypatch.setenv("HERMES_ANTIGRAVITY_ACP_ISOLATED_HOME", "0")


def _build_env_for_surface(
    surface: str,
    isolated_home: str | None,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> tuple[dict[str, str], bool]:
    """Return ``(child_env, expects_appdata_preserved)`` for one env builder."""
    _apply_poison_os_environ(monkeypatch)
    nt_os = _NtOsProxy()

    if surface == "parked_upstream":
        mod = importlib.import_module(f"{_load_plugin_package()}.parked._upstream")
        monkeypatch.setattr(mod, "os", nt_os)
        monkeypatch.setattr(mod, "_resolve_isolated_home", lambda *a, **kw: isolated_home)
        return mod._build_subprocess_env(raw_env=_poisoned_env()), True

    if surface == "replay_transport":
        mod = importlib.import_module(f"{_load_plugin_package()}.replay.acp_transport")
        monkeypatch.setattr(mod, "os", nt_os)
        monkeypatch.setattr(mod, "_resolve_isolated_home", lambda *a, **kw: isolated_home)
        return (
            mod.build_subprocess_env(
                raw_env=_poisoned_env(),
                build_hermes_env_fn=lambda: None,
            ),
            True,
        )

    if surface == "login":
        mod = _load_by_path("issue286_login", LOGIN_SCRIPT)
        monkeypatch.setattr(mod, "os", nt_os)
        monkeypatch.setattr(mod, "_resolve_isolated_home", lambda *a, **kw: isolated_home)
        return mod._child_env(isolated_home=isolated_home), True

    if surface == "account_usage_fetch":
        mod = _load_by_path("issue286_account_usage_fetch", USAGE_SCRIPT)
        monkeypatch.setattr(mod, "os", nt_os)
        return mod._child_env(isolated_home, base=_poisoned_env()), True

    if surface == "acp_mux_probe":
        assert isolated_home is not None
        mod = _load_by_path("issue286_acp_mux_probe", MUX_SCRIPT)
        monkeypatch.setattr(mod, "os", nt_os)
        monkeypatch.setattr(mod, "fcntl", None)
        monkeypatch.setattr(
            mod, "_resolve_upstream_command", lambda launcher, env: (["fake-acp"], None)
        )
        captured: dict[str, str] = {}

        def fake_popen(cmd, **kwargs):
            captured.update(kwargs["env"])
            raise OSError("stop-after-capture")

        monkeypatch.setattr(mod.subprocess, "Popen", fake_popen)
        surfaces, reason = mod._probe_lane_model_surfaces(
            "fake-launcher",
            isolated_home,
            "lane-1",
            state_path=str(tmp_path / "state.json"),
            base_env=_poisoned_env(),
        )
        assert surfaces is None
        assert reason == "spawn-failed"
        return captured, True

    if surface == "acp_mux_helper":
        assert isolated_home is not None
        mod = _load_by_path("issue286_acp_mux_helper", MUX_SCRIPT)
        monkeypatch.setattr(mod, "os", nt_os)
        env = _poisoned_env()
        mod._pin_lane_home_env(env, isolated_home)
        env["AGY_CLI_DISABLE_AUTO_UPDATE"] = "true"
        return env, True

    raise AssertionError(f"unknown surface: {surface}")


def _assert_no_poison_leak(env: dict[str, str]) -> None:
    for key in PROFILE_VARS:
        value = env.get(key)
        if value is not None:
            assert POISON_TOKEN not in value, f"{key} leaked host value: {value!r}"


ALL_ISOLATED_SURFACES = (
    "parked_upstream",
    "replay_transport",
    "login",
    "account_usage_fetch",
    "acp_mux_probe",
    "acp_mux_helper",
)

NON_ISOLATED_SURFACES = (
    "parked_upstream",
    "replay_transport",
    "login",
    "account_usage_fetch",
)


@pytest.mark.parametrize("surface", ALL_ISOLATED_SURFACES)
def test_windows_drive_isolated_home_overrides_all_five_vars(
    surface: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    env, expects_appdata = _build_env_for_surface(surface, DRIVE_ISO_HOME, monkeypatch, tmp_path)
    assert env["HOME"] == DRIVE_ISO_HOME
    assert env["GEMINI_HOME"].startswith(DRIVE_ISO_HOME)
    assert env["GEMINI_HOME"].endswith(".gemini")
    assert env["USERPROFILE"] == DRIVE_ISO_HOME
    assert env["HOMEDRIVE"] == "C:"
    assert env["HOMEPATH"] == r"\isolated\profile"
    _assert_no_poison_leak(env)
    if expects_appdata:
        assert env["APPDATA"] == HOST_APPDATA
        assert env["LOCALAPPDATA"] == HOST_LOCALAPPDATA
    assert env["AGY_CLI_DISABLE_AUTO_UPDATE"] == "true"


@pytest.mark.parametrize("surface", ALL_ISOLATED_SURFACES)
def test_windows_bare_drive_sets_backslash_homepath(
    surface: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    env, _ = _build_env_for_surface(surface, BARE_DRIVE_ISO_HOME, monkeypatch, tmp_path)
    assert env["USERPROFILE"] == BARE_DRIVE_ISO_HOME
    assert env["HOMEDRIVE"] == "D:"
    assert env["HOMEPATH"] == "\\"
    _assert_no_poison_leak(env)


@pytest.mark.parametrize("surface", ALL_ISOLATED_SURFACES)
def test_windows_unc_isolated_home_clears_homedrive_and_homepath(
    surface: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    env, expects_appdata = _build_env_for_surface(surface, UNC_ISO_HOME, monkeypatch, tmp_path)
    assert env["HOME"] == UNC_ISO_HOME
    assert env["GEMINI_HOME"].startswith(UNC_ISO_HOME)
    assert env["GEMINI_HOME"].endswith(".gemini")
    assert env["USERPROFILE"] == UNC_ISO_HOME
    assert "HOMEDRIVE" not in env
    assert "HOMEPATH" not in env
    _assert_no_poison_leak(env)
    if expects_appdata:
        assert env["APPDATA"] == HOST_APPDATA
        assert env["LOCALAPPDATA"] == HOST_LOCALAPPDATA
    assert env["AGY_CLI_DISABLE_AUTO_UPDATE"] == "true"


@pytest.mark.parametrize("surface", NON_ISOLATED_SURFACES)
def test_windows_non_isolated_preserves_host_profile_vars(
    surface: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    env, expects_appdata = _build_env_for_surface(surface, None, monkeypatch, tmp_path)
    assert env["USERPROFILE"] == HOST_USERPROFILE
    assert env["HOMEDRIVE"] == HOST_HOMEDRIVE
    assert env["HOMEPATH"] == HOST_HOMEPATH
    if expects_appdata:
        assert env["APPDATA"] == HOST_APPDATA
        assert env["LOCALAPPDATA"] == HOST_LOCALAPPDATA
    assert env["AGY_CLI_DISABLE_AUTO_UPDATE"] == "true"


def test_acp_mux_bind_and_probe_both_use_pin_lane_home_env() -> None:
    """Both mux child-env builders (shared by antigravity-acp-mux.py) use the single helper."""
    tree = ast.parse(MUX_SCRIPT.read_text(encoding="utf-8"))
    callers: set[str] = set()
    direct_home_writes: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef):
            for inner in ast.walk(node):
                if (
                    isinstance(inner, ast.Call)
                    and isinstance(inner.func, ast.Name)
                    and inner.func.id == "_pin_lane_home_env"
                ):
                    callers.add(node.name)
                if (
                    isinstance(inner, ast.Assign)
                    and any(
                        isinstance(target, ast.Subscript)
                        and isinstance(target.slice, ast.Constant)
                        and target.slice.value in ("HOME", "GEMINI_HOME")
                        for target in inner.targets
                    )
                ):
                    direct_home_writes.add(node.name)
    assert {"_probe_lane_model_surfaces", "bind"}.issubset(callers)
    assert direct_home_writes == {"_pin_lane_home_env"}
    guard_source = MUX_GUARD_SCRIPT.read_text(encoding="utf-8")
    assert "base.main(relay_guard=" in guard_source
