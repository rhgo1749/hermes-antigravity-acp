#!/usr/bin/env python3
"""Install and verify the official ACP server plus the generic Hermes provider.

This path is user-scoped and does not use Docker, sudo, account muxes, or private
profile/policy deployment wrappers. It manages only the versioned official server,
its launcher, and the provider code under the selected Hermes home.

Boundary: the official server lifecycle is independent of provider
registration — installing, updating, verifying, or deleting the server never
touches catalog-managed plugin bytes, and the provider step refuses to overwrite
catalog-managed or unverifiable provider directories before writing anything.
The server is never downloaded or self-updated while Hermes loads ``plugin.yaml``.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(SCRIPTS))

import deploy_hermes_profiles as provider_installer  # noqa: E402
import install_official as official_installer  # noqa: E402
from antigravity_acp.registry import CLI_VERSION, VERSION  # noqa: E402


DEFAULT_PREFIX = Path.home() / ".local" / "opt" / "antigravity-acp"
DEFAULT_BIN_DIR = Path.home() / ".local" / "bin"
DEFAULT_HERMES_HOME = provider_installer._default_hermes_home(sys.platform, os.environ, Path.home())
PROBE = SCRIPTS / "acp_probe.py"

# Diagnostics NEVER echo raw server stderr. That text is NOT trusted: a server
# stuck in a login/headless-auth wait can print live credentials in shapes no
# fixed scrubber can exhaustively anticipate, so echoing even a "redacted" tail
# keeps raw untrusted text in the default error path. The default diagnostic
# carries only a deterministic, non-reversible summary — counts, a sha256
# fingerprint for correlation, and which credential-shape CLASS names were
# observed (never values). Operators who need raw output run the named manual
# probe under their own control.
_CREDENTIAL_SHAPES = (
    (
        "token-assignment",
        re.compile(
            r"(?i)\b(access[_ -]?token|refresh[_ -]?token|id[_ -]?token|api[_ -]?key|"
            r"client[_ -]?secret|oauth[_ -]?token)\b\s*[:=]"
        ),
    ),
    ("authorization-header", re.compile(r"(?i)\bauthorization\b\s*[:=]")),
    ("bearer-token", re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/-]{6,}={0,2}")),
    ("oauth-url", re.compile(r"(?i)https?://[^\s]*(?:accounts\.google\.com|oauth)[^\s]*")),
    ("google-access-token-prefix", re.compile(r"\bya29\.[A-Za-z0-9._-]{4,}")),
    ("google-api-key-prefix", re.compile(r"\bAIza[0-9A-Za-z_-]{20,}")),
    ("github-token-prefix", re.compile(r"\bgh[opurs]_[A-Za-z0-9]{20,}")),
    ("pem-private-key", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
    ("cookie-header", re.compile(r"(?i)\bcookie\b\s*[:=]")),
)


def _server_stderr_summary(text: str) -> str:
    """Non-echoing, non-reversible summary of untrusted server stderr.

    Deterministic for identical input; bounded; contains no substring of the
    server's output beyond fixed class names and the fingerprint.
    """
    raw = (text or "").encode("utf-8", "replace")
    decoded = raw.decode("utf-8", "replace")
    lines = [line for line in decoded.splitlines() if line.strip()]
    observed = sorted(
        name
        for name, pattern in _CREDENTIAL_SHAPES
        if any(pattern.search(line) for line in lines)
    )
    return (
        "server stderr suppressed (untrusted text is never echoed; "
        "credential-shaped material may be live): "
        f"{len(lines)} line(s), {len(raw)} byte(s), "
        f"sha256={hashlib.sha256(raw).hexdigest()[:16]}; "
        f"credential-shape classes observed: {', '.join(observed) if observed else 'none'}"
    )


def _launcher_name(runtime: str = "cli") -> str:
    # Issue #211 (v0.13.0 Plan B): the default name follows the new cli default;
    # the explicit standalone opt-out keeps its historical launcher name.
    stem = "antigravity-acp-official" if runtime == "standalone" else "antigravity-acp-cli"
    return stem + ".cmd" if os.name == "nt" else stem


def _provider_command(bin_dir: Path, *, require_existing: bool, runtime: str = "cli") -> str:
    override = os.environ.get("HERMES_ANTIGRAVITY_ACP_COMMAND", "").strip()
    override_has_path = False
    if override:
        command = override
        has_path = os.sep in command or (os.altsep is not None and os.altsep in command)
        override_has_path = has_path
        if has_path:
            resolved = Path(command).expanduser().resolve()
            command = str(resolved)
            executable = command if resolved.is_file() else None
        else:
            executable = shutil.which(command)
    else:
        launcher = bin_dir.expanduser().resolve() / _launcher_name(runtime)
        default_launcher = (Path.home() / ".local" / "bin" / _launcher_name(runtime)).resolve()
        if launcher == default_launcher:
            command = str(launcher)
            executable = command if launcher.is_file() else command
        else:
            command = _launcher_name(runtime).removesuffix(".cmd")
            executable = shutil.which(command)
    if require_existing:
        if not executable or not Path(executable).is_file():
            raise RuntimeError(
                "provider launcher is not executable from Hermes (failure "
                f"class: PATH misconfiguration or missing {runtime}-runtime launcher); add "
                "~/.local/bin to the Hermes process PATH or set "
                "HERMES_ANTIGRAVITY_ACP_COMMAND to the installed launcher "
                "path; run 'python3 scripts/install_acp.py install' if the "
                f"launcher was never installed (the unified CLI {CLI_VERSION} runtime is "
                "the default since v0.13.0; pass --runtime standalone only for "
                "the pinned-standalone opt-out lane)"
            )
        if os.name != "nt" and not os.access(executable, os.X_OK):
            raise RuntimeError(
                f"provider launcher {executable} is not executable; re-run "
                "'python3 scripts/install_acp.py install' or restore the "
                "executable bit on that launcher"
            )
    elif not executable and not override_has_path:
        raise RuntimeError(
            "custom bin directory is not on PATH; set HERMES_ANTIGRAVITY_ACP_COMMAND "
            "before installing"
        )
    return command


def _provider_status(
    hermes_home: Path,
    *,
    all_profiles: bool = False,
) -> tuple[bool, list[str]]:
    try:
        targets = provider_installer.homes(
            hermes_home.expanduser(), all_profiles=all_profiles
        )
        problems = provider_installer.verify(
            hermes_home.expanduser(), allow_missing=True, all_profiles=all_profiles
        )
    except (OSError, ValueError):
        return False, []
    present = all(
        (profile_home / "plugins" / "model-providers" / provider_installer.PROVIDER / "plugin.yaml").is_file()
        for _, profile_home in targets
    )
    return present and not problems, problems


# Issue #214 preflight constants. The basename pattern mirrors the plugin-side
# mux component contract (`replay/acp_transport.py::_MUX_COMPONENT_BASENAME_RE`);
# the body marker is the static capability check for declared CLI runtime env:
# a current bundle's sibling daemon body references ``ACP_MUX_RUNTIME``, while a
# stale pre-CLI copy does not — detectable without spawning anything.
MUX_BASENAME_RE = re.compile(r"(?:^|[-_])mux(?:\.py)?$", re.IGNORECASE)
MUX_CLI_BODY_MARKER = "ACP_MUX_RUNTIME"


def _iter_launch_config_pins(hermes_home: Path, *, all_profiles: bool):
    """Yield ``(label, declared_dict)`` for every readable ``launch_config.json`` pin."""
    try:
        targets = provider_installer.homes(hermes_home.expanduser(), all_profiles=all_profiles)
    except (OSError, ValueError):
        return
    for label, profile_home in targets:
        config_path = (
            profile_home
            / "plugins"
            / "model-providers"
            / provider_installer.PROVIDER
            / provider_installer.LAUNCH_CONFIG_FILE
        )
        if not config_path.is_file():
            continue
        try:
            declared = json.loads(config_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue  # malformed pins are surfaced by registration verification
        if isinstance(declared, dict):
            yield label, declared


def stale_launcher_report(hermes_home: Path, *, all_profiles: bool = True) -> dict[str, list[str]]:
    """Read-only issue #214 preflight over every pinned ``process_command``.

    Credential-free and network-free (no spawn, no auth reads): each absolute
    pin is compared against other same-basename copies found on ``PATH``, and a
    mux-shaped pin declaring ``ACP_MUX_RUNTIME=cli`` must have a sibling daemon
    body containing the runtime marker.  ``duplicates`` are hygiene warnings;
    stale bodies behind a declared CLI pin fail loudly in :func:`verify`.
    """
    duplicates: list[str] = []
    stale_bodies: list[str] = []
    seen_warnings: set[str] = set()
    path_dirs = [d for d in os.environ.get("PATH", "").split(os.pathsep) if d]
    for label, declared in _iter_launch_config_pins(hermes_home, all_profiles=all_profiles):
        pin = str(declared.get("process_command") or "").strip()
        if not pin or not os.path.isabs(pin):
            continue  # bare/env-configured commands resolve through their own contracts
        env = declared.get("env")
        declared_runtime = (
            str(env.get("ACP_MUX_RUNTIME", "")).strip().lower() if isinstance(env, dict) else ""
        )
        pin_name = os.path.basename(pin)
        pin_real = os.path.normcase(os.path.realpath(pin))
        for directory in path_dirs:
            candidate = os.path.join(directory, pin_name)
            if not os.path.isfile(candidate):  # isfile follows symlinks; missing/dangling skipped
                continue
            if os.path.normcase(os.path.realpath(candidate)) == pin_real:
                continue  # the pinned target itself (or an alias resolving to it)
            line = (
                f"{label}: PATH copy {candidate} shares the pinned launcher's basename "
                f"({pin_name}) but resolves to a different file than {pin}. Under split-service "
                f"HOME/PATH layouts this is usually an old symlink or stale bundle copy — do not "
                f"delete it blindly: first confirm which copy PATH actually resolves first, then "
                f"replace the duplicate with a symlink to the pinned target (or remove it once "
                f"nothing needs it), and re-check the service's effective HOME/PATH before any "
                f"cleanup (full procedure in docs/mux-packaging.md)"
            )
            if line not in seen_warnings:
                seen_warnings.add(line)
                duplicates.append(line)
        if MUX_BASENAME_RE.search(pin_name.lower()) and declared_runtime == "cli":
            body_path = Path(pin).resolve().parent / "acp_mux.py"
            try:
                body_text = (
                    body_path.read_text(encoding="utf-8", errors="replace")
                    if body_path.is_file()
                    else ""
                )
            except OSError:
                body_text = ""
            if MUX_CLI_BODY_MARKER not in body_text:
                stale_bodies.append(
                    f"{label}: pinned mux launcher {pin} declares ACP_MUX_RUNTIME=cli but the "
                    f"sibling daemon body {body_path} does not contain '{MUX_CLI_BODY_MARKER}' "
                    "support — a stale pre-CLI bundle copy; remove or replace it "
                    "(see docs/mux-packaging.md)"
                )
    return {"duplicates": duplicates, "stale_bodies": stale_bodies}


_VERSION_DIR_RE = re.compile(r"^\d+\.\d+(?:\.\d+)?$")


def _managed_launcher_target(path: Path) -> str | None:
    """Return the wrapped binary path when *path* is an installer-managed launcher."""
    if not path.is_file():
        return None
    try:
        raw = path.read_bytes()[:4096]
    except OSError:
        return None
    if b"\x00" in raw:
        return None
    try:
        lines = raw.decode("utf-8").replace("\r\n", "\n").splitlines()
    except UnicodeDecodeError:
        return None
    if len(lines) != 3:
        return None
    if lines[0] == "#!/bin/sh" and lines[1] == "# managed by hermes-antigravity-acp":
        try:
            tokens = shlex.split(lines[2])
        except ValueError:
            return None
        if len(tokens) >= 3 and tokens[0] == "exec" and tokens[-1] == "$@" and tokens[1]:
            return tokens[1]
    elif lines[0].lower() == "@echo off" and lines[1] == "REM managed by hermes-antigravity-acp":
        try:
            tokens = shlex.split(lines[2], posix=False)
        except ValueError:
            return None
        if len(tokens) >= 2 and tokens[-1] == "%*":
            target = tokens[0]
            if len(target) >= 2 and target[0] == '"' and target[-1] == '"':
                target = target[1:-1]
            if target:
                return target
    return None


def stale_par_pins_report(
    hermes_home: Path,
    *,
    bin_dir: Path = DEFAULT_BIN_DIR,
    all_profiles: bool = True,
) -> list[str]:
    """Detect missing or stale version-pinned ``env.ACP_MUX_PAR`` entries."""
    findings: list[str] = []
    seen: set[str] = set()
    for label, declared in _iter_launch_config_pins(hermes_home, all_profiles=all_profiles):
        env = declared.get("env")
        if not isinstance(env, dict):
            continue
        par = str(env.get("ACP_MUX_PAR") or "").strip()
        if not par:
            continue
        declared_runtime = str(env.get("ACP_MUX_RUNTIME") or "").strip().lower() or "cli"
        if declared_runtime not in ("cli", "standalone"):
            continue
        expected_version = VERSION if declared_runtime == "standalone" else CLI_VERSION
        recommended_launcher = bin_dir.expanduser() / _launcher_name(declared_runtime)
        par_path = Path(par).expanduser()
        target = _managed_launcher_target(par_path)
        if target is not None:
            target_path = Path(target).expanduser()
            if not target_path.exists():
                line = (
                    f"{label}: env.ACP_MUX_PAR managed launcher {par} points to missing binary "
                    f"{target}; re-run 'python3 scripts/install_acp.py install' or remove "
                    "env.ACP_MUX_PAR"
                )
            elif (
                _VERSION_DIR_RE.match(target_path.parent.name)
                and target_path.parent.name != expected_version
            ):
                line = (
                    f"{label}: env.ACP_MUX_PAR managed launcher {par} points to stale version "
                    f"{target_path.parent.name} (expected {expected_version} for runtime "
                    f"{declared_runtime}); re-run 'python3 scripts/install_official.py install "
                    f"--runtime {declared_runtime}'"
                )
            else:
                continue
        elif not par_path.exists():
            line = (
                f"{label}: env.ACP_MUX_PAR points to missing path {par}; remove env.ACP_MUX_PAR "
                f"or point it to versionless launcher {recommended_launcher}"
            )
        elif (
            _VERSION_DIR_RE.match(par_path.parent.name)
            and par_path.parent.name != expected_version
        ):
            line = (
                f"{label}: env.ACP_MUX_PAR pins stale version {par_path.parent.name} ({par}) "
                f"while current {declared_runtime} version is {expected_version}; remove "
                f"env.ACP_MUX_PAR or point it to versionless launcher {recommended_launcher}"
            )
        else:
            continue
        if line not in seen:
            seen.add(line)
            findings.append(line)
    return findings


def install(
    hermes_home: Path,
    prefix: Path,
    bin_dir: Path,
    runtime_prefix: Path | None = None,
    *,
    all_profiles: bool = False,
    runtime: str = "cli",
) -> None:
    """Install/update the pinned server and provider idempotently."""
    _provider_command(bin_dir, require_existing=False, runtime=runtime)
    hermes_home = hermes_home.expanduser()
    if hermes_home.is_symlink():
        raise ValueError("Refusing a symlinked Hermes home")
    hermes_home = hermes_home.resolve()
    hermes_home.mkdir(parents=True, exist_ok=True)
    official_installer.install(prefix, bin_dir, runtime_prefix, runtime=runtime)
    provider_installer.install(
        provider_installer.SOURCE,
        hermes_home,
        apply=True,
        files=provider_installer.REQUIRED,
        all_profiles=all_profiles,
    )
    installed, problems = _provider_status(hermes_home, all_profiles=all_profiles)
    if not installed:
        detail = "; ".join(problems[:5]) if problems else "provider files are missing"
        raise RuntimeError(
            f"provider registration verification failed after install: {detail}. "
            "Re-run 'python3 scripts/install_acp.py install'; if it repeats, "
            "inspect the provider tree under the selected Hermes home's "
            "plugins/model-providers directory"
        )
    _provider_command(bin_dir, require_existing=True, runtime=runtime)


def delete(
    hermes_home: Path,
    prefix: Path,
    bin_dir: Path,
    *,
    all_profiles: bool = False,
    runtime: str = "cli",
) -> list[str]:
    """Delete the standalone provider projections and the pinned server.

    Provider directories are removed only when this installer owns them;
    catalog-managed and unverifiable installs are refused untouched (use
    ``hermes plugins remove``). Nothing else in the Hermes home — config,
    credentials, account registries, sessions — is in scope.
    """
    hermes_home = hermes_home.expanduser()
    if hermes_home.is_symlink():
        raise ValueError("Refusing a symlinked Hermes home")
    hermes_home = hermes_home.resolve()
    reports: list[str] = []
    if hermes_home.is_dir():
        reports.extend(
            provider_installer.uninstall(hermes_home, all_profiles=all_profiles)
        )
    else:
        reports.append(f"nothing to delete (hermes home absent): {hermes_home}")
    for path in official_installer.uninstall(prefix, bin_dir, runtime=runtime):
        reports.append(f"removed: {path}")
    return reports


def status(
    hermes_home: Path,
    prefix: Path,
    bin_dir: Path,
    *,
    all_profiles: bool = False,
    runtime: str = "cli",
) -> dict[str, bool]:
    server = official_installer.status(prefix, bin_dir, runtime=runtime)
    provider_registered, _ = _provider_status(
        hermes_home.expanduser(), all_profiles=all_profiles
    )
    try:
        _provider_command(bin_dir, require_existing=True, runtime=runtime)
        executable_available = True
    except (OSError, RuntimeError):
        executable_available = False
    return {
        "official_server": server["server_installed"],
        "official_launcher": server["launcher_available"],
        "provider_registered": provider_registered,
        "provider_executable": executable_available,
    }


def _load_installed_plugin_launchers(plugin_dir: Path) -> list[tuple[str, str, tuple[str, ...]]]:
    """Load an installed plugin tree and read its profiles' launch pairs.

    This exercises the code Hermes will actually import — including the
    shared launcher resolver at profile-construction time — instead of
    trusting the installer's own launcher calculation. A load failure is
    a verification failure: a plugin that cannot be imported cannot be
    trusted to spawn the right server.
    """
    import importlib.util
    import types
    import uuid

    registered: list[object] = []

    class _StubProfile:
        def __init__(self, **kwargs: object) -> None:
            self.__dict__.update(kwargs)

    saved = {name: sys.modules.get(name) for name in ("providers", "providers.base")}
    providers_mod = types.ModuleType("providers")
    providers_mod.register_provider = registered.append  # type: ignore[attr-defined]
    providers_mod.list_providers = lambda: []  # type: ignore[attr-defined]
    providers_base_mod = types.ModuleType("providers.base")
    providers_base_mod.ProviderProfile = _StubProfile  # type: ignore[attr-defined]
    sys.modules["providers"] = providers_mod
    sys.modules["providers.base"] = providers_base_mod

    module_name = f"installed_antigravity_acp_verify_{uuid.uuid4().hex}"
    spec = importlib.util.spec_from_file_location(
        module_name,
        plugin_dir / "__init__.py",
        submodule_search_locations=[str(plugin_dir)],
    )
    if spec is None or spec.loader is None:
        raise RuntimeError(
            f"installed plugin launcher verification failed: cannot load {plugin_dir}"
        )
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    previous_dont_write = sys.dont_write_bytecode
    sys.dont_write_bytecode = True  # verify() is read-only: no __pycache__ writes
    try:
        spec.loader.exec_module(module)
    except Exception as exc:  # noqa: BLE001 - any load failure fails verification
        raise RuntimeError(
            "installed plugin launcher verification failed: plugin import raised "
            f"{type(exc).__name__} (re-run 'python3 scripts/install_acp.py install' "
            "to redeploy the provider files)"
        ) from exc
    finally:
        sys.dont_write_bytecode = previous_dont_write
        for name in list(sys.modules):
            if name == module_name or name.startswith(module_name + "."):
                del sys.modules[name]
        for name, previous in saved.items():
            if previous is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = previous

    profiles: list[object] = list(registered)
    replay = getattr(module, "antigravity_acp_replay", None)
    if replay is not None and all(replay is not profile for profile in profiles):
        profiles.append(replay)
    launchers: list[tuple[str, str, tuple[str, ...]]] = []
    for profile in profiles:
        command = str(getattr(profile, "process_command", "") or "").strip()
        args = getattr(profile, "process_args", ()) or ()
        launchers.append(
            (str(getattr(profile, "name", "") or "?"), command, tuple(str(a) for a in args))
        )
    return launchers


def _resolve_executable(command: str) -> str | None:
    """Resolve a launcher command to an existing file (PATH, then ~/.local/bin)."""
    if not command:
        return None
    if os.path.isabs(command):
        return command if Path(command).is_file() else None
    found = shutil.which(command)
    if found:
        return found
    candidate = Path.home() / ".local" / "bin" / command
    return str(candidate) if candidate.is_file() else None


def _installed_plugin_launcher_problems(
    hermes_home: Path,
    *,
    runtime: str,
    all_profiles: bool = False,
) -> list[str]:
    """Problems where the installed plugin's resolved launchers disagree with
    the installer — the #272 shape (verify passed while Hermes resolved a
    launcher that was never installed)."""
    if os.environ.get("HERMES_ANTIGRAVITY_ACP_MCP_COMMAND", "").strip() or os.environ.get(
        "HERMES_ANTIGRAVITY_ACP_COMMAND", ""
    ).strip():
        return []  # An explicit operator override owns the launch target.
    problems: list[str] = []
    try:
        targets = provider_installer.homes(hermes_home.expanduser(), all_profiles=all_profiles)
    except (OSError, ValueError):
        return problems
    seen: set[str] = set()
    expected_name = _launcher_name(runtime)
    for _label, profile_home in targets:
        plugin_dir = (
            profile_home
            / "plugins"
            / "model-providers"
            / provider_installer.PROVIDER
        )
        if not plugin_dir.is_dir() or not (plugin_dir / "__init__.py").is_file():
            continue  # No installed plugin tree to check (registration check owns it).
        key = str(plugin_dir.resolve())
        if key in seen:
            continue
        seen.add(key)
        has_launch_config = (plugin_dir / provider_installer.LAUNCH_CONFIG_FILE).is_file()
        try:
            launchers = _load_installed_plugin_launchers(plugin_dir)
        except RuntimeError as exc:
            problems.append(str(exc))
            continue
        if not launchers:
            problems.append(f"{plugin_dir}: no provider profile resolved a launch command")
            continue
        for name, command, _args in launchers:
            resolved = _resolve_executable(command)
            if not resolved:
                problems.append(
                    f"{plugin_dir}: profile {name} resolves process_command={command!r} "
                    "but no such executable file exists; re-run "
                    "'python3 scripts/install_acp.py install' or set "
                    "HERMES_ANTIGRAVITY_ACP_COMMAND to the installed launcher"
                )
                continue
            if os.name != "nt" and not os.access(resolved, os.X_OK):
                problems.append(
                    f"{plugin_dir}: profile {name} launcher {resolved} is not executable"
                )
            if not has_launch_config:
                base = os.path.basename(command)
                if base not in {expected_name, expected_name.removesuffix(".cmd")}:
                    problems.append(
                        f"{plugin_dir}: profile {name} resolves process_command={command!r} "
                        f"but this install's {runtime} launcher is {expected_name!r} and "
                        "no launch_config.json pins another launcher; the plugin and "
                        "the installer disagree (issue #272)"
                    )
    return problems


def verify(
    hermes_home: Path,
    prefix: Path,
    bin_dir: Path,
    runtime_prefix: Path | None = None,
    timeout: float = 30.0,
    *,
    all_profiles: bool = False,
    runtime: str = "cli",
) -> None:
    """Read-only verification of registration and an unauthenticated ACP handshake."""
    official = official_installer.verify(prefix, bin_dir, runtime_prefix, runtime=runtime)
    problems = provider_installer.verify(
        hermes_home.expanduser(), all_profiles=all_profiles
    )
    if problems:
        detail = "; ".join(problems[:5])
        raise RuntimeError(
            f"provider registration verification failed: {detail}. Re-run "
            "'python3 scripts/install_acp.py install' to redeploy the managed "
            "provider files (catalog-managed installs are never overwritten here)"
        )
    _provider_command(bin_dir, require_existing=True, runtime=runtime)
    report = stale_launcher_report(hermes_home, all_profiles=all_profiles)
    for line in report["duplicates"]:
        print(f"stale-duplicate warning: {line}")
    if report["stale_bodies"]:
        raise RuntimeError(
            "pinned mux launcher verification failed (issue #214 stale duplicate bundle): "
            + "; ".join(report["stale_bodies"][:5])
            + ". A declared CLI runtime against a pre-CLI body hangs in a 60s initialize "
            "timeout loop; re-run the installer to redeploy the pinned bundle or remove/"
            "replace the stale copy (see docs/mux-packaging.md)"
        )
    stale_pars = stale_par_pins_report(
        hermes_home, bin_dir=bin_dir, all_profiles=all_profiles
    )
    if stale_pars:
        raise RuntimeError(
            "pinned ACP_MUX_PAR verification failed: " + "; ".join(stale_pars[:5])
        )
    # The installed plugin's own resolved process_command is the launch
    # target Hermes will actually spawn: check it directly instead of
    # trusting this installer's launcher calculation (#272).
    plugin_problems = _installed_plugin_launcher_problems(
        hermes_home, runtime=runtime, all_profiles=all_profiles
    )
    if plugin_problems:
        raise RuntimeError(
            "installed plugin launcher verification failed: "
            + "; ".join(plugin_problems[:5])
            + ". Re-run 'python3 scripts/install_acp.py install' to redeploy "
            "the provider files"
        )
    manual_probe = f"python3 {PROBE} --timeout {timeout} -- {official['launcher']}"
    try:
        result = subprocess.run(
            [sys.executable, str(PROBE), "--timeout", str(timeout), "--", str(official["launcher"])],
            check=False,
            capture_output=True,
            text=True,
            timeout=timeout + 5,
        )
    except subprocess.TimeoutExpired as exc:
        # Failure class: unauthenticated probe timeout / headless auth wait.
        # The official server was spawned but never finished the handshake and
        # even the probe process had to be killed. This command never
        # authenticates: an interactive or headless login wait belongs to the
        # vendor-approved auth path, outside this verify contract.
        raise RuntimeError(
            f"unauthenticated ACP initialize probe exceeded its {timeout + 5:.0f}s "
            "hard limit and was terminated (failure class: unresponsive server "
            "or headless authentication wait). This verify path never logs in, "
            "sends no prompt, and reads no credential file; completing a login "
            "belongs to a vendor-approved authentication path outside this "
            f"command. Inspect the unauthenticated handshake manually: '{manual_probe}'"
        ) from exc
    if result.returncode:
        raise RuntimeError(
            "unauthenticated ACP initialize probe failed: the official server "
            "did not complete the ACP initialize handshake (failure class: "
            "server-side initialize/login-surface failure — no login was "
            "attempted by this command and no credential was sent or read). "
            f"{_server_stderr_summary(result.stderr or '')}. "
            f"Run '{manual_probe}' to observe the handshake response directly "
            "(its timeout path also suppresses raw stderr); execute the server "
            "launcher yourself under your own control if raw server output is "
            "required"
        )
    _probe_installed_plugin_launchers(
        hermes_home, official_launcher=str(official["launcher"]), timeout=timeout,
        all_profiles=all_profiles,
    )


def _probe_installed_plugin_launchers(
    hermes_home: Path,
    *,
    official_launcher: str,
    timeout: float,
    all_profiles: bool = False,
) -> None:
    """Probe each distinct plugin-resolved launch target the official probe
    did not already cover (stored-config pins, mux targets excluded — their
    initialize handshake needs account state verify never reads)."""
    if os.environ.get("HERMES_ANTIGRAVITY_ACP_MCP_COMMAND", "").strip() or os.environ.get(
        "HERMES_ANTIGRAVITY_ACP_COMMAND", ""
    ).strip():
        return
    try:
        targets = provider_installer.homes(hermes_home.expanduser(), all_profiles=all_profiles)
    except (OSError, ValueError):
        return
    probed: set[tuple[str, tuple[str, ...]]] = {(official_launcher, ())}
    seen_dirs: set[str] = set()
    for _label, profile_home in targets:
        plugin_dir = (
            profile_home / "plugins" / "model-providers" / provider_installer.PROVIDER
        )
        if not plugin_dir.is_dir() or not (plugin_dir / "__init__.py").is_file():
            continue
        key = str(plugin_dir.resolve())
        if key in seen_dirs:
            continue
        seen_dirs.add(key)
        try:
            launchers = _load_installed_plugin_launchers(plugin_dir)
        except RuntimeError:
            continue  # Already reported by the problems check above.
        for _name, command, args in launchers:
            if (command, args) in probed:
                continue
            probed.add((command, args))
            if MUX_BASENAME_RE.search(os.path.basename(command).lower()):
                continue  # Mux initialize needs account state; existence checked.
            resolved = _resolve_executable(command)
            if not resolved:
                continue  # Already reported by the problems check above.
            try:
                result = subprocess.run(
                    [sys.executable, str(PROBE), "--timeout", str(timeout), "--", resolved, *args],
                    check=False,
                    capture_output=True,
                    text=True,
                    timeout=timeout + 5,
                )
            except subprocess.TimeoutExpired as exc:
                raise RuntimeError(
                    f"installed plugin launcher {command!r} exceeded its {timeout + 5:.0f}s "
                    "probe hard limit and was terminated (failure class: unresponsive "
                    "server). This verify path never logs in or reads credentials"
                ) from exc
            if result.returncode:
                raise RuntimeError(
                    f"installed plugin launcher {command!r} failed the unauthenticated "
                    f"ACP initialize probe: {_server_stderr_summary(result.stderr or '')}"
                )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("install", "update", "status", "verify", "delete"), nargs="?", default="install")
    parser.add_argument("--hermes-home", type=Path, default=DEFAULT_HERMES_HOME)
    parser.add_argument("--prefix", type=Path, default=DEFAULT_PREFIX)
    parser.add_argument("--bin-dir", type=Path, default=DEFAULT_BIN_DIR)
    parser.add_argument("--runtime-prefix", type=Path, default=None)
    parser.add_argument(
        "--runtime",
        choices=("standalone", "cli"),
        default="cli",
        help="Official ACP runtime lane (issue #211 v0.13.0 Plan B). 'cli' (default) is the "
             f"unified antigravity CLI {CLI_VERSION} runtime and launcher; 'standalone' is the "
             "explicit opt-out keeping the pinned historical server and its own launcher.",
    )
    parser.add_argument(
        "--all-profiles",
        action="store_true",
        help="Also install or verify the provider in every named profile under the selected Hermes home",
    )
    parser.add_argument("--timeout", type=float, default=30.0)
    args = parser.parse_args(argv)
    try:
        if args.action in {"install", "update"}:
            install(
                args.hermes_home,
                args.prefix,
                args.bin_dir,
                args.runtime_prefix,
                all_profiles=args.all_profiles,
                runtime=args.runtime,
            )
            print("official ACP server and Hermes provider installed; no authentication was attempted")
            return 0
        if args.action == "status":
            result = status(
                args.hermes_home,
                args.prefix,
                args.bin_dir,
                all_profiles=args.all_profiles,
                runtime=args.runtime,
            )
            for name, available in result.items():
                print(f"{name}={'available' if available else 'missing'}")
            report = stale_launcher_report(args.hermes_home, all_profiles=args.all_profiles)
            for line in report["duplicates"]:
                print(f"stale-duplicate warning: {line}")
            for line in report["stale_bodies"]:
                print(f"stale-mux-body warning: {line}")
            for line in stale_par_pins_report(
                args.hermes_home,
                bin_dir=args.bin_dir,
                all_profiles=args.all_profiles,
            ):
                print(f"stale-par-pin warning: {line}")
            return 0 if all(result.values()) else 1
        if args.action == "delete":
            for line in delete(
                args.hermes_home,
                args.prefix,
                args.bin_dir,
                all_profiles=args.all_profiles,
                runtime=args.runtime,
            ):
                print(line)
            print(
                "standalone provider projection and pinned official server deleted; "
                "catalog-managed installs are never removed here; no authentication or "
                "session state was touched"
            )
            return 0
        verify(
            args.hermes_home,
            args.prefix,
            args.bin_dir,
            args.runtime_prefix,
            args.timeout,
            all_profiles=args.all_profiles,
            runtime=args.runtime,
        )
        print("provider registration and unauthenticated ACP initialize verified")
        return 0
    except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired) as exc:
        print(f"ACP {args.action} failed: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
