"""Provider-profile account-usage hook for the bundled unified CLI quota surface (#220).

ONE owner for both engines' profile hooks (Parked-MCP default + Replay): Core's
``fetch_account_usage(provider, ...)`` dispatches a registered profile's
``fetch_account_usage(base_url=..., api_key=...)`` override under its shared plugin
deadline and fails open on anything this module raises or times out on.  This module
stays import-clean without Hermes Core (the Design C lane bootstraps ``parked/``
standalone): the snapshot dataclasses are imported lazily behind an ``ImportError``
guard, so cores below the account-usage module simply get ``None`` and the plugin
loads unchanged.

Contract summary (issue #220, measured on unified CLI 1.5.29):

* **Active-backend gate** — runtime-consistency gate on the declared ``ACP_MUX_RUNTIME``:
  since issue #211 (v0.13.0 Plan B) the mux default IS the unified CLI, so an unset or
  empty declaration matches that default and passes; only an explicit ``standalone``
  opt-out — and unknown values, which fail closed exactly as at the mux spawn contract —
  close the gate with ZERO subprocesses (the historical 1.5.2 lane shape).  The bundled
  ``antigravity`` executable must additionally resolve from a versioned install sibling
  directory of the pinned PAR (three-segment semver included, compared as
  ``(major, minor, patch)`` tuples).
* **Env replica** — per lane: an OS-basics allowlist from the parent environment
  plus the declared installer pins, minus every ``ACP_MUX_*`` key, plus
  ``HOME=<lane home>`` and ``GEMINI_HOME=<lane home>/.gemini``, exactly the mux worker
  spawn contract (the two pins are what make the quota query authenticated; nothing is
  read or copied from credential files).  Ambient ``os.environ`` launch pins
  (``ACP_MUX_*``, ``HERMES_ANTIGRAVITY_ACP_*``) are never consulted: the managed CLI,
  the registry, and any single-account isolated home resolve only from the active
  Hermes profile's declared launch env (or, for the profile home itself, the Core
  ``get_hermes_home`` resolver / ``HERMES_HOME``).  A single-account profile queries
  only its own resolved managed isolated home
  (``<profile home>/plugin-data/antigravity-acp/isolated-home``, or a declared
  absolute ``HERMES_ANTIGRAVITY_ACP_ISOLATED_HOME``); when the active profile's CLI
  or account home(s) cannot be unambiguously resolved, the hook returns ``None``
  with zero subprocesses — there is no ambient single-query fallback.
* **Multi-lane parity with the Codex/inventory pattern** — registry lanes are queried
  in parallel inside one shared wall budget; each lane's buckets become tagged
  ``AccountUsageWindow`` rows.  Lane labels are sanitized: email-pattern labels are
  excluded, token-shaped strings replaced by positional tags, collisions suffixed.
  Partial failure renders successful lanes only (fail-open) with one non-secret cause
  token per failed lane — never vendor stderr text, which is free text a transport can
  fill with opaque values.
* **Budget & cache** — subprocess calls share a ~7 s budget inside Core's 10 s hook
  deadline; a TTL cache (90 s) keyed on the active profile home, the resolved CLI,
  and the queried lane homes keeps repeated surface reads from spawning the vendor
  CLI again (observed quota drift is minutes-scale, so the window is short).
* **Raw passthrough** — ``raw`` carries only the non-sensitive ``command.data`` subset
  of the decoded envelope (groups/buckets/descriptions); envelope identifiers and the
  legacy display string never ride along.

Full independence from ``completion.usage``: this module reads quota state through its
own subprocess boundary and touches no engine usage channel (#102/#219/#222 invariant).
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import sys
import re
import shlex
import shutil
import subprocess
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Mapping

# Shared wall budget for ALL lane queries — comfortably inside Core's plugin hook
# deadline (agent/account_usage.py PLUGIN_USAGE_HOOK_DEADLINE_S = 10 s); measured
# single-query latency on an authenticated lane was 2–3.4 s.
USAGE_BUDGET_S = 7.0
# Per-lane-set TTL cache window: observed remaining-fraction drift is minutes-scale,
# so repeated surface reads must not re-spawn the vendor CLI more often than this.
USAGE_CACHE_TTL_S = 90.0

PROVIDER_SLUG = "antigravity-acp"
_USAGE_SOURCE = "unified-cli:usage-json"
_LANE_TAG_MAX = 24
_CACHE_CAP = 32

_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+")
_TOKENISH_RE = re.compile("[A-Za-z0-9_-]{" + str(_LANE_TAG_MAX) + ",}")
_VERSION_DIR_RE = re.compile(r"^(\d+)\.(\d+)(?:\.(\d+))?$")

# key -> (monotonic expiry, prepared payload dict).  Keys are internal digests of the
# resolved lane set; never rendered or logged.
_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}


# Non-account OS basics the vendor CLI child needs.  Everything else from the
# ambient process environment is deliberately excluded: ambient HOME,
# GEMINI_HOME, USERPROFILE, XDG_* roots and every ACP_MUX_* /
# HERMES_ANTIGRAVITY_ACP_* launch pin are another profile's (or a stray
# operator shell's) account scope, never this profile's quota identity.
_OS_CHILD_ENV_KEYS = frozenset({
    "PATH", "SYSTEMROOT", "WINDIR", "TEMP", "TMP", "TMPDIR",
    "LANG", "LC_ALL", "LC_CTYPE", "LC_MESSAGES", "LC_COLLATE",
    "LC_MONETARY", "LC_NUMERIC", "LC_TIME", "TERM", "PYTHONUTF8", "SHELL",
})

_ISOLATED_HOME_ENV = "HERMES_ANTIGRAVITY_ACP_ISOLATED_HOME"
# Same opt-out tokens as the engines' three-mode isolation policy.
_ISOLATED_HOME_OPT_OUTS = frozenset({"0", "false", "off", "disabled"})


def _declared_env(declared_launch_env: Mapping[str, str] | None) -> dict[str, str]:
    """The active profile's declared launch env only — never ambient os.environ."""
    return {str(k): str(v) for k, v in dict(declared_launch_env or {}).items()}


def _merged_env(declared_launch_env: Mapping[str, str] | None) -> dict[str, str]:
    """OS-basics allowlist plus declared pins; declared wins over ambient.

    Ambient launch pins are excluded by construction, so a registry, PAR, or
    isolated-home value set only in the parent process can never select another
    profile's CLI or account home for this quota read.
    """
    merged = {k: v for k, v in os.environ.items() if k.upper() in _OS_CHILD_ENV_KEYS}
    merged.update(_declared_env(declared_launch_env))
    return merged


def _absolute_path(value: Any) -> Path | None:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        expanded = Path(os.path.expandvars(os.path.expanduser(text)))
    except Exception:  # noqa: BLE001 - unexpandable path is unresolvable, not fatal
        return None
    return expanded if expanded.is_absolute() else None


def _resolve_active_profile_home(
    declared_launch_env: Mapping[str, str] | None,
) -> Path | None:
    """The active Hermes profile's home, or None when it cannot be pinned down.

    Order mirrors the engines' home resolution: a declared ``HERMES_HOME`` from
    the profile's own launch env wins; then Core's ``get_hermes_home`` (which
    honours the multiplexed-gateway context-local override, then
    ``HERMES_HOME``); then ``HERMES_HOME`` in the ambient process environment,
    which in a gateway process *is* the active profile.  A present-but-failing
    Core resolver fails closed instead of falling back to ambient guesses.
    """
    declared = _absolute_path(_declared_env(declared_launch_env).get("HERMES_HOME"))
    if declared is not None:
        return declared
    try:
        from hermes_constants import get_hermes_home
    except Exception:  # noqa: BLE001 - standalone (no Core): HERMES_HOME env only
        return _absolute_path(os.environ.get("HERMES_HOME"))
    try:
        resolved = _absolute_path(get_hermes_home())
    except Exception:  # noqa: BLE001 - present-but-unresolvable Core home: fail closed
        return None
    return resolved


def _resolve_managed_isolated_home(
    declared_launch_env: Mapping[str, str] | None, profile_home: Path,
) -> Path | None:
    """The active profile's own managed isolated home for single-account reads.

    A declared absolute ``HERMES_ANTIGRAVITY_ACP_ISOLATED_HOME`` wins (opt-out
    tokens and relative/missing paths refuse); otherwise the engines' default
    ``<profile home>/plugin-data/antigravity-acp/isolated-home``.  The home must
    already exist — quota reads never create directories and never fall back to
    the ambient ``HOME``.
    """
    explicit = str(_declared_env(declared_launch_env).get(_ISOLATED_HOME_ENV) or "").strip()
    if explicit:
        if explicit.lower() in _ISOLATED_HOME_OPT_OUTS:
            return None
        candidate = _absolute_path(explicit)
        return candidate if candidate is not None and candidate.is_dir() else None
    default = profile_home / "plugin-data" / "antigravity-acp" / "isolated-home"
    return default if default.is_dir() else None


_MANAGED_POSIX_MARKER = "# managed by hermes-antigravity-acp"
_MANAGED_CMD_MARKER = "REM managed by hermes-antigravity-acp"


def _unwrap_managed_launcher_target(path: Path) -> Path:
    """Resolve an installer-managed launcher script to its versioned target executable."""
    if not path.is_file():
        return path
    try:
        with path.open("rb") as handle:
            raw = handle.read(4096)
    except OSError:
        return path
    if b"\x00" in raw:
        return path
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return path
    lines = text.replace("\r\n", "\n").splitlines()
    if len(lines) != 3:
        return path
    if lines[0] == "#!/bin/sh" and lines[1] == _MANAGED_POSIX_MARKER:
        try:
            tokens = shlex.split(lines[2])
        except ValueError:
            return path
        if len(tokens) >= 3 and tokens[0] == "exec" and tokens[-1] == "$@" and tokens[1]:
            return Path(tokens[1])
        return path
    if lines[0].lower() == "@echo off" and lines[1] == _MANAGED_CMD_MARKER:
        try:
            tokens = shlex.split(lines[2], posix=False)
        except ValueError:
            return path
        if len(tokens) >= 2 and tokens[-1] == "%*":
            tok = tokens[0]
            target = tok[1:-1] if len(tok) >= 2 and tok[0] == '"' and tok[-1] == '"' else tok
            if target:
                return Path(target)
    return path


def resolve_usage_cli(
    merged: Mapping[str, str], *, process_command: str | None = None
) -> str | None:
    """The bundled unified-CLI executable beside the pinned PAR's version directory.

    The pin's PAR value (or a managed ``antigravity-acp-cli`` launcher beside
    ``process_command`` when ``ACP_MUX_PAR`` is omitted) anchors a versioned
    install root (``<root>/<ver>/...``); the quota subcommand lives in the
    highest-version sibling that owns an executable ``antigravity``.  Only the
    declared launch env's ``ACP_MUX_PAR`` counts — ambient
    ``HERMES_ANTIGRAVITY_ACP_PAR`` is never consulted.  Returns None when
    nothing resolves — callers fail closed to no query rather than guessing a
    binary path.
    """
    par = str(merged.get("ACP_MUX_PAR") or "").strip()
    if not par and process_command:
        cmd_path = Path(process_command)
        if cmd_path.is_absolute():
            launcher_name = "antigravity-acp-cli.cmd" if os.name == "nt" else "antigravity-acp-cli"
            candidate = cmd_path.parent / launcher_name
            if candidate.is_file():
                par = str(candidate)
    if not par:
        return None
    par_path = _unwrap_managed_launcher_target(Path(par))
    candidates: list[Path] = []
    own = par_path.parent / "antigravity"
    if own.is_file():
        candidates.append(own)
    versions_root = par_path.parent.parent
    if versions_root.is_dir():
        for sibling in versions_root.iterdir():
            m = _VERSION_DIR_RE.match(sibling.name)
            if m and (sibling / "antigravity").is_file():
                candidates.append(sibling / "antigravity")
    best: tuple[tuple[int, int, int], Path] | None = None
    for cand in candidates:
        m = _VERSION_DIR_RE.match(cand.parent.name)
        key = (int(m.group(1)), int(m.group(2)), int(m.group(3) or 0)) if m else (-1, -1, -1)
        if best is None or key > best[0]:
            best = (key, cand)
    if best is None:
        return None
    chosen = str(best[1])
    return chosen if os.access(chosen, os.X_OK) else None


def enumerate_lanes(merged: Mapping[str, str]) -> list[dict[str, Any]]:
    """Registry lanes (read-only JSON parse; homes existence-checked), registry order.

    ``merged`` must be the declared-only env from :func:`_merged_env`, so the
    registry path can only come from the active profile's own launch env.
    Empty list = no registry declared, or a declared registry that is
    missing/malformed/homeless — callers distinguish those two: a declared
    registry that yields no lane fails closed instead of falling back to a
    single-account or ambient query.
    """
    accounts_path = str(merged.get("ACP_MUX_ACCOUNTS") or "").strip()
    if not accounts_path:
        return []
    path = Path(accounts_path)
    if not path.is_file():
        return []
    try:
        reg = json.loads(path.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001 - a malformed registry yields no lanes (fail closed)
        return []
    lanes: list[dict[str, Any]] = []
    for entry in reg.get("accounts") or []:
        if not isinstance(entry, dict):
            continue
        home = str(entry.get("home") or "").strip()
        if not home or not Path(home).is_dir():
            continue
        lanes.append({"home": home, "label": str(entry.get("label") or "")})
    return lanes


def lane_tag(label: str, index: int, seen: set[str]) -> str:
    """Non-sensitive display tag for one lane: label when safe, positional otherwise."""
    text = (label or "").strip()
    if not text or _EMAIL_RE.search(text) or _TOKENISH_RE.search(text):
        text = f"lane-{index + 1}"
    tag = text[:_LANE_TAG_MAX].strip() or f"lane-{index + 1}"
    base = tag
    suffix = 2
    while tag in seen:
        tag = f"{base}-{suffix}"
        suffix += 1
    seen.add(tag)
    return tag


def _child_env(home: str | None, base: Mapping[str, str] | None = None) -> dict[str, str]:
    """Mux spawn-env replica: declared/OS-basics base minus ACP_MUX_* plus lane pins.

    ``base`` comes from :func:`_merged_env` (never raw ambient); ``home`` is
    always a resolved active-profile lane or isolated home, so HOME and
    GEMINI_HOME are pinned, never inherited.
    """
    source = base if base is not None else {}
    env = {k: v for k, v in source.items() if not k.startswith("ACP_MUX_")}
    # Issue #267: force-disable the unified CLI's in-place self-updater for
    # the ``usage --json`` spawn so the pinned binary cannot be overwritten.
    # Injected after filtering, overriding any declared/parent "false".
    env["AGY_CLI_DISABLE_AUTO_UPDATE"] = "true"
    if home:
        env["HOME"] = home
        env["GEMINI_HOME"] = os.path.join(home, ".gemini")
        if os.name == "nt":
            # Issue #286: keep Windows profile roots aligned with the lane or
            # isolated home even if declared_launch_env supplied them (clear
            # HOMEDRIVE/HOMEPATH for UNC/drive-less paths).
            env["USERPROFILE"] = home
            drive, tail = os.path.splitdrive(home)
            if (
                len(drive) == 2
                and drive[1] == ":"
                and drive[0].isascii()
                and drive[0].isalpha()
            ):
                env["HOMEDRIVE"] = drive
                env["HOMEPATH"] = tail or "\\"
            else:
                env.pop("HOMEDRIVE", None)
                env.pop("HOMEPATH", None)
        elif sys.platform == "darwin":
            # On macOS, keep isolated-home /usage queries off the host login Keychain (#182).
            env["AGY_CLI_FORCE_FILE_TOKEN_STORAGE"] = "1"
    return env


def _spawn_usage(cli: str, env: Mapping[str, str], cwd: str, timeout: float) -> subprocess.CompletedProcess:
    """The one seam tests replace; production path runs the vendored quota query."""
    return subprocess.run(  # noqa: S603 - fixed argv from resolved pins, no shell
        [cli, "usage", "--json"], capture_output=True, text=True, timeout=timeout, env=dict(env), cwd=cwd,
    )


def _parse_envelope(text: str) -> dict[str, Any] | None:
    """Non-sensitive ``command.data`` subset of a decoded envelope, or None."""
    try:
        payload = json.loads(text)
    except Exception:  # noqa: BLE001 - unparseable vendor stdout is a cause token only
        return None
    if not isinstance(payload, dict) or str(payload.get("status") or "") != "SUCCESS":
        return None
    command = payload.get("command")
    data = command.get("data") if isinstance(command, dict) else None
    if not isinstance(data, dict):
        return None
    groups = data.get("groups")
    return {"description": str(data.get("description") or ""), "groups": groups if isinstance(groups, list) else []}


_MODELS_SUFFIX_RE = re.compile(r"\s+models$", re.IGNORECASE)
def _short_group(group_name: str) -> str:
    """Trim a trailing ' models' suffix from a group label; empty result keeps the original."""
    shortened = _MODELS_SUFFIX_RE.sub("", group_name, count=1).strip()
    return shortened or group_name


def _short_window(window_name: str) -> str:
    """Normalize verbose window tokens to compact forms (``weekly`` → ``7d``)."""
    if window_name.lower() == "weekly":
        return "7d"
    return window_name


def _bucket_display(bucket: Mapping[str, Any]) -> str:
    raw = (str(bucket.get("window") or "").strip()
           or str(bucket.get("name") or "").strip()
           or str(bucket.get("id") or "").strip()
           or "limit")
    return _short_window(raw)


def _window_sort_key(bucket: Mapping[str, Any]) -> int:
    token = _bucket_display(bucket).lower()
    if token == "5h":
        return 0
    if token == "7d":
        return 1
    return 2


def _group_prefix(tag: str | None, group_name: str) -> str:
    grp = _short_group(group_name) if group_name else ""
    if tag and grp:
        return f"{tag} ({grp})"
    if tag:
        return tag
    return grp


def _lane_windows(tag: str | None, group_name: str, bucket: Mapping[str, Any]) -> dict[str, Any] | None:
    """One measured bucket → prepared window dict (assembly types stay core-side)."""
    fraction = bucket.get("remaining_fraction")
    if isinstance(fraction, bool) or not isinstance(fraction, (int, float)) or not math.isfinite(fraction):
        return None
    used_percent = round(max(0.0, min(100.0, (1.0 - float(fraction)) * 100.0)), 4)
    display = _bucket_display(bucket)
    prefix = _group_prefix(tag, group_name)
    label = f"{prefix} {display}" if prefix else display
    reset_at = _parse_reset(bucket.get("reset_time"))
    return {
        "label": label,
        "used_percent": used_percent,
        "reset_at": reset_at,
        "detail": str(bucket.get("description") or ""),
        "scope": "model",
    }


def _merge_group_window(
    tag: str | None, group_name: str, buckets: list[Mapping[str, Any]],
) -> dict[str, Any] | None:
    """Collapse a model group's buckets into one bottleneck window row.

    When ``7d`` is exhausted (displays as ``0% left``), ``5h`` is omitted so the
    row shows only the exhausted ``7d`` window and its reset time. Otherwise the
    tightest window stays at the end (where the UI appends ``: N% left``) and
    sibling windows ride inline ahead of it (e.g. ``5h 91% / 7d``).
    """
    from datetime import datetime, timezone

    now = datetime.now(timezone.utc)
    ordered = sorted(buckets, key=_window_sort_key)
    entries: list[tuple[str, dict[str, Any]]] = []
    for bucket in ordered:
        window = _lane_windows(tag, group_name, bucket)
        if window is not None and (window["reset_at"] is None or window["reset_at"] > now):
            entries.append((_bucket_display(bucket), window))
    if not entries:
        return None
    weekly_exhausted = any(
        display.lower() == "7d" and math.floor(100.0 - w["used_percent"] + 0.5) == 0
        for display, w in entries
    )
    if weekly_exhausted:
        entries = [(display, w) for display, w in entries if display.lower() != "5h"]
        if not entries:
            return None
    if len(entries) == 1:
        return entries[0][1]
    primary_idx = max(range(len(entries)), key=lambda i: (entries[i][1]["used_percent"], i))
    primary_display, primary_window = entries[primary_idx]
    other_parts = []
    for i, (display, w) in enumerate(entries):
        if i == primary_idx:
            continue
        remaining = max(0, min(100, math.floor(100.0 - w["used_percent"] + 0.5)))
        other_parts.append(f"{display} {remaining}%")
    window_expr = " / ".join([*other_parts, primary_display])
    prefix = _group_prefix(tag, group_name)
    merged = dict(primary_window)
    merged["label"] = f"{prefix} {window_expr}" if prefix else window_expr
    return merged


def _parse_reset(value: Any):
    """ISO-8601 with trailing Z → aware UTC datetime; anything else → None."""
    from datetime import datetime, timezone

    text = str(value or "").strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _windows_from_data(tag: str | None, data: Mapping[str, Any]) -> list[dict[str, Any]]:
    windows = []
    for group in data.get("groups") or []:
        if not isinstance(group, dict):
            continue
        group_name = str(group.get("name") or "").strip()
        buckets = [b for b in (group.get("buckets") or []) if isinstance(b, dict)]
        window = _merge_group_window(tag, group_name, buckets)
        if window is not None:
            windows.append(window)
    return windows


def _refresh_cached_windows(prepared: dict[str, Any], multi: bool) -> dict[str, Any]:
    refreshed = dict(prepared)
    raw = prepared.get("raw") or {}
    if multi:
        refreshed["windows"] = [window for tag, data in raw.get("lanes", {}).items()
                                for window in _windows_from_data(tag, data)]
    else:
        refreshed["windows"] = _windows_from_data(None, raw)
    return refreshed


def _fetch_lane(
    cli: str, lane: dict[str, Any] | None, tag: str | None, deadline: float,
    merged: Mapping[str, str],
) -> dict[str, Any]:
    """One lane query inside the shared budget → {tag, cause|None, windows, data}.

    ``cause`` is a non-secret token only (timeout / rc=N / parse / exception class
    name); vendor stderr text never leaves this function.
    """
    outcome: dict[str, Any] = {"tag": tag, "cause": None, "windows": [], "data": None}
    remaining = deadline - time.monotonic()
    if remaining <= 0.05:
        outcome["cause"] = "timeout"
        return outcome
    cwd = tempfile.mkdtemp(prefix="acp-usage-220-")
    try:
        proc = _spawn_usage(cli, _child_env(str(lane["home"]) if lane else None, base=merged), cwd, remaining)
    except subprocess.TimeoutExpired:
        outcome["cause"] = "timeout"
        return outcome
    except Exception as exc:  # noqa: BLE001 - class-name-only cause tokens downstream
        outcome["cause"] = type(exc).__name__
        return outcome
    finally:
        shutil.rmtree(cwd, ignore_errors=True)
    rc = int(getattr(proc, "returncode", -1))
    if rc != 0:
        outcome["cause"] = f"rc={rc}"
        return outcome
    data = _parse_envelope(str(getattr(proc, "stdout", "") or ""))
    if data is None:
        outcome["cause"] = "parse"
        return outcome
    outcome["windows"] = _windows_from_data(tag, data)
    outcome["data"] = data
    return outcome


def prepare_usage_payload(
    declared_launch_env: Mapping[str, str] | None = None,
    *,
    provider_slug: str = PROVIDER_SLUG,
    process_command: str | None = None,
) -> dict[str, Any] | None:
    """Gate → lanes → parallel fetch → prepared plain-dict payload (no Core types).

    Returns None when the active-backend gate closes, the active profile home,
    the managed CLI, or the account home(s) cannot be unambiguously resolved,
    or no lane parses successfully — always with zero subprocesses for the
    resolution failures.  Successful partial failures render the successful
    lanes only, with one non-secret cause row each in ``details``.
    """
    declared = _declared_env(declared_launch_env)
    profile_home = _resolve_active_profile_home(declared)
    if profile_home is None:
        return None
    merged = _merged_env(declared)
    merged["HERMES_HOME"] = str(profile_home)
    runtime = str(merged.get("ACP_MUX_RUNTIME") or "").strip().lower()
    if runtime not in ("", "cli"):
        # Runtime-consistency gate (#211 Plan B sync): unset/empty matches the mux's
        # new cli DEFAULT and passes; only an explicit ``standalone`` opt-out — and
        # unknown values, which fail closed exactly as at the mux spawn contract —
        # keep zero subprocesses.  Standalone-declared lanes: byte-for-byte historical.
        return None
    cli = resolve_usage_cli(merged, process_command=process_command)
    if cli is None:
        return None
    registry_raw = str(declared.get("ACP_MUX_ACCOUNTS") or "").strip()
    if registry_raw:
        # Declared registry only: its lanes belong to this profile.  A declared
        # registry that yields no usable lane fails closed — never an ambient
        # or single-account fallback.
        lanes = enumerate_lanes(merged)
        if not lanes:
            return None
        multi = True
    else:
        # Single-account: only this profile's own managed isolated home.
        isolated = _resolve_managed_isolated_home(declared, profile_home)
        if isolated is None:
            return None
        lanes = [{"home": str(isolated), "label": ""}]
        multi = False
    cache_key = hashlib.sha256(json.dumps(
        [str(profile_home), cli, sorted(str(lane["home"]) for lane in lanes), registry_raw],
        sort_keys=True,
    ).encode("utf-8", "replace")).hexdigest()[:16]
    now = time.monotonic()
    cached = _CACHE.get(cache_key)
    if cached is not None and cached[0] > now:
        return _refresh_cached_windows(cached[1], multi)

    from datetime import datetime, timezone

    # Sample monotonic first so conversion of wall-clock resets is conservative.
    fetch_mono = time.monotonic()
    fetch_at = datetime.now(timezone.utc)
    deadline = now + USAGE_BUDGET_S
    seen_tags: set[str] = set()
    rows_inputs = lanes
    tags = ([lane_tag(str(lane.get("label") or ""), i, seen_tags) for i, lane in enumerate(lanes)]
            if multi else [None])
    results: list[dict[str, Any]] = []
    with ThreadPoolExecutor(max_workers=min(8, max(1, len(rows_inputs)))) as pool:
        futures = [pool.submit(_fetch_lane, cli, row_input, tag, deadline, merged)
                   for row_input, tag in zip(rows_inputs, tags)]
        for future in futures:
            try:
                results.append(future.result(timeout=max(0.05, deadline - time.monotonic())))
            except Exception as exc:  # noqa: BLE001 - pool-level failure degrades one row only
                results.append({"tag": None, "cause": type(exc).__name__, "windows": [], "data": None})

    ok = [r for r in results if r["cause"] is None]
    if not ok:
        return None  # every lane failed → the built-in boundary's honest silence

    windows_out: list[dict[str, Any]] = []
    details_out: list[str] = []
    lanes_raw: dict[str, Any] = {}
    for row in results:
        tag = str(row.get("tag") or "default")
        if row["cause"] is None:
            windows_out.extend(row["windows"])
            if row["data"] is not None and multi:
                lanes_raw[tag] = row["data"]
        else:
            details_out.append(f"{tag}: unavailable ({row['cause']})")

    prepared: dict[str, Any] = {
        "provider": provider_slug,
        "source": _USAGE_SOURCE,
        "windows": windows_out,
        "details": tuple(dict.fromkeys(details_out)),
        "raw": ({"lanes": lanes_raw} if multi else next((r["data"] for r in ok if r["data"] is not None), None)),
    }
    if len(_CACHE) >= _CACHE_CAP:
        for stale_key in [k for k, (exp, _p) in _CACHE.items() if exp <= time.monotonic()][:1]:
            _CACHE.pop(stale_key, None)
        while len(_CACHE) >= _CACHE_CAP:
            _CACHE.pop(next(iter(_CACHE)), None)
    # Only resets still in the future at fetch time shorten the TTL. Vendors can
    # return already-expired buckets; treating those as new expirations would
    # respawn on every read. Include hidden siblings and otherwise empty groups.
    stored_mono = time.monotonic()
    expiry = stored_mono + USAGE_CACHE_TTL_S
    for row in ok:
        for group in (row["data"] or {}).get("groups") or []:
            if not isinstance(group, dict):
                continue
            for bucket in group.get("buckets") or []:
                if not isinstance(bucket, dict):
                    continue
                window = _lane_windows(None, "", bucket)
                reset = window["reset_at"] if window else None
                if reset is not None and reset > fetch_at:
                    expiry = min(expiry, fetch_mono + (reset - fetch_at).total_seconds())
    _CACHE[cache_key] = (expiry, dict(prepared))
    return dict(prepared)


def plugin_usage_snapshot(
    declared_launch_env: Mapping[str, str] | None = None,
    *,
    provider_slug: str = PROVIDER_SLUG,
    process_command: str | None = None,
) -> Any:
    """Profile-hook entry: prepared payload → Core snapshot types behind the ImportError guard.

    Every exception fails open to ``None`` — Core's boundary already treats a raised
    hook as "show nothing this turn", and direct surface callers get the same honesty.
    Cores below the account-usage module (v0.21.6 floor) never reach assembly: the
    guarded import returns None and the plugin loads unchanged.
    """
    try:
        prepared = prepare_usage_payload(
            declared_launch_env,
            provider_slug=provider_slug,
            process_command=process_command,
        )
        if not prepared or not prepared["windows"]:
            return None
        from datetime import datetime, timezone

        from agent.account_usage import AccountUsageSnapshot, AccountUsageWindow

        windows = tuple(
            AccountUsageWindow(
                label=str(w["label"]),
                used_percent=float(w["used_percent"]),
                reset_at=w["reset_at"],
                detail=str(w.get("detail") or "") or None,
                scope=str(w.get("scope") or "model"),
            )
            for w in prepared["windows"]
        )
        raw = prepared.get("raw")
        return AccountUsageSnapshot(
            provider=str(prepared["provider"]),
            source=str(prepared["source"]),
            fetched_at=datetime.now(timezone.utc),
            windows=windows,
            details=tuple(str(d) for d in prepared.get("details") or ()),
            identity=None,  # conversation_id is empty on this surface: the fetcher cannot tell accounts apart
            raw=dict(raw) if isinstance(raw, dict) else None,
        )
    except ImportError:
        return None  # core < v0.21.6: hook stays inert, plugin import unchanged
    except Exception:  # noqa: BLE001 - fail-open boundary shared with Core's own dispatch
        return None


def clear_usage_cache() -> None:
    """Test/seam helper: drop the TTL cache without touching any resolved state."""
    _CACHE.clear()