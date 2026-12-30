"""Parked-MCP profile construction and registration (called by the plugin's ``__init__.py``).

Since plugin 0.9.0 the Parked-MCP engine owns the public default surface:
``antigravity-acp`` (with the historical aliases) is the default profile and
``antigravity-acp-mcp`` (alias ``agy-mcp``) remains registered unchanged for
existing opt-in configurations.  The Replay engine is a separate profile
(``antigravity-acp-replay``) registered by the parent package.  Registration is
an explicit call — importing this module has no side effects — so tests can
construct profiles without touching the global registry.
"""

from __future__ import annotations

import logging
import os
import re
import tempfile
import threading
import time
from collections.abc import Mapping
from typing import Any

from providers import register_provider
from providers.base import ProviderProfile

from . import plugin_config as _plugin_config
from .client import (
    _capture_turn_env,
    _declared_mux_env,
    _profile_raw_env,
)
from .launcher import resolve_launcher as _resolve_launcher

_DISCOVERY_TTL_DEFAULT_SECONDS = 600.0
_DISCOVERY_TTL_MAX_SECONDS = 86400.0


def _discovery_ttl(source_env: Mapping[str, str] | None = None) -> float:
    """Operator TTL override, read per call; garbage/negative/NaN fall back to the default, never crash."""
    return _plugin_config.resolve_float(
        "discovery_ttl_seconds",
        "HERMES_ANTIGRAVITY_ACP_MCP_DISCOVERY_TTL_SECONDS",
        _DISCOVERY_TTL_DEFAULT_SECONDS,
        minimum=0.0,
        maximum_clamp=_DISCOVERY_TTL_MAX_SECONDS,
        source_env=source_env,
    )


logger = logging.getLogger(__name__)
# Issue #304: vision-capable model families, applied ONLY to ids the server
# actually offered (discover_models), never as a curated static list. The
# provider-wide supports_vision flag is not consulted by Hermes' per-model
# lookup, so without these patches vision_message_prep strips tool-result
# images for models the catalog does not know. Claude 3+ mirrors Core's
# multimodal slug rule; every Gemini id is multimodal.
_CLAUDE_VISION_SLUG = re.compile(
    r"^claude-(?:[3-9](?:[-.]|$)|opus-|sonnet-|haiku-|fable-|mythos(?:[-.]|$))",
    re.IGNORECASE,
)


def _is_vision_capable_model_id(model_id: str) -> bool:
    slug = (model_id or "").strip()
    return slug.lower().startswith("gemini-") or bool(_CLAUDE_VISION_SLUG.match(slug))


_FOREIGN_PROVIDER_COMMANDS = frozenset({
    "claude", "claude.cmd", "claude.exe",
    "codex", "codex.cmd", "codex.exe",
    "opencode", "opencode.cmd", "opencode.exe",
})


def _profile_launcher(
    profile: ProviderProfile, source_env: Mapping[str, str] | None = None
) -> tuple[str, list[str]]:
    """The profile's launch pair, re-resolved through the shared resolver.

    An environment override wins over the profile's pinned pair; a bare
    (non-absolute) pinned name is re-resolved against the current managed
    launchers so a fresh ``antigravity-acp-cli`` install is picked up even
    when the profile was built before it appeared.
    """
    return _resolve_launcher(
        source_env=source_env,
        pinned_command=getattr(profile, "process_command", None),
        pinned_args=getattr(profile, "process_args", ()),
    )


def _is_foreign_provider_command(command: Any, own_commands: set[str]) -> bool:
    """True when ``command`` belongs to another external-process provider (e.g. stale fallback ``acp_command``)."""
    if not isinstance(command, str):
        return False
    cmd = command.strip()
    if not cmd:
        return False
    own_norm = {c.strip() for c in own_commands if isinstance(c, str) and c.strip()}
    own_bases = {os.path.basename(c).lower() for c in own_norm}
    base = os.path.basename(cmd).lower()
    if cmd in own_norm or base in own_bases:
        return False
    if base in _FOREIGN_PROVIDER_COMMANDS:
        return True
    try:
        from providers import list_providers

        for profile in list_providers():
            pname = str(getattr(profile, "name", "") or "").strip().lower()
            if pname.startswith("antigravity") or pname.startswith("agy"):
                continue
            if getattr(profile, "auth_type", "") != "external_process":
                continue
            pc = str(getattr(profile, "process_command", "") or "").strip()
            if pc and (cmd == pc or base == os.path.basename(pc).lower()):
                return True
    except Exception:  # noqa: BLE001 - best-effort check; fail open to avoid breaking custom wrappers
        pass
    return False


def _is_stale_duplicate_command(command: Any, own_cmd: Any) -> bool:
    """True when ``command`` names the pinned launcher's basename from a different target.

    Issue #214: after an upgrade, an older bundle copy left in another directory
    (same basename as the pinned launcher) can be reconstructed into
    ``create_client()`` metadata and silently override the absolute pin — when
    the stale body predates declared mux runtime support, every turn then hangs
    in a 60s ``initialize`` timeout loop.  A same-basename command is stale
    when it is not the identical literal, is not an explicit absolute path
    (bare basename / relative), or resolves via ``realpath`` to a different
    file than the pin.  Symlinks that resolve to the pin's own ``realpath``
    are legitimate aliases and pass silently; commands with a distinct
    basename (intentional custom wrappers, test stubs) never match.  The guard
    applies only when the pin itself is an explicit absolute path.
    """
    if not isinstance(command, str) or not isinstance(own_cmd, str):
        return False
    cmd = command.strip()
    own = own_cmd.strip()
    if not cmd or not own:
        return False
    if not os.path.isabs(own):
        return False  # the guard only enforces explicit absolute pins
    base = os.path.basename(cmd).lower()
    if not base or base != os.path.basename(own).lower():
        return False
    if cmd == own:
        return False  # identical literal — nothing stale about it
    if not os.path.isabs(cmd):
        return True  # bare basename / relative path naming the pinned launcher
    return os.path.normcase(os.path.realpath(cmd)) != os.path.normcase(os.path.realpath(own))


def _collapse_effort_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Replace each effort sibling group with one base-id row, at the position of its first sibling."""
    from .session import effort_groups

    groups = effort_groups([row["id"] for row in rows])
    base_of = {model_id: base for base, group in groups.items() for model_id in group}
    out: dict[str, dict[str, Any]] = {}
    for row in rows:
        base = base_of.get(row["id"])
        if base is None:
            out[row["id"]] = row
            continue
        collapsed = out.setdefault(base, {"id": base})
        level = row["id"].rpartition("-")[2]
        suffix = rf"(?:\s*\(\s*{level}\s*\)|[\s_-]+{level})\s*$"
        label, stripped = re.subn(suffix, "", row.get("label", ""), flags=re.IGNORECASE)
        if stripped and label and label != base:
            collapsed.setdefault("label", label)
    return list(out.values())


class AntigravityAcpMcpProfile(ProviderProfile):
    # Declared launch-config mux env from the installer pin (issue #212); set by
    # register_parked_profiles, empty for directly constructed profiles.
    _declared_launch_env: Mapping[str, str] = {}

    def fetch_account_usage(self, *, base_url: str | None = None, api_key: str | None = None) -> Any:
        """Issue #220 quota hook: the bundled unified CLI lane queries behind the declared pins.

        Active-backend gate lives in the owner module (standalone runtime → None with zero
        subprocesses); dispatch runs under Core's shared plugin deadline and fails open there.
        """
        from .account_usage_fetch import plugin_usage_snapshot

        return plugin_usage_snapshot(
            self._declared_launch_env,
            provider_slug=self.name,
            process_command=_profile_launcher(self)[0],
        )

    def account_usage_policy(self) -> dict[str, str] | None:
        """On-demand reads only — never background polling that spawns the vendor CLI."""
        return {"fetch_mode": "on_demand", "display_mode": "low_only"}

    def create_client(self, **client_kwargs: Any) -> Any:
        from .client import AntigravityAcpMcpClient

        own_cmd, own_args = _profile_launcher(self)
        own_commands = {
            c
            for c in (
                own_cmd,
                self.process_command,
                "antigravity-acp-cli",
                "antigravity-acp-official",
            )
            if c
        }
        # Issue #214: a stale same-basename duplicate from another directory must
        # never silently override the absolute pin — enforce the pin with a warning.
        if _is_stale_duplicate_command(client_kwargs.get("acp_command"), own_cmd):
            logger.warning(
                "antigravity-acp: ignoring stale duplicate acp_command=%r; same basename as pinned %r but resolves elsewhere",
                client_kwargs.get("acp_command"),
                own_cmd,
            )
            client_kwargs.pop("acp_command", None)
            client_kwargs.pop("acp_args", None)
        if _is_stale_duplicate_command(client_kwargs.get("command"), own_cmd):
            logger.warning(
                "antigravity-acp: ignoring stale duplicate command=%r; same basename as pinned %r but resolves elsewhere",
                client_kwargs.get("command"),
                own_cmd,
            )
            client_kwargs["command"] = own_cmd
            client_kwargs["args"] = list(own_args)
        if _is_foreign_provider_command(client_kwargs.get("acp_command"), own_commands):
            logger.warning(
                "antigravity-acp: ignoring foreign provider acp_command=%r; using %r",
                client_kwargs.get("acp_command"),
                own_cmd,
            )
            client_kwargs.pop("acp_command", None)
            client_kwargs.pop("acp_args", None)
        if _is_foreign_provider_command(client_kwargs.get("command"), own_commands):
            logger.warning(
                "antigravity-acp: ignoring foreign provider command=%r; using %r",
                client_kwargs.get("command"),
                own_cmd,
            )
            client_kwargs["command"] = own_cmd
            client_kwargs["args"] = list(own_args)
        if not client_kwargs.get("command"):
            client_kwargs["command"] = own_cmd
        if not client_kwargs.get("args"):
            client_kwargs["args"] = list(own_args)
        if not client_kwargs.get("base_url"):
            client_kwargs["base_url"] = self.base_url
        client_kwargs.setdefault("launch_env", dict(self._declared_launch_env))
        return AntigravityAcpMcpClient(**client_kwargs)

    def discover_models(self, **kwargs: Any) -> list[dict[str, Any]] | None:
        """The bound account's live ``models.availableModels`` from one ``session/new`` — no inference.

        Mirrors the standalone antigravity-acp profile's contract: server rows only, ``None`` on any
        failure (the picker then shows ``fallback_models``, which is intentionally empty — an
        unverified model is never offered). A fresh cached listing answers without spawning the server;
        the cache is keyed by the resolved launcher, so repointing the launcher invalidates it.
        With ``collapse_effort_models`` on, effort sibling ids are listed as one base-id row.
        """
        rows = self._server_model_rows()
        out_rows = _collapse_effort_rows(rows) if (rows and _plugin_config.collapse_effort_models()) else rows
        if rows:
            # Issue #304: declare supports_vision for the vision-capable
            # families among the ids the server actually offered, via the
            # canonical model_overrides schema ProviderProfile.model_capabilities
            # carries at Hermes floor v0.21.6 and on main. Existing patches
            # (operator/user overrides) are never clobbered.
            caps = getattr(self, "model_capabilities", None)
            if isinstance(caps, dict):
                # Register BOTH the raw sibling ids and the collapsed base
                # ids: with collapse on, Hermes resolves the base id, so a
                # sibling-only declaration misses the picker-visible model.
                for source in (rows, out_rows or ()):
                    for row in source:
                        mid = str(row.get("id") or "").strip()
                        if mid and _is_vision_capable_model_id(mid):
                            caps.setdefault(mid, {"supports_vision": True})
        return out_rows

    def _server_model_rows(self) -> list[dict[str, Any]] | None:
        try:
            raw_env = _profile_raw_env()
            launcher_command, launcher_args = _profile_launcher(self, raw_env)
            raw_env, owner_home, isolated_home, child_env = _capture_turn_env(
                command=launcher_command, args=tuple(launcher_args), raw_env=raw_env
            )
        except Exception:  # noqa: BLE001 - discovery must fail closed on broken profile policy
            return None
        launcher = (launcher_command, tuple(launcher_args))
        cache_key = (owner_home, isolated_home, launcher)
        cache_lock = getattr(self, "_models_cache_lock", None)
        if cache_lock is None:
            cache_lock = threading.Lock()
            self._models_cache_lock = cache_lock
        with cache_lock:
            cache_map = getattr(self, "_models_cache", None)
            if not isinstance(cache_map, dict):
                cache_map = {}
                self._models_cache = cache_map
            cached = cache_map.get(cache_key)
            if cached is not None and time.monotonic() < cached[0]:
                return list(cached[1])
        try:
            from .acp_connection import AcpConnection

            # Discovery spawns carry the declared mux env too, so the picker
            # surface comes from the same runtime selection as traffic (issue #212).
            declared_mux_env = (
                _declared_mux_env(launcher[0], list(launcher[1]), self._declared_launch_env) or None
            )
            with tempfile.TemporaryDirectory(prefix="hermes-acp-discover-") as discover_cwd:
                conn = AcpConnection(
                    launcher[0],
                    list(launcher[1]),
                    discover_cwd,
                    base_env=child_env,
                    mux_env=declared_mux_env,
                )
                conn.start()
                try:
                    conn.initialize(timeout=60.0)
                    sess = conn.request("session/new", {"cwd": conn.cwd, "mcpServers": []}, timeout=90.0)
                    sid = str(sess.get("sessionId") or "") if isinstance(sess, dict) else ""
                    if sid:
                        conn.close_session(sid)  # ACP v1 courtesy before the process teardown
                finally:
                    conn.close()
        except Exception:  # noqa: BLE001 - discovery failure must fail closed, never fake a picker
            return None
        models = sess.get("models") if isinstance(sess, dict) else None
        entries = models.get("availableModels") if isinstance(models, dict) else None
        rows: list[dict[str, Any]] = []
        seen: set[str] = set()
        for entry in entries if isinstance(entries, list) else []:
            if not isinstance(entry, dict):
                continue
            raw_id = entry.get("modelId")
            model_id = raw_id.strip() if isinstance(raw_id, str) else ""
            if not model_id or model_id in seen:
                continue
            seen.add(model_id)
            row: dict[str, Any] = {"id": model_id}
            raw_name = entry.get("name")
            label = raw_name.strip() if isinstance(raw_name, str) else ""
            if label and label != model_id:
                row["label"] = label
            rows.append(row)
        if not rows:
            return None
        with cache_lock:
            cache_map[cache_key] = (time.monotonic() + _discovery_ttl(raw_env), list(rows))
        return rows

    def fetch_models(self, *, api_key: str | None = None, base_url: str | None = None,
                     timeout: float = 8.0) -> list[str] | None:
        rows = self.discover_models()
        if not rows:
            return None
        return [str(row["id"]) for row in rows if row.get("id")] or None

    def build_api_kwargs_extras(self, *, reasoning_config: dict | None = None, **_: Any) -> tuple[dict, dict]:
        """Hermes' reasoning effort reaches the client as ``reasoning_effort`` (mapped to agy's thinking level)."""
        if not isinstance(reasoning_config, dict):
            return {}, {}
        effort = "none" if reasoning_config.get("enabled") is False else str(reasoning_config.get("effort") or "")
        return {}, ({"reasoning_effort": effort} if effort else {})


def register_parked_profiles(
    *,
    stored_process_command: str | None = None,
    stored_process_args: tuple[str, ...] = (),
    stored_launch_env: Mapping[str, str] | None = None,
) -> AntigravityAcpMcpProfile:
    """Register the single default ``antigravity-acp`` Parked-MCP profile.

    A default install creates exactly one provider profile.  The
    historical compatibility ids ``antigravity-acp-mcp``/``agy-mcp`` are plain
    aliases on this profile: they resolve for existing configs but are never
    created as separate providers and never appear in a picker.  Hermes core
    does not match config ``base_url`` against profile ``base_url``, and the
    ``acp://`` marker plays no routing role, so aliasing is resolution-safe.
    ``stored_process_command``/``stored_process_args`` carry the
    installer-preserved launch config so a host pinned by
    ``deploy_hermes_profiles.py`` keeps its launch target across the engine
    switch.  ``stored_launch_env`` carries the declared mux runtime selection
    (issue #212) that both engines merge into mux child environments after
    narrowing.  Returns the default profile for test introspection.
    """
    resolved_command, resolved_args = _resolve_launcher(
        stored_command=stored_process_command,
        stored_args=stored_process_args,
        env_override=False,
    )
    default = AntigravityAcpMcpProfile(
        name="antigravity-acp",
        aliases=(
            "antigravity-cli",
            "agy",
            "antigravity",
            "agy-acp",
            "antigravity-official-acp",
            # Compatibility ids (pre-0.9.0 Parked-MCP identity): aliases only,
            # never separately-created providers.
            "antigravity-acp-mcp",
            "agy-mcp",
        ),
        display_name="Antigravity ACP",
        description=(
            "Google Antigravity through Google's official ACP server; Hermes tools over a "
            "parked loopback MCP endpoint (default engine since 0.9.0)"
        ),
        api_mode="chat_completions",
        env_vars=(),
        base_url="acp://antigravity",
        auth_type="external_process",
        supports_vision=True,
        process_command=resolved_command,
        process_args=tuple(resolved_args),
        process_command_env_vars=(
            "HERMES_ANTIGRAVITY_ACP_MCP_COMMAND",
            "HERMES_ANTIGRAVITY_ACP_COMMAND",
        ),
        process_args_env_var="HERMES_ANTIGRAVITY_ACP_ARGS",
        fallback_models=(),
    )
    default._declared_launch_env = dict(stored_launch_env or {})
    register_provider(default)
    return default
