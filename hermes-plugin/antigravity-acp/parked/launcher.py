"""Single source of truth for ACP launcher ``(command, args)`` resolution.

Both engines (Parked-MCP and Replay) and every provider surface that spawns
the server — ``create_client``, ``discover_models``/``_server_model_rows``,
``fetch_account_usage``, and the Replay probe paths — resolve the launch
target through :func:`resolve_launcher` so ``command`` and ``args`` are
always paired from one decision. Resolving the two independently let an
explicit command inherit another launch target's args (and vice versa),
and the pre-#273 split between ``antigravity-acp-cli`` (the default
runtime since v0.13.0) and ``antigravity-acp-official`` made fresh installs
resolve a launcher that was never installed (#272).

Priority:

1. Explicit environment override (``HERMES_ANTIGRAVITY_ACP_MCP_COMMAND``,
   then ``HERMES_ANTIGRAVITY_ACP_COMMAND``) → ``(override, [])``.
2. Installer-written ``launch_config.json`` (``process_command`` /
   ``process_args``), supplied by the caller that parsed it.
3. An explicit absolute ``pinned_command`` (a profile's already-resolved
   ``process_command``), paired with its ``pinned_args``.
4. Managed ``antigravity-acp-cli`` (``~/.local/bin``, then ``PATH``).
5. Managed ``antigravity-acp-official`` (``~/.local/bin``, then ``PATH``).
6. Unmanaged ``agy`` on ``PATH`` → ``(path, ["acp", "--process-per-session"])``.
7. Bare ``antigravity-acp-cli`` name fallback (the default runtime).

Managed launcher tiers return ``[]`` args: the installer bakes the
distribution's launch args (``acp --process-per-session`` for the CLI
runtime, the standalone ``--uid=`` contract where applicable) into the
launcher body itself, so appending them again would double-apply them.
"""

from __future__ import annotations

import logging
import os
import shutil
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path

logger = logging.getLogger(__name__)

_ENV_OVERRIDE_VARS = (
    "HERMES_ANTIGRAVITY_ACP_MCP_COMMAND",
    "HERMES_ANTIGRAVITY_ACP_COMMAND",
)

# Default-runtime launcher first (issue #211 / #272): a fresh install writes
# only ``antigravity-acp-cli`` and no ``launch_config.json``.
_MANAGED_STEMS = ("antigravity-acp-cli", "antigravity-acp-official")
_PATH_AGY_ARGS = ("acp", "--process-per-session")


def configured_command(
    source_env: Mapping[str, str] | None = None,
) -> str:
    """The explicit environment override, or ``""`` when none is set."""
    env_view = source_env if source_env is not None else os.environ
    for name in _ENV_OVERRIDE_VARS:
        value = str(env_view.get(name, "") or "").strip()
        if value:
            return value
    return ""


def _launcher_name(stem: str) -> str:
    return stem + ".cmd" if os.name == "nt" else stem


def resolve_launcher(
    *,
    source_env: Mapping[str, str] | None = None,
    home: Path | None = None,
    which: Callable[[str], str | None] | None = None,
    stored_command: str | None = None,
    stored_args: Sequence[str] | None = None,
    pinned_command: str | None = None,
    pinned_args: Sequence[str] | None = None,
    env_override: bool = True,
) -> tuple[str, list[str]]:
    """Resolve the launch target as one paired ``(command, args)``.

    ``stored_*`` is the parsed ``launch_config.json`` tier (only the caller
    that loaded the config can supply it); ``pinned_*`` is a profile's
    already-resolved ``process_command``/``process_args`` and only wins when
    absolute, so a bare default name is always re-resolved against the
    current managed launchers. ``home``/``which`` are injectable for tests.
    ``env_override=False`` skips tier 1 for profile-construction time, where
    the environment belongs to Hermes core's ``process_command_env_vars``
    handling and ``create_client`` re-resolves it at call time.
    """
    if env_override:
        override = configured_command(source_env)
        if override:
            return override, []

    if stored_command and str(stored_command).strip():
        return str(stored_command).strip(), list(stored_args or [])

    if pinned_command and str(pinned_command).strip():
        pinned = str(pinned_command).strip()
        if os.path.isabs(pinned):
            return pinned, list(pinned_args or [])
        # A bare managed-launcher name is a default, not a pin: re-resolve it
        # against the current managed launchers (cli may have appeared since
        # the profile was built). Any other bare name (mux, custom wrapper)
        # is an explicit identity and keeps its args.
        pinned_stem = os.path.basename(pinned).removesuffix(".cmd").lower()
        if pinned_stem not in {stem.lower() for stem in _MANAGED_STEMS}:
            return pinned, list(pinned_args or [])

    resolve_which = which if which is not None else shutil.which
    user_home = Path.home() if home is None else Path(home)
    for stem in _MANAGED_STEMS:
        name = _launcher_name(stem)
        candidate = user_home / ".local" / "bin" / name
        if candidate.is_file():
            return str(candidate), []
        found = resolve_which(name)
        if found:
            return found, []

    path_agy = resolve_which("agy")
    if path_agy:
        logger.info(
            "No managed launcher (%s) found; falling back to unmanaged PATH agy binary: %s",
            " or ".join(_MANAGED_STEMS),
            path_agy,
        )
        return path_agy, list(_PATH_AGY_ARGS)

    return _launcher_name(_MANAGED_STEMS[0]), []
