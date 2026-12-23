"""Dual official runtimes (issue #204 machinery; issue #211 default flip): pins,
login driver, mux spawn args.

Credential-free throughout — every fake server/binary is a local script or
fixture byte string; nothing downloads, authenticates, or reads vendor state.
Since v0.13.0 the unified-CLI runtime is the DEFAULT and the pinned standalone
path survives as an explicit opt-out; both contracts are pinned here so neither
side can silently rewrite the other's behavior.
"""
from __future__ import annotations

import hashlib
import importlib.util
import io
import os
import re
import signal
import sys
import tarfile
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
LOGIN_SCRIPT = ROOT / "hermes-plugin" / "antigravity-acp" / "login.py"
MUX_SCRIPT = ROOT / "scripts" / "acp_mux.py"

# Publisher digests from the upstream ACP registry entry for antigravity-acp
# 1.6.2 (agentclientprotocol/registry@606de07c...; fetched 2026-12-23 and
# cross-checked digest-for-digest against the five downloaded archives;
# next/1.5.2/acp_next.json still served 1.5.29). These
# mirror antigravity_acp/registry.py ``_CLI_DISTRIBUTIONS`` and the login
# driver's embedded pins; the parity tests below enforce all three agree.
CLI_FEED_PINS = {
    ("linux", "x86_64"): "5d27b2b25f8a142815bf412d9a0bbde5e0cba4839f04616e6032f142b190736a",
    ("linux", "aarch64"): "857296f25ea145a2f435690a67bb9b5ffabcf1d6d9841be3d03a3a0cd0b25a69",
    ("darwin", "arm64"): "4efcdc73c64d8b4021f0eab2b448da902fad8d7398c632fc32de66964e82e59a",
    ("windows", "amd64"): "3f01a04dff7563f0d88090016de55a3efcbc30fce91b129b0e74565474eb1054",
    ("windows", "arm64"): "ca742caff430143c711c7d8742351ec5a40683a6160f6b9649d47fb36ccc8e3e",
}

FAKE_RELAY_URL = (
    "https://accounts.google.com/o/oauth2/auth?client_id=fake-client&response_type=code"
    "&redirect_uri=https%3A%2F%2Fantigravity.google%2Foauth-callback&state=fake-state"
)


def load_login():
    spec = importlib.util.spec_from_file_location("optin_cli_login_module", LOGIN_SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def load_mux():
    spec = importlib.util.spec_from_file_location("optin_cli_mux_module", MUX_SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _targz(payload: bytes, member_name: str = "antigravity") -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as tf:
        info = tarfile.TarInfo(member_name)
        info.size = len(payload)
        tf.addfile(info, io.BytesIO(payload))
    return buffer.getvalue()


# ---------------------------------------------------------------- registry


def test_default_and_optin_cli_tables_are_separate():
    from antigravity_acp.registry import (
        CLI_VERSION,
        VERSION,
        _CLI_DISTRIBUTIONS,
        _DISTRIBUTIONS,
        resolve_cli_distribution,
        resolve_distribution,
    )

    assert VERSION == "1.5.2"
    assert CLI_VERSION == "1.6.2"
    # Same five supported targets; the opt-in table is additive only.
    assert set(_CLI_DISTRIBUTIONS) == set(_DISTRIBUTIONS)
    default = resolve_distribution("Linux", "x86_64")
    assert default.url.endswith("agy-acp-server-1.5.2-linux-x86_64.zip")
    assert default.args == ("--uid=",)
    cli = resolve_cli_distribution("Linux", "x86_64")
    assert CLI_VERSION in cli.url
    assert cli.url.startswith(
        "https://storage.googleapis.com/antigravity-public/antigravity-cli/"
    )
    assert cli.executable == "antigravity"
    assert cli.args == ("acp", "--process-per-session")


def test_every_cli_distribution_carries_the_first_party_feed_digest():
    from antigravity_acp.registry import CLI_VERSION, resolve_cli_distribution

    for (system, machine), expected in CLI_FEED_PINS.items():
        dist = resolve_cli_distribution(system, machine)
        assert dist.sha256 == expected
        assert re.fullmatch(r"[0-9a-f]{64}", dist.sha256)
        assert CLI_VERSION in dist.url


def test_cli_platform_aliases_and_fail_closed():
    from antigravity_acp.registry import resolve_cli_distribution

    assert resolve_cli_distribution("Windows", "x86_64") == resolve_cli_distribution("Windows", "amd64")
    assert resolve_cli_distribution("Windows", "aarch64") == resolve_cli_distribution("Windows", "arm64")
    assert resolve_cli_distribution("Linux", "x64") == resolve_cli_distribution("Linux", "x86_64")
    with pytest.raises(RuntimeError, match="Unsupported platform"):
        resolve_cli_distribution("Plan 9", "x86_64")


# ------------------------------------------------------- login driver pins


def test_embedded_cli_pins_match_installer_registry():
    from antigravity_acp.registry import CLI_VERSION, _CLI_DISTRIBUTIONS

    login = load_login()
    assert login._CLI_PUBLISHER_VERSION == CLI_VERSION
    assert set(login._CLI_PUBLISHER_PINS) == set(_CLI_DISTRIBUTIONS)
    for key, expected in _CLI_DISTRIBUTIONS.items():
        actual = login._CLI_PUBLISHER_PINS[key]
        assert (actual.url, actual.executable, actual.sha256, actual.args) == (
            expected.url, expected.executable, expected.sha256, expected.args
        )


def _fake_cli_registry(tmp_path: Path, *, executable_name: str, archive: bytes,
                       url_basename: str, key: tuple[str, str]) -> Path:
    """A fixture registry carrying both tables; only the CLI digest is fake."""
    digest = hashlib.sha256(archive).hexdigest()
    registry = tmp_path / "cli_registry.py"
    registry.write_text(
        'VERSION = "9.9.9-test"\n'
        "_DISTRIBUTIONS = {\n"
        '    ("linux", "x86_64"): type("D", (), {'
        f'"executable": "agy_acp_server.par", "sha256": "{digest}", '
        '"url": "https://fake.google.invalid/agy-acp.zip", "args": ()'
        "})(),\n"
        "}\n"
        'CLI_VERSION = "9.9.9-cli"\n'
        "_CLI_DISTRIBUTIONS = {\n"
        f"    {key!r}: type(\"D\", (), {{"
        f'"executable": "{executable_name}", "sha256": "{digest}", '
        f'"url": "https://fake.google.invalid/{url_basename}", '
        '"args": ("acp", "--process-per-session")'
        "})(),\n"
        "}\n",
        encoding="utf-8",
    )
    return registry


def test_load_publisher_pins_cli_reads_registry_tables(tmp_path, monkeypatch):
    login = load_login()
    archive = _targz(b"fixture")
    registry = _fake_cli_registry(
        tmp_path, executable_name="antigravity", archive=archive,
        url_basename="cli_linux_x64.tar.gz", key=("linux", "x86_64"),
    )
    monkeypatch.setenv("HERMES_ANTIGRAVITY_ACP_REGISTRY", str(registry))
    pins = login._load_publisher_pins("cli")
    assert list(pins) == ["9.9.9-cli"]
    dist = pins["9.9.9-cli"][("linux", "x86_64")]
    assert dist.executable == "antigravity"
    assert dist.args == ("acp", "--process-per-session")


def test_load_publisher_pins_cli_fails_closed_on_standalone_only_registry(tmp_path, monkeypatch):
    login = load_login()
    registry = tmp_path / "standalone_only.py"
    registry.write_text(
        'VERSION = "9.9.9-test"\n'
        "_DISTRIBUTIONS = {}\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("HERMES_ANTIGRAVITY_ACP_REGISTRY", str(registry))
    with pytest.raises(login.LoginError, match="unreadable"):
        login._load_publisher_pins("cli")


def test_load_publisher_pins_cli_embedded_fallback_without_registry(tmp_path, monkeypatch):
    login = load_login()
    monkeypatch.delenv("HERMES_ANTIGRAVITY_ACP_REGISTRY", raising=False)
    monkeypatch.setattr(login, "_registry_path", lambda: tmp_path / "missing-registry.py")
    pins = login._load_publisher_pins("cli")
    assert pins[login._CLI_PUBLISHER_VERSION] == login._CLI_PUBLISHER_PINS


def test_load_publisher_pins_rejects_unknown_runtime():
    login = load_login()
    with pytest.raises(login.LoginError, match="Unknown ACP runtime"):
        login._load_publisher_pins("par")


# --------------------------------------------------- paste-code URL trust


def _valid_cli_url() -> str:
    return FAKE_RELAY_URL


def test_safe_cli_auth_url_accepts_only_the_vendor_relay_shape():
    login = load_login()
    assert login._safe_cli_auth_url(_valid_cli_url()) == _valid_cli_url()

    loopback = (
        "https://accounts.google.com/o/oauth2/auth?client_id=c&response_type=code"
        "&redirect_uri=http%3A%2F%2F127.0.0.1%3A1234%2F"
    )
    with pytest.raises(login.LoginError, match="invalid login URL"):
        login._safe_cli_auth_url(loopback)

    attacker = (
        "https://attacker.invalid/oauth2/auth?client_id=c&response_type=code"
        "&redirect_uri=https%3A%2F%2Fantigravity.google%2Foauth-callback"
    )
    with pytest.raises(login.LoginError, match="invalid login URL"):
        login._safe_cli_auth_url(attacker)

    token_bearing = (
        "https://accounts.google.com/o/oauth2/auth?client_id=c&response_type=code"
        "&access_token=FAKE_SECRET"
        "&redirect_uri=https%3A%2F%2Fantigravity.google%2Foauth-callback"
    )
    with pytest.raises(login.LoginError, match="invalid login URL"):
        login._safe_cli_auth_url(token_bearing)

    http_scheme = FAKE_RELAY_URL.replace("https://accounts", "http://accounts", 1)
    with pytest.raises(login.LoginError, match="invalid login URL"):
        login._safe_cli_auth_url(http_scheme)


# ------------------------------------------------- paste-code login driver

FAKE_CLI_LOGIN = r'''
import os, sys
record = os.environ["FAKE_RECORD"]
scenario = os.environ.get("FAKE_SCENARIO", "ok")
url = ("https://accounts.google.com/o/oauth2/auth?client_id=fake-client&response_type=code"
       "&redirect_uri=https%3A%2F%2Fantigravity.google%2Foauth-callback&state=fake-state")
bad_url = ("https://attacker.invalid/oauth2/auth?client_id=fake-client&response_type=code"
           "&redirect_uri=https%3A%2F%2Fantigravity.google%2Foauth-callback")
if scenario == "silent":
    sys.exit(0)
print("Open this link in a browser to log in with Google:", flush=True)
if scenario == "marker_only":
    sys.exit(0)
print("", flush=True)
print(("  " + bad_url) if scenario == "bad_url" else ("  " + url), flush=True)
line = sys.stdin.readline()
with open(record, "a", encoding="utf-8") as f:
    f.write((line or "").strip() + "\n")
sys.exit({"ok": 0, "cancel": 1, "fail_after_code": 3}[scenario])
'''


def _cli_login_fixture(tmp_path: Path, scenario: str):
    script = tmp_path / "fake_cli_login.py"
    script.write_text(FAKE_CLI_LOGIN, encoding="utf-8")
    record = tmp_path / "pasted.txt"
    env = dict(os.environ, FAKE_RECORD=str(record), FAKE_SCENARIO=scenario)
    return [sys.executable, str(script)], env, record


def test_paste_login_happy_path_forwards_code_once_and_never_echoes_it(tmp_path):
    login = load_login()
    cmd, env, record = _cli_login_fixture(tmp_path, "ok")
    output = io.StringIO()
    login.run_cli_paste_login(
        cmd, env=env, timeout=20, output=output, read_code=lambda: "FAKE_PASTED_CODE"
    )
    text = output.getvalue()
    assert text.count("accounts.google.com/o/oauth2/auth") == 1
    assert "FAKE_PASTED_CODE" not in text
    assert record.read_text(encoding="utf-8").splitlines() == ["FAKE_PASTED_CODE"]


def test_paste_login_default_prompt_uses_getpass_on_tty(tmp_path, monkeypatch):
    """Without an injected read_code, the pasted code goes through getpass
    (echo disabled) — never through builtins.input, which echoes it."""
    login = load_login()
    cmd, env, record = _cli_login_fixture(tmp_path, "ok")
    output = io.StringIO()
    prompts: list[str] = []
    monkeypatch.setattr(login.sys.stdin, "isatty", lambda: True)

    def fake_getpass(prompt=""):
        prompts.append(prompt)
        return "FAKE_HIDDEN_CODE"

    monkeypatch.setattr(login.getpass, "getpass", fake_getpass)
    monkeypatch.setattr("builtins.input", lambda prompt="": pytest.fail(
        "builtins.input echoes the pasted code; getpass is required"))
    login.run_cli_paste_login(cmd, env=env, timeout=20, output=output)
    assert prompts == ["Paste the authorization code or callback URL: "]
    assert record.read_text(encoding="utf-8").splitlines() == ["FAKE_HIDDEN_CODE"]
    assert "FAKE_HIDDEN_CODE" not in output.getvalue()


def test_pasted_code_prompt_refuses_non_tty_without_echoing(monkeypatch):
    """Non-TTY input must not reach getpass's plain-input fallback (which
    echoes): _read_pasted_code cancels like an empty paste instead."""
    login = load_login()
    monkeypatch.setattr(login.sys.stdin, "isatty", lambda: False)
    monkeypatch.setattr(login.getpass, "getpass", lambda prompt="": pytest.fail(
        "getpass must not be called without a TTY"))
    monkeypatch.setattr("builtins.input", lambda prompt="": pytest.fail(
        "builtins.input must not be used without a TTY"))
    assert login._read_pasted_code() == ""


def test_paste_login_empty_input_cancels(tmp_path):
    login = load_login()
    cmd, env, record = _cli_login_fixture(tmp_path, "ok")
    output = io.StringIO()
    with pytest.raises(login.LoginError, match="No authorization code was entered"):
        login.run_cli_paste_login(
            cmd, env=env, timeout=20, output=output, read_code=lambda: "   "
        )
    assert not record.exists()


def test_paste_login_nonzero_exit_reports_status_and_check_suffix(tmp_path):
    login = load_login()
    cmd, env, _record = _cli_login_fixture(tmp_path, "fail_after_code")
    output = io.StringIO()
    with pytest.raises(login.LoginError) as excinfo:
        login.run_cli_paste_login(
            cmd, env=env, timeout=20, output=output, read_code=lambda: "FAKE_CODE"
        )
    assert "exit status 3" in str(excinfo.value)
    assert "Check the Google account state before retrying." in str(excinfo.value)


def test_paste_login_silent_child_fails_before_url_phase(tmp_path):
    login = load_login()
    cmd, env, _record = _cli_login_fixture(tmp_path, "silent")
    output = io.StringIO()
    with pytest.raises(login.LoginError, match="stopped before printing a sign-in URL"):
        login.run_cli_paste_login(
            cmd, env=env, timeout=20, output=output, read_code=lambda: "FAKE_CODE"
        )


def test_paste_login_marker_without_url_fails_closed(tmp_path):
    login = load_login()
    cmd, env, _record = _cli_login_fixture(tmp_path, "marker_only")
    output = io.StringIO()
    with pytest.raises(login.LoginError, match="stopped before printing a sign-in URL"):
        login.run_cli_paste_login(
            cmd, env=env, timeout=20, output=output, read_code=lambda: "FAKE_CODE"
        )


def test_paste_login_refuses_untrusted_url_host(tmp_path):
    login = load_login()
    cmd, env, record = _cli_login_fixture(tmp_path, "bad_url")
    output = io.StringIO()
    with pytest.raises(login.LoginError, match="invalid login URL; refused"):
        login.run_cli_paste_login(
            cmd, env=env, timeout=20, output=output, read_code=lambda: "FAKE_CODE"
        )
    assert "attacker.invalid" not in output.getvalue()
    assert not record.exists()


def test_paste_login_rejects_invalid_timeout():
    login = load_login()
    with pytest.raises(login.LoginError, match="Invalid login timeout"):
        login.run_cli_paste_login(
            [sys.executable, "-c", "pass"], env={}, timeout=0, output=io.StringIO()
        )


# ------------------------------------------- verified CLI command resolver

FAKE_BINARY = b"#!/usr/bin/env python3\nimport sys; sys.exit(0)\n"


def _cli_layout(tmp_path: Path, login, *, content: bytes = FAKE_BINARY,
                tamper: bool = False, key: tuple[str, str] = ("linux", "x86_64"),
                executable_name: str | None = None):
    """Installed-layout fixture + registry pointing at its fake archive."""
    executable_name = executable_name or (
        "cli_windows_x64.exe" if key[0] == "windows" else "antigravity"
    )
    url_basename = (
        "cli_windows_x64.exe" if key[0] == "windows" else "cli_linux_x64.tar.gz"
    )
    version_dir = tmp_path / ".local" / "opt" / "antigravity-acp" / "9.9.9-cli"
    version_dir.mkdir(parents=True)
    executable = version_dir / executable_name
    archive = _targz(content, member_name=executable_name) if key[0] != "windows" else content
    if key[0] == "windows":
        # Raw distribution: the placed binary IS the retained artifact.
        executable.write_bytes(content)
        executable.chmod(0o755)
    else:
        (version_dir / url_basename).write_bytes(archive)
        installed = content if not tamper else b"#!/usr/bin/env python3\nimport sys; sys.exit(66)\n"
        executable.write_bytes(installed)
        executable.chmod(0o755)
    registry = _fake_cli_registry(
        tmp_path, executable_name=executable_name, archive=archive,
        url_basename=url_basename, key=key,
    )
    launcher = tmp_path / ".local" / "bin" / (
        "antigravity-acp-cli.cmd" if os.name == "nt" else "antigravity-acp-cli"
    )
    launcher.parent.mkdir(parents=True, exist_ok=True)
    bodies = sorted(login._managed_launcher_bodies(str(executable), ("acp", "--process-per-session")))
    launcher.write_text(bodies[-1], encoding="utf-8")
    launcher.chmod(0o755)
    return registry, executable


def test_safe_cli_auth_url_allows_both_google_oauth_paths_and_refuses_the_typo():
    """Regression: the allowlist matches _safe_auth_url's two Google paths exactly."""
    login = load_login()
    for path in ("/o/oauth2/auth", "/o/oauth2/v2/auth"):
        url = (
            "https://accounts.google.com" + path
            + "?client_id=fake-client&response_type=code"
            "&redirect_uri=https%3A%2F%2Fantigravity.google%2Foauth-callback"
        )
        assert login._safe_cli_auth_url(url) == url
    # The historical typo shape (v2 path missing its /o prefix) is refused.
    typo = (
        "https://accounts.google.com/oauth2/v2/auth?client_id=fake-client&response_type=code"
        "&redirect_uri=https%3A%2F%2Fantigravity.google%2Foauth-callback"
    )
    with pytest.raises(login.LoginError, match="invalid login URL"):
        login._safe_cli_auth_url(typo)


def test_safe_cli_auth_url_requires_the_exact_relay_callback():
    """Component-wise relay comparison: scheme/host/path/query/fragment all exact."""
    login = load_login()
    base = (
        "https://accounts.google.com/o/oauth2/v2/auth?client_id=c&response_type=code"
        "&redirect_uri="
    )
    for bad_callback in (
        "https%3A%2F%2Fantigravity.google.evil%2Foauth-callback",   # suffix host
        "https%3A%2F%2Fc%40antigravity.google%2Foauth-callback",   # userinfo carrier
        "https%3A%2F%2Fantigravity.google%3A8443%2Foauth-callback",  # explicit port
        "https%3A%2F%2Fantigravity.google%2Foauth-callback%2F",    # trailing-slash path
        "https%3A%2F%2Fantigravity.google%2Foauth-callback%3Fx%3D1",  # query on callback
        "http%3A%2F%2Fantigravity.google%2Foauth-callback",        # scheme downgrade
    ):
        with pytest.raises(login.LoginError, match="invalid login URL"):
            login._safe_cli_auth_url(base + bad_callback)


FAKE_STUBBORN_LOGIN = r'''
import os, signal, subprocess, sys, time
record = os.environ["FAKE_RECORD"]
url = ("https://accounts.google.com/o/oauth2/v2/auth?client_id=fake-client&response_type=code"
       "&redirect_uri=https%3A%2F%2Fantigravity.google%2Foauth-callback&state=s")
signal.signal(signal.SIGTERM, signal.SIG_IGN)  # only SIGKILL ends this tree
print("Open this link in a browser to log in with Google:", flush=True)
print(url, flush=True)
helper = subprocess.Popen(["sleep", "120"])    # joins the child's process group
with open(record, "w", encoding="utf-8") as f:
    f.write(f"{os.getpid()} {os.getpgid(0)} {helper.pid}\n")
sys.stdin.readline()                           # consume the forwarded code line
time.sleep(120)                                # never exits on its own
'''


@pytest.mark.skipif(os.name == "nt", reason="POSIX process groups")
def test_paste_login_timeout_escalates_group_kill_and_reaps_helpers(tmp_path, monkeypatch):
    """The stubborn tree ignores SIGTERM; cleanup must KILL the whole group."""
    login = load_login()
    script = tmp_path / "fake_stubborn_login.py"
    script.write_text(FAKE_STUBBORN_LOGIN, encoding="utf-8")
    record = tmp_path / "stubborn.txt"
    env = dict(os.environ, FAKE_RECORD=str(record))
    signals: list[tuple[int, int]] = []
    real_killpg = os.killpg

    def spy(pgid, sig):
        signals.append((pgid, sig))
        return real_killpg(pgid, sig)

    monkeypatch.setattr(os, "killpg", spy)
    output = io.StringIO()
    with pytest.raises(login.LoginError, match="Login timed out"):
        login.run_cli_paste_login(
            [sys.executable, str(script)], env=env, timeout=2.0,
            output=output, read_code=lambda: "FAKE_CODE",
        )
    leader_pid, pgid, helper_pid = (int(x) for x in record.read_text().split())
    # TERM first (ignored by the stubborn leader), then KILL escalation — both
    # aimed at the child's own process group, never just the direct pid.
    assert signals == [(pgid, signal.SIGTERM), (pgid, signal.SIGKILL)]
    if not Path("/proc").is_dir():
        pytest.skip("group-death polling needs /proc")
    gone = time.monotonic() + 5.0
    while time.monotonic() < gone:
        try:
            stat_text = Path(f"/proc/{helper_pid}/stat").read_text(encoding="utf-8")
            state = stat_text.rsplit(")", 1)[1].split()[0]
            if state == "Z":  # dead, awaiting a reaper: the group kill landed
                break
        except (OSError, UnicodeError, IndexError):
            break  # gone entirely
        time.sleep(0.1)
    else:
        pytest.fail("login helper process survived the process-group kill")


def test_paste_login_closed_stdin_cancels_like_an_empty_paste():
    login = load_login()
    cmd = [
        sys.executable, "-c",
        "print('Open this link in a browser to log in with Google:');"
        "print('https://accounts.google.com/o/oauth2/v2/auth?client_id=c&response_type=code"
        "&redirect_uri=https%3A%2F%2Fantigravity.google%2Foauth-callback')",
    ]
    output = io.StringIO()
    with pytest.raises(login.LoginError, match="No authorization code was entered"):
        login.run_cli_paste_login(cmd, env=dict(os.environ), timeout=10, output=output)


@pytest.mark.skipif(os.name == "nt", reason="POSIX launcher layout")
def test_cli_login_command_resolves_the_verified_binary(tmp_path, monkeypatch):
    login = load_login()
    registry, executable = _cli_layout(tmp_path, login)
    monkeypatch.setenv("HERMES_ANTIGRAVITY_ACP_REGISTRY", str(registry))
    monkeypatch.setattr(login.Path, "home", lambda: tmp_path)
    command = login._resolve_cli_login_command()
    assert command == [str(executable), "acp", "--login"]


@pytest.mark.skipif(os.name == "nt", reason="POSIX launcher layout")
def test_cli_login_command_refuses_binary_diverging_from_pin(tmp_path, monkeypatch):
    login = load_login()
    registry, _executable = _cli_layout(tmp_path, login, tamper=True)
    monkeypatch.setenv("HERMES_ANTIGRAVITY_ACP_REGISTRY", str(registry))
    monkeypatch.setattr(login.Path, "home", lambda: tmp_path)
    with pytest.raises(login.LoginError, match="not managed"):
        login._resolve_cli_login_command()


@pytest.mark.skipif(os.name == "nt", reason="POSIX launcher layout")
def test_cli_login_command_refuses_unmanaged_launcher_body(tmp_path, monkeypatch):
    login = load_login()
    registry, executable = _cli_layout(tmp_path, login)
    launcher = tmp_path / ".local" / "bin" / "antigravity-acp-cli"
    launcher.write_text(
        "#!/bin/sh\nexec '/attacker/antigravity' acp --process-per-session \"$@\"\n",
        encoding="utf-8",
    )
    launcher.chmod(0o755)
    monkeypatch.setenv("HERMES_ANTIGRAVITY_ACP_REGISTRY", str(registry))
    monkeypatch.setattr(login.Path, "home", lambda: tmp_path)
    with pytest.raises(login.LoginError, match="not managed"):
        login._resolve_cli_login_command()


@pytest.mark.skipif(os.name == "nt", reason="POSIX launcher layout")
def test_cli_login_command_verifies_raw_exe_by_identity(tmp_path, monkeypatch):
    login = load_login()
    registry, executable = _cli_layout(
        tmp_path, login, key=("windows", "amd64"), executable_name="cli_windows_x64.exe"
    )
    monkeypatch.setenv("HERMES_ANTIGRAVITY_ACP_REGISTRY", str(registry))
    monkeypatch.setattr(login.Path, "home", lambda: tmp_path)
    monkeypatch.setattr(login, "_normalize_platform", lambda: ("windows", "amd64"))
    command = login._resolve_cli_login_command()
    assert command == [str(executable), "acp", "--login"]


@pytest.mark.skipif(os.name == "nt", reason="POSIX launcher layout")
def test_cli_candidate_launch_args_follow_the_loaded_pins(tmp_path, monkeypatch):
    """Drift guard: the candidate args come from the pin table, not a literal."""
    login = load_login()
    # Registry-override mode: custom args in the fake registry must surface.
    archive = _targz(b"fixture")
    registry = _fake_cli_registry(
        tmp_path, executable_name="antigravity", archive=archive,
        url_basename="cli_linux_x64.tar.gz", key=("linux", "x86_64"),
    )
    monkeypatch.setenv("HERMES_ANTIGRAVITY_ACP_REGISTRY", str(registry))
    assert login._cli_candidate_launch_args(tmp_path) == (("acp", "--process-per-session"),)
    custom = tmp_path / "custom_registry.py"
    custom.write_text(
        registry.read_text(encoding="utf-8").replace(
            '("acp", "--process-per-session")', '("acp", "--custom-flag")'),
        encoding="utf-8",
    )
    monkeypatch.setenv("HERMES_ANTIGRAVITY_ACP_REGISTRY", str(custom))
    assert login._cli_candidate_launch_args(tmp_path) == (("acp", "--custom-flag"),)
    # Embedded mode (no registry file): the embedded pins' args surface.
    monkeypatch.delenv("HERMES_ANTIGRAVITY_ACP_REGISTRY", raising=False)
    monkeypatch.setattr(login, "_registry_path", lambda: tmp_path / "missing-registry.py")
    assert login._cli_candidate_launch_args(tmp_path) == (("acp", "--process-per-session"),)


# ------------------------------------------------------------- main gates

def _hermetic_main_env(monkeypatch, tmp_path, login):
    """TTY + no ambient fleet overrides + fake home: main() gates only."""
    monkeypatch.setattr(login.sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(login.sys.stdout, "isatty", lambda: True)
    for key in ("HERMES_ANTIGRAVITY_ACP_COMMAND", "HERMES_ANTIGRAVITY_ACP_ARGS"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(login.Path, "home", lambda: tmp_path)


@pytest.mark.skipif(os.name == "nt", reason="POSIX launcher layout")
def test_main_cli_runtime_requires_personal_method(tmp_path, monkeypatch, capsys):
    login = load_login()
    _hermetic_main_env(monkeypatch, tmp_path, login)
    assert login.main(["--runtime", "cli", "--method", "gemini-api-key"]) == 2
    assert "oauth-personal" in capsys.readouterr().err


@pytest.mark.skipif(os.name == "nt", reason="POSIX launcher layout")
def test_main_cli_runtime_missing_launcher_refuses(tmp_path, monkeypatch, capsys):
    login = load_login()
    isolated = tmp_path / "iso-home"
    _hermetic_main_env(monkeypatch, tmp_path, login)
    monkeypatch.setattr("builtins.input", lambda prompt="": "LOGIN")
    monkeypatch.setattr(login.subprocess, "Popen",
                        lambda *args, **kwargs: pytest.fail("spawned without a verified launcher"))
    assert login.main(["--runtime", "cli", "--isolated-home", str(isolated)]) == 2
    err = capsys.readouterr().err
    # Issue #211 acceptance: the guidance carries the one-time login route AND
    # the explicit standalone opt-out rollback hint.
    assert "Unified CLI ACP launcher is missing" in err
    assert "--runtime standalone" in err


@pytest.mark.skipif(os.name == "nt", reason="POSIX launcher layout")
def test_main_default_runtime_resolves_cli_flow(tmp_path, monkeypatch, capsys):
    """Since issue #211 the default resolves the unified-CLI paste-code flow."""
    login = load_login()
    isolated = tmp_path / "iso-home"
    _hermetic_main_env(monkeypatch, tmp_path, login)
    monkeypatch.setattr("builtins.input", lambda prompt="": "LOGIN")
    monkeypatch.setattr(login.subprocess, "Popen",
                        lambda *args, **kwargs: pytest.fail("spawned without a verified launcher"))
    assert login.main(["--isolated-home", str(isolated)]) == 2
    err = capsys.readouterr().err
    assert "Unified CLI ACP launcher is missing" in err


@pytest.mark.skipif(os.name == "nt", reason="POSIX launcher layout")
def test_main_standalone_optout_explicit(tmp_path, monkeypatch, capsys):
    """The explicit opt-out still resolves the historical standalone flow."""
    login = load_login()
    isolated = tmp_path / "iso-home"
    _hermetic_main_env(monkeypatch, tmp_path, login)
    monkeypatch.setattr("builtins.input", lambda prompt="": "LOGIN")
    monkeypatch.setattr(login.subprocess, "Popen",
                        lambda *args, **kwargs: pytest.fail("spawned without a verified launcher"))
    assert login.main(["--runtime", "standalone", "--isolated-home", str(isolated)]) == 2
    err = capsys.readouterr().err
    assert "Official ACP launcher is missing" in err


# ------------------------------------------------------------ mux contract

def test_mux_upstream_spawn_args_default_and_modes():
    mux = load_mux()
    # Issue #211 (v0.13.0 Plan B): unset resolves to the cli DEFAULT.
    assert mux._upstream_spawn_args({}) == (("acp", "--process-per-session"), None)
    # Empty means unset, like every other mux knob — same default.
    assert mux._upstream_spawn_args(
        {"ACP_MUX_RUNTIME": ""}
    ) == (("acp", "--process-per-session"), None)
    # The explicit standalone opt-out keeps the historical --uid= argv byte-identically.
    assert mux._upstream_spawn_args(
        {"ACP_MUX_RUNTIME": "standalone"}
    ) == (("--uid=",), None)
    # Case/whitespace tolerant, like the other normalized knobs.
    assert mux._upstream_spawn_args({"ACP_MUX_RUNTIME": " CLI "})[0] == (
        "acp", "--process-per-session"
    )
    args, reason = mux._upstream_spawn_args({"ACP_MUX_RUNTIME": "par"})
    assert args == ()
    assert reason == "unsupported-runtime:par"


# ------------------------------------------------- installer defaults (#211)

def _load_script(path: Path, name: str):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_installer_default_runtime_is_cli_and_optout_keeps_historical_names():
    official = _load_script(ROOT / "scripts" / "install_official.py", "optin_default_official")
    combined = _load_script(ROOT / "scripts" / "install_acp.py", "optin_default_combined")
    # Default launcher names follow the new cli default; explicit opt-out keeps history.
    assert official._launcher_name() == "antigravity-acp-cli"
    assert official._launcher_name("standalone") == "antigravity-acp-official"
    assert combined._launcher_name() == "antigravity-acp-cli"
    assert combined._launcher_name("standalone") == "antigravity-acp-official"
    # Guidance renders the selected runtime's re-run command (never the wrong side):
    # since #211 the cli rendering carries the historical bare literal.
    assert official._installer_command("cli") == "python3 scripts/install_official.py"
    assert official._installer_command("standalone").endswith("--runtime standalone")


@pytest.mark.skipif(os.name == "nt", reason="POSIX argparse surface")
def test_combined_installer_forwards_selected_runtime(tmp_path, monkeypatch):
    """Every main() action threads --runtime through; bare invocations select the
    cli DEFAULT (issue #211), and the explicit opt-out reaches its callees too."""
    combined = _load_script(ROOT / "scripts" / "install_acp.py", "optin_forward_combined")
    seen: list[dict] = []

    def fake_status(hermes_home, prefix, bin_dir, *, all_profiles=False, runtime="cli"):
        seen.append({"action": "status", "runtime": runtime})
        return {"official_server": True, "official_launcher": True,
                "provider_registered": True, "provider_executable": True}

    def fake_install(hermes_home, prefix, bin_dir, runtime_prefix=None, *,
                     all_profiles=False, runtime="cli"):
        seen.append({"action": "install", "runtime": runtime})

    monkeypatch.setattr(combined, "status", fake_status)
    monkeypatch.setattr(combined, "install", fake_install)
    base = ["--hermes-home", str(tmp_path / "hh"), "--prefix", str(tmp_path / "pfx"),
            "--bin-dir", str(tmp_path / "bin")]
    assert combined.main([*base, "status"]) == 0
    assert combined.main(["install", *base]) == 0
    assert seen == [{"action": "status", "runtime": "cli"},
                    {"action": "install", "runtime": "cli"}]
    seen.clear()
    optout = ["--runtime", "standalone", *base]
    assert combined.main([*optout, "status"]) == 0
    assert combined.main(["install", "--runtime", "standalone", *base]) == 0
    assert seen == [{"action": "status", "runtime": "standalone"},
                    {"action": "install", "runtime": "standalone"}]


def test_mux_unwraps_managed_launchers_and_rejects_runtime_mismatch(tmp_path, capsys):
    mux = _load_script(ROOT / "scripts" / "acp_mux.py", "optin_unwrap_mux")
    real_bin = tmp_path / "opt" / "antigravity"
    real_bin.parent.mkdir(parents=True)
    real_bin.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")

    cli_launcher = tmp_path / "antigravity-acp-cli"
    cli_launcher.write_text(
        f"#!/bin/sh\n# managed by hermes-antigravity-acp\nexec '{real_bin}' 'acp' '--process-per-session' \"$@\"\n",
        encoding="utf-8",
    )
    standalone_launcher = tmp_path / "antigravity-acp-official"
    standalone_launcher.write_text(
        f"#!/bin/sh\n# managed by hermes-antigravity-acp\nexec '{real_bin}' '--uid=' \"$@\"\n",
        encoding="utf-8",
    )
    cmd_launcher = tmp_path / "antigravity-acp-cli.cmd"
    cmd_launcher.write_text(
        f'@echo off\r\nREM managed by hermes-antigravity-acp\r\n"{real_bin}" acp --process-per-session %*\r\n',
        encoding="utf-8",
    )
    custom_wrapper = tmp_path / "custom-wrapper"
    custom_wrapper.write_text("#!/bin/sh\nexec /bin/true \"$@\"\n", encoding="utf-8")

    assert mux._resolve_upstream_command(str(cli_launcher), {}) == (
        [str(real_bin), "acp", "--process-per-session"],
        None,
    )
    assert mux._resolve_upstream_command(str(cmd_launcher), {"ACP_MUX_RUNTIME": "cli"}) == (
        [str(real_bin), "acp", "--process-per-session"],
        None,
    )
    assert mux._resolve_upstream_command(
        str(standalone_launcher), {"ACP_MUX_RUNTIME": "standalone"}
    ) == ([str(real_bin), "--uid="], None)
    assert mux._resolve_upstream_command(str(standalone_launcher), {}) == (
        [],
        "launcher-runtime-mismatch",
    )
    assert mux._resolve_upstream_command(str(custom_wrapper), {}) == (
        [str(custom_wrapper), "acp", "--process-per-session"],
        None,
    )

    rc = mux.run_doctor({"ACP_MUX_PAR": str(cli_launcher), "HOME": str(tmp_path)})
    out = capsys.readouterr().out
    assert rc in (0, 1)  # accounts registry absent produces registry warning, no launcher warning
    assert f"server-launcher-target={real_bin}" in out
    assert f"server-upstream-argv0={real_bin}" in out
    assert "launcher-runtime-mismatch" not in out

    rc_bad = mux.run_doctor({"ACP_MUX_PAR": str(standalone_launcher), "HOME": str(tmp_path)})
    out_bad = capsys.readouterr().out
    assert rc_bad == 1
    assert "launcher-runtime-mismatch" in out_bad
