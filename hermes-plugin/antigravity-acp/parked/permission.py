"""Permission gate (PlanC component 3, M2) and the detection-only native-tool tripwire (H1).

The gate allows a ``session/request_permission`` only for an MCP tool call to THIS
session's server and a tool in the active set, and only through an ``allow_once``
option. It never matches on titles and never picks ``allow_always``.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable, Collection
from pathlib import PurePosixPath
from typing import Any

from .acp_connection import CANCELLED_OUTCOME
from .parked_mcp import signature_key

log = logging.getLogger(__name__)
_MAX_TRACKED_SIG_KEYS = 1024


def _our_meta(meta: Any, server_name: str, tool_names: Collection[str]) -> bool:
    if not isinstance(meta, dict) or meta.get("is_mcp_tool_call") is not True:
        return False
    mcp = meta.get("mcp")
    return (
        isinstance(mcp, dict)
        and mcp.get("server") == server_name
        and mcp.get("tool") in tool_names
    )


def _bounded_equal(
    a: Any,
    b: Any,
    *,
    max_nodes: int = 4096,
    max_depth: int = 64,
) -> bool:
    """Iterative, depth- and node-bounded structural equality (exact type for bool vs int)."""
    stack: list[tuple[Any, Any, int]] = [(a, b, 0)]
    nodes = 0
    while stack:
        x, y, depth = stack.pop()
        nodes += 1
        if nodes > max_nodes or depth > max_depth:
            return False
        if isinstance(x, bool) or isinstance(y, bool):
            if type(x) is not type(y) or x != y:
                return False
            continue
        if isinstance(x, dict) and isinstance(y, dict):
            if len(x) != len(y):
                return False
            next_depth = depth + 1
            if x and (next_depth > max_depth or nodes + len(stack) + len(x) > max_nodes):
                return False
            for k, vx in x.items():
                if k not in y:
                    return False
                stack.append((vx, y[k], next_depth))
            continue
        if (isinstance(x, list) and isinstance(y, list)) or (
            isinstance(x, tuple) and isinstance(y, tuple)
        ):
            if len(x) != len(y):
                return False
            next_depth = depth + 1
            if x and (next_depth > max_depth or nodes + len(stack) + len(x) > max_nodes):
                return False
            for vx, vy in zip(x, y, strict=True):
                stack.append((vx, vy, next_depth))
            continue
        if isinstance(x, (dict, list, tuple)) or isinstance(y, (dict, list, tuple)):
            return False
        try:
            if x != y:
                return False
        except (TypeError, ValueError, RecursionError):
            return False
    return True


def _dedupe_sigs(candidates: list[bytes | None]) -> tuple[bytes, ...]:
    out: list[bytes] = []
    seen: set[bytes] = set()
    for sig in candidates:
        if sig is not None and sig not in seen:
            seen.add(sig)
            out.append(sig)
    return tuple(out)


def _extract_sig_keys(tool_name: str, raw_input: Any) -> tuple[bytes, ...]:
    """Extract ordered candidate signature keys from ACP ``rawInput``.

    Handles wrapped ``{"arguments": <inner>, ...<flattened>}`` shapes safely without
    allowing an unwrapped tool argument named ``"arguments"`` to match an unrelated call.
    """
    try:
        if not isinstance(raw_input, dict) or not raw_input:
            return ()
        if (
            len(raw_input) == 1
            and "arguments" in raw_input
            and raw_input["arguments"] is None
        ):
            return _dedupe_sigs(
                [signature_key(tool_name, {}), signature_key(tool_name, raw_input)]
            )
        inner = raw_input.get("arguments")
        if isinstance(inner, dict):
            is_wrapper = len(raw_input) == 1
            if not is_wrapper:
                expected_len = len(inner) + (0 if "arguments" in inner else 1)
                if len(raw_input) == expected_len and raw_input.keys() == (
                    inner.keys() | {"arguments"}
                ):
                    is_wrapper = all(
                        _bounded_equal(raw_input[k], inner[k])
                        for k in inner
                        if k != "arguments"
                    )
            if is_wrapper:
                return _dedupe_sigs(
                    [signature_key(tool_name, inner), signature_key(tool_name, raw_input)]
                )
        return _dedupe_sigs([signature_key(tool_name, raw_input)])
    except Exception:  # noqa: BLE001 - defensive: rawInput is untrusted ACP wire data
        return ()


_CLI_LAZY_TOOL_NAME = "call_mcp_tool"
_EAGER_TOOL_PREFIX = "mcp_"
_PLANNER_MAX_STEPS = 256
_PLANNER_MODE_KEYS = {
    "exit_plan_mode": "plan",
    "enter_plan_mode": "reason",
}


def _bridge_envelope(tool_call: dict[str, Any]) -> dict[str, Any] | None:
    """The ``rawInput``/``args`` envelope when both are dicts and agree (or only one is present).

    Live-measured unified-CLI 1.5.29 frames carry identical content in ``rawInput`` and
    ``args``; a disagreement between them — including one side replaced by a non-dict while the
    other is still present — is treated as manipulation and rejected.
    """
    raw_input = tool_call.get("rawInput")
    args = tool_call.get("args")
    if isinstance(raw_input, dict) and isinstance(args, dict):
        return raw_input if _bounded_equal(raw_input, args) else None
    if raw_input is not None and args is not None and (isinstance(raw_input, dict)) != (isinstance(args, dict)):
        return None  # asymmetric split-brain: mirrored keys disagree on kind → manipulation
    if isinstance(raw_input, dict):
        return raw_input
    if isinstance(args, dict):
        return args
    return None


def _unwrap_bridge_arguments(raw_input: Any, *, server_name: str, tool_name: str) -> Any:
    """A lazy ``call_mcp_tool`` envelope carries the real MCP arguments under ``Arguments``.

    Signature correlation must use the underlying identity (tool name + arguments) that the
    vendor later delivers to ``tools/call``, not the wrapper frame shape. Unwraps only when the
    envelope names THIS session's bridge server and the tool registered for the call, so an
    unrelated payload that happens to carry the same key names is never unwrapped.
    """
    if (
        isinstance(raw_input, dict)
        and raw_input.get("ServerName") == server_name
        and raw_input.get("ToolName") == tool_name
    ):
        inner = raw_input.get("Arguments")
        if isinstance(inner, dict):
            return inner
    return raw_input


def _cli_1529_match(
    tool_call: dict[str, Any], server_name: str, tool_names: Collection[str]
) -> tuple[str, dict[str, Any]] | None:
    """Strict allowlist match for meta-less unified-CLI 1.5.29 bridge-call frames.

    Returns ``(underlying_tool_name, arguments_for_signature_purposes)`` or ``None``. Only the
    two live-measured shapes are recognized:

    * lazy (the >=1.5.26 default): a native ``call_mcp_tool`` wrapper whose envelope carries
      ``ServerName``/``ToolName`` exactly matching this session's declared bridge server and tool;
    * eager: the vendor-flattened synthetic name ``mcp_<server>_<tool>`` for a declared pair.

    Foreign servers, undeclared tools, wrong types, empty strings, crafted near-miss names, and
    native file/shell tools all fail closed to ``None`` (#81 zero-escape invariant).
    """
    name = tool_call.get("name")
    if not isinstance(name, str) or not name:
        return None
    if name == _CLI_LAZY_TOOL_NAME:
        envelope = _bridge_envelope(tool_call)
        if envelope is None:
            return None
        server = envelope.get("ServerName")
        tool = envelope.get("ToolName")
        arguments = envelope.get("Arguments")
        if (
            not isinstance(server, str)
            or server != server_name
            or not isinstance(tool, str)
            or not tool
            or tool not in tool_names
        ):
            return None
        if arguments is None:
            arguments = {}
        elif not isinstance(arguments, dict):
            return None  # malformed Arguments type → fail closed (no silent {} substitution)
        return tool, arguments
    if name.startswith(_EAGER_TOOL_PREFIX):
        prefix = _EAGER_TOOL_PREFIX + server_name + "_"
        if not name.startswith(prefix):
            return None
        tool = name[len(prefix):]
        if not tool or tool not in tool_names:
            return None
        raw_input = tool_call.get("rawInput")
        args = tool_call.get("args")
        if isinstance(raw_input, dict) and isinstance(args, dict) and not _bounded_equal(raw_input, args):
            return None
        if raw_input is not None and args is not None and (isinstance(raw_input, dict)) != (isinstance(args, dict)):
            return None  # asymmetric split-brain on the mirrored keys → manipulation
        arguments = raw_input if isinstance(raw_input, dict) else (args if isinstance(args, dict) else {})
        return tool, arguments
    return None


def _vendor_planner_update_steps(update: dict[str, Any]) -> bool:
    """Strict structural proof that a frame is the vendor's internal planner bookkeeping
    notification ``update_steps`` (issue #209) — captured shape from live unified-CLI 1.5.29 runs:

        {"name": "update_steps", "kind": "other", "status": in_progress|completed,
         "rawInput"/"args": {"steps": [{"status": str, "title": str}, ...]},
         locations absent/None/[], no content}

    Pure planning metadata with no file/shell/network payload. Every deviation fails closed:
    extra envelope keys (Path/Command/...), non-list or oversized steps, step elements with wrong
    types or extra keys, populated locations/content, split-brain rawInput/args carriers, and any
    other name/kind all return ``False`` so the foreign tripwire fires as before (#81 invariant).
    The caller's meta-absence gate has already run; this helper only proves the frame shape.
    """
    if str(update.get("name") or "") != "update_steps":
        return False
    if str(update.get("kind") or "") != "other":
        return False
    locations = update.get("locations")
    if locations is not None and locations != []:
        return False  # any real file-path carrier rejects — planner frames carry none
    if update.get("content"):
        return False  # absent/None/empty ok; any truthy payload rejects
    envelope = _bridge_envelope(update)
    if not isinstance(envelope, dict):
        return False
    if set(envelope.keys()) != {"steps"}:
        return False  # Path/Command/Content or any other surplus key → manipulation
    steps = envelope.get("steps")
    if not isinstance(steps, list) or len(steps) > _PLANNER_MAX_STEPS:
        return False
    for step in steps:
        if not isinstance(step, dict):
            return False
        if set(step.keys()) != {"status", "title"}:
            return False
        if not isinstance(step.get("status"), str) or not isinstance(step.get("title"), str):
            return False
    return True


def _vendor_planner_mode_transition(update: dict[str, Any]) -> bool:
    """Strict structural proof that a frame is the vendor orchestrator's internal
    planner mode-transition notification (issue #298) — captured live on unified-CLI 1.6.4:

        {"name": "exit_plan_mode", "kind": "other", "status": in_progress|completed,
         "rawInput"/"args": {"plan": str}, locations absent/None/[], no content}
        {"name": "enter_plan_mode", "kind": "other", "status": in_progress|completed,
         "rawInput"/"args": {"reason": str}, locations absent/None/[], no content}

    Both are side-effect-free mode toggles (no permission prompt, no workspace writes,
    no shell/network payload). Every deviation fails closed: extra envelope keys
    (Path/Command/...), missing or non-string payload field, populated locations/content,
    split-brain rawInput/args carriers, and any other name/kind return ``False`` so the
    foreign tripwire fires as before (#81 invariant). The caller's meta-absence gate has
    already run; this helper only proves the frame shape.
    """
    name = update.get("name")
    if not isinstance(name, str):
        return False
    required_key = _PLANNER_MODE_KEYS.get(name)
    if required_key is None:
        return False
    if str(update.get("kind") or "") != "other":
        return False
    locations = update.get("locations")
    if locations is not None and locations != []:
        return False  # any real file-path carrier rejects — planner frames carry none
    if update.get("content"):
        return False  # absent/None/empty ok; any truthy payload rejects
    envelope = _bridge_envelope(update)
    if not isinstance(envelope, dict):
        return False
    if set(envelope.keys()) != {required_key}:
        return False  # Path/Command/Content or any other surplus/missing key → manipulation
    return isinstance(envelope.get(required_key), str)


def _bridge_schema_read(update: dict[str, Any], root: str, server_name: str, tool_names: Collection[str]) -> bool:
    """Vendor lazy-load schema read exemption — exact structure only (issue #207 cause B).

    True only for a read-only ``read_file`` frame whose every path carrier agrees and resolves
    exactly to ``<root>/.gemini/antigravity-cli/mcp/<server_name>/<declared-tool>.json``:
    absolute, no ``..`` segments, declared tool name. Anything else — workspace files, token or
    settings files, other servers' schemas, undeclared tools, write/shell tools — is not exempt.
    """
    if not isinstance(root, str) or not root.strip():
        return False
    root_path = PurePosixPath(root)
    if not root_path.is_absolute():
        return False
    name = update.get("name")
    if not isinstance(name, str) or name != "read_file":
        return False  # read-only tool only
    if str(update.get("kind") or "") != "read":
        return False  # live-measured schema-read frames carry kind="read"
    carriers: list[str] = []
    for src in (update.get("rawInput"), update.get("args")):
        if isinstance(src, dict):
            candidate = src.get("Path")
            if isinstance(candidate, str) and candidate:
                carriers.append(candidate)
    locations = update.get("locations")
    if isinstance(locations, list):
        for loc in locations:
            if isinstance(loc, dict):
                candidate = loc.get("path")
                if isinstance(candidate, str) and candidate:
                    carriers.append(candidate)
    if not carriers or len(set(carriers)) != 1:
        return False  # split-brain path carriers → no exemption
    path = carriers[0]
    if not path.startswith("/"):
        return False  # absolute only (live-measured shape)
    parts = PurePosixPath(path).parts
    root_parts = root_path.parts
    if ".." in parts or len(parts) != len(root_parts) + 5:
        return False  # escape segment, or structure length mismatch
    if parts[:len(root_parts)] != root_parts:
        return False  # not under this session's child home
    if parts[len(root_parts):len(root_parts) + 3] != (".gemini", "antigravity-cli", "mcp"):
        return False
    if parts[len(root_parts) + 3] != server_name:
        return False  # exactly this session's bridge server directory
    filename = parts[-1]
    tool = filename[:-5] if filename.endswith(".json") else ""
    return bool(tool) and tool in set(tool_names)


class PermissionGate:
    def __init__(
        self,
        server_name: str,
        tool_names: Collection[str],
        on_foreign_tool_call: Callable[[dict[str, Any]], None] | None = None,
        on_our_tool_completed: Callable[[str, tuple[bytes, ...]], None] | None = None,
        schema_read_root_provider: Callable[[], str | None] | None = None,
    ) -> None:
        self.server_name = server_name
        self.tool_names = frozenset(tool_names)
        self._on_foreign = on_foreign_tool_call
        self._on_our_completed = on_our_tool_completed
        # Optional live provider of the ACP child home (issue #207): enables the lazy schema-read
        # exemption only while the child env is known; unavailable → exemption stays off.
        self._schema_read_root_provider = schema_read_root_provider
        self._lock = threading.Lock()
        self._ours: set[str] = set()  # toolCallIds first seen carrying our _meta
        self._our_tools: dict[str, str] = {}  # toolCallId -> our tool name
        self._our_sig_keys: dict[str, tuple[bytes, ...]] = {}  # toolCallId -> candidate sig_keys
        self._completed_ours: set[str] = set()  # toolCallIds already reported completed
        self._titles: dict[str, str] = {}  # foreign toolCallId -> title (for the log line only)
        self._bridge_frames: set[str] = set()  # declared bridge callIds whose routine frames log at DEBUG

    def _store_sig_keys_locked(self, call_id: str, sig_keys: tuple[bytes, ...]) -> None:
        if call_id in self._completed_ours or not sig_keys:
            return
        self._our_sig_keys[call_id] = sig_keys
        while len(self._our_sig_keys) > _MAX_TRACKED_SIG_KEYS:
            self._our_sig_keys.pop(next(iter(self._our_sig_keys)), None)

    def decide(self, params: dict[str, Any]) -> dict[str, Any]:
        """Response result for a ``session/request_permission`` request."""
        tool_call = params.get("toolCall") if isinstance(params.get("toolCall"), dict) else {}
        options = [o for o in params.get("options") or [] if isinstance(o, dict)]
        raw_meta = tool_call.get("_meta")
        meta_allowed = _our_meta(raw_meta, self.server_name, self.tool_names)
        # The CLI-1.5.29 fallback applies only when the frame carries no _meta at all; an
        # explicit-but-unverified _meta is a manipulation signal → fail closed even when the tool
        # name mimics a declared bridge shape.
        meta_absent = raw_meta is None or raw_meta == {}
        cli_match = (
            _cli_1529_match(tool_call, self.server_name, self.tool_names) if meta_absent else None
        )
        allowed = meta_allowed or cli_match is not None
        for kind in ("allow_once", "reject_once") if allowed else ("reject_once",):
            for option in options:
                if option.get("kind") == kind and option.get("optionId"):
                    if kind == "allow_once":
                        call_id = str(tool_call.get("toolCallId") or "")
                        if call_id:
                            if cli_match is not None:
                                # Signature identity = the underlying MCP call the vendor will deliver.
                                tool_name, raw_input = cli_match
                            else:
                                tool_name = str(tool_call["_meta"]["mcp"]["tool"])
                                raw_input = tool_call.get("rawInput")
                            with self._lock:
                                already_completed = call_id in self._completed_ours
                            extracted_sigs = (
                                _extract_sig_keys(tool_name, raw_input)
                                if not already_completed and isinstance(raw_input, dict) and raw_input
                                else ()
                            )
                            with self._lock:
                                prev_tool = self._our_tools.get(call_id)
                                self._ours.add(call_id)
                                self._our_tools[call_id] = tool_name
                                if (
                                    prev_tool is not None
                                    and prev_tool != tool_name
                                    and not extracted_sigs
                                ):
                                    self._our_sig_keys.pop(call_id, None)
                                if extracted_sigs:
                                    self._store_sig_keys_locked(call_id, extracted_sigs)
                    return {"outcome": {"outcome": "selected", "optionId": option["optionId"]}}
        return CANCELLED_OUTCOME

    def observe_update(self, update: dict[str, Any]) -> None:
        """Tripwire, best effort: native tools may emit no ``tool_call`` update at all.

        Fires only when a call that is not ours reaches ``in_progress`` or ``completed`` (it actually runs).
        A disabled native tool the model merely tries arrives as ``pending``/``failed`` (live 2026-11-23:
        ``write_to_file`` attempted and refused) and is only logged: cancelling there cost a full replay.
        """
        kind = update.get("sessionUpdate")
        if kind not in ("tool_call", "tool_call_update"):
            return
        call_id = str(update.get("toolCallId") or "")
        status = str(update.get("status") or "")
        title = str(update.get("title") or "")[:60]
        raw_input = update.get("rawInput")
        has_raw_input = isinstance(raw_input, dict) and bool(raw_input)
        is_ours_meta = _our_meta(update.get("_meta"), self.server_name, self.tool_names)
        meta_tool = str(update["_meta"]["mcp"]["tool"]) if is_ours_meta else ""

        hash_tool = ""
        if call_id and has_raw_input:
            with self._lock:
                if call_id not in self._completed_ours:
                    if is_ours_meta:
                        prev_tool = self._our_tools.get(call_id)
                        if (
                            status != "completed"
                            or call_id not in self._our_sig_keys
                            or prev_tool != meta_tool
                        ):
                            hash_tool = meta_tool
                    elif call_id in self._ours:
                        known_tool = self._our_tools.get(call_id) or ""
                        if known_tool and (
                            status != "completed" or call_id not in self._our_sig_keys
                        ):
                            hash_tool = known_tool

        sig_source = (
            raw_input if is_ours_meta
            else _unwrap_bridge_arguments(raw_input, server_name=self.server_name, tool_name=hash_tool)
        )
        extracted_sigs = _extract_sig_keys(hash_tool, sig_source) if hash_tool else ()

        completed_tool: str | None = None
        completed_sigs: tuple[bytes, ...] = ()
        foreign = False
        log_title = "-"
        with self._lock:
            if is_ours_meta:
                if call_id:
                    prev_tool = self._our_tools.get(call_id)
                    self._ours.add(call_id)
                    self._our_tools[call_id] = meta_tool
                    if prev_tool is not None and prev_tool != meta_tool and not extracted_sigs:
                        self._our_sig_keys.pop(call_id, None)
                    if extracted_sigs and (
                        status != "completed"
                        or call_id not in self._our_sig_keys
                        or (prev_tool is not None and prev_tool != meta_tool)
                    ):
                        self._store_sig_keys_locked(call_id, extracted_sigs)
                    if status == "completed" and call_id not in self._completed_ours:
                        self._completed_ours.add(call_id)
                        completed_tool = meta_tool
                        completed_sigs = self._our_sig_keys.pop(call_id, ())
            elif call_id and call_id in self._ours:
                if (
                    extracted_sigs
                    and self._our_tools.get(call_id) == hash_tool
                    and (status != "completed" or call_id not in self._our_sig_keys)
                ):
                    self._store_sig_keys_locked(call_id, extracted_sigs)
                if status == "completed" and call_id not in self._completed_ours:
                    self._completed_ours.add(call_id)
                    completed_tool = self._our_tools.get(call_id)
                    completed_sigs = self._our_sig_keys.pop(call_id, ())
            else:
                if call_id and title:
                    self._titles[call_id] = title
                log_title = (self._titles.get(call_id) if call_id else title) or "-"
                foreign = True

        if completed_tool and self._on_our_completed:
            self._on_our_completed(completed_tool, completed_sigs)
        if foreign:
            # Routine pre-permission lifecycle frames of our own declared bridge calls
            # (and tripwire-exempt vendor bookkeeping frames) log at DEBUG so WARNING
            # stays a real signal for actual native tool activity or failures.
            # The #81 tripwire and decide() behavior are completely unchanged.
            suppressed = self._suppresses_tripwire(update)
            raw_meta = update.get("_meta")
            declared_pending = (
                status == "pending"
                and (raw_meta is None or raw_meta == {})
                and bool(self.server_name)
                and bool(self.tool_names)
                and log_title.startswith(f"Run mcp_{self.server_name}_")
                and log_title[len(f"Run mcp_{self.server_name}_") :] in self.tool_names
            )
            with self._lock:
                if (suppressed or declared_pending) and call_id:
                    self._bridge_frames.add(call_id)
                routine = (
                    suppressed
                    or declared_pending
                    or (call_id in self._bridge_frames and status in ("", "pending"))
                )
            log.log(
                logging.DEBUG if routine and status != "failed" else logging.WARNING,
                "acp-mcp: native tool_call %s status=%s title=%s",
                kind,
                status or "-",
                log_title,
            )
            if status in ("in_progress", "completed") and self._on_foreign:
                if not suppressed:
                    self._on_foreign(update)

    def _suppresses_tripwire(self, update: dict[str, Any]) -> bool:
        """Vendor lifecycle mechanics for declared bridge calls — log-only grace (issue #207).

        Two strictly proven shapes are exempt from the foreign fire while they merely run:

        * a meta-less ``in_progress`` frame that :func:`_cli_1529_match` proves is this session's
          declared loopback bridge call (the vendor emits it before the permission request);
        * the lazy schema ``read_file`` of exactly ``<child home>/.gemini/antigravity-cli/mcp/
          <server>/<declared-tool>.json`` (see :func:`_bridge_schema_read`), at any status;
        * the vendor planner bookkeeping frame ``update_steps`` in its exact captured shape
          (:func:`_vendor_planner_update_steps`) — pure planning metadata, exempt at any status;
        * the vendor orchestrator mode-transition frames ``exit_plan_mode`` / ``enter_plan_mode``
          in their exact captured shapes (:func:`_vendor_planner_mode_transition`) — exempt at
          any status, never allowed through :meth:`decide`.

        Everything else keeps firing immediately: unapproved ``completed`` frames, native tools,
        foreign servers/tools, explicit-but-unverified ``_meta``, escape paths (#81 invariant).
        """
        raw_meta = update.get("_meta")
        if raw_meta is not None and raw_meta != {}:
            return False  # explicit-but-unverified _meta → same fail-closed contract as decide() (#206)
        if _vendor_planner_update_steps(update):
            return True  # issue #209 — vendor planner bookkeeping frame, log-only (caller warns above)
        if _vendor_planner_mode_transition(update):
            return True  # issue #298 — vendor planner mode toggle, log-only (caller warns above)
        if str(update.get("status") or "") == "in_progress":
            call_id = str(update.get("toolCallId") or "")
            if call_id and _cli_1529_match(update, self.server_name, self.tool_names) is not None:
                return True  # leading lifecycle frame of a declared bridge call — gated by decide()
        provider = self._schema_read_root_provider
        if provider is not None:
            try:
                root = provider()
            except Exception:  # noqa: BLE001 - defensive: provider failure must never suppress detection
                root = None
            if isinstance(root, str) and root and _bridge_schema_read(update, root, self.server_name, self.tool_names):
                return True
        return False
