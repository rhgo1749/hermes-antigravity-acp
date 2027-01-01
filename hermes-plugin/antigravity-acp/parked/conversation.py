"""PlanC components 5-8: per-conversation turn state, interrupt/deadline/abandonment, liveness.

One ``Conversation`` per Hermes conversation key (process-global registry). It owns one warm agy child (through
the account mux) and, per ACP session, one parked MCP endpoint. ``run()`` serves one ``chat.completions.create``:
it classifies the request with ``matcher.classify`` and either answers parked MCP calls and keeps reading the same
prompt (``resume_held``), sends a delta on the same idle session (``continue``), or retires the session and starts
a fresh one with a full text replay (``replay``). The plugin never executes a tool: a parked ``tools/call`` is
returned to Hermes as ``tool_calls`` and answered with the tool row Hermes sends next.

Concurrency model:
- Every ACP session has a generation number. Events carry it; anything from an older generation is dropped (a
  stale ``tools/call`` is answered ``isError`` at once and never handed to Hermes).
- ``self.lock`` guards state only and is never held while waiting on agy (spawn, session/new and the prompt run
  without it), so ``cancel()`` always gets it quickly.
- Callbacks from the connection reader / MCP threads never take ``self.lock`` except the deadline path, which is
  safe because those threads hold no connection lock.
Rule (plan component 4): a cancelled session is never prompted again; the next request starts a fresh session.
"""

from __future__ import annotations

import base64
import binascii
import contextlib
import contextvars
import hashlib
import importlib.util
import inspect
import json
import logging
import os
import queue
import re
import secrets
import shutil
import sys
import tempfile
import threading
import weakref
import time
import unicodedata
from collections.abc import Callable, Mapping
from dataclasses import replace
from pathlib import Path
from typing import Any, TypeGuard

try:
    import fcntl as _fcntl
except ImportError:  # pragma: no cover - Windows
    _fcntl = None

from . import plugin_config as _plugin_config
from ._hermes_seam import (
    get_auxiliary_call_task,
    get_current_write_origin,
    get_runtime_session_env,
    is_delegated_child_context,
)
from ._upstream import _AUTH_RE, _RATE_LIMIT_RE, get_hermes_home
from .acp_connection import AcpConnection, AcpError, AcpProcessExit
from .usage_contract import (
    CACHE_SOURCE_HOP_DELTA_CARRY_FORWARD,
    CACHE_SOURCE_HOP_DELTA_PROJECTION,
    CACHE_SOURCE_RATIO_PROJECTION,
    COMPLETION_SOURCE_HOP_DELTA,
    COMPLETION_SOURCE_LOCAL_ESTIMATE,
    PROMPT_SOURCE_LOCAL_ESTIMATE,
    PROMPT_SOURCE_USAGE_UPDATE,
    cache_ratio_tokens,
    estimate_tokens,
    estimated_completion_usage,
    hop_delta_measured_ratio,
    hop_delta_output_tokens,
    hop_delta_ratio_tokens,
    image_estimate_tokens,
    occupancy_anchor_tokens,
    parse_turn_usage_snapshot,
    usage_update_valid,
)
from .usage_store import (
    delete_parked_checkpoint,
    load_parked_checkpoint,
    parked_resume_enabled,
    parked_resume_ttl_seconds,
    record_in_turn_usage_delta,
    save_parked_checkpoint,
)
from .matcher import (
    TurnView,
    AUDIO_PART_TYPE,
    IMAGE_PART_TYPES,
    _text,
    audios,
    canonical_args,
    classify,
    collect_image_hashes_from_seen,
    disk_prefix_matches,
    durable_fingerprint_from_seen,
    explain_mismatch,
    fingerprint,
    images,
    project,
    trailing_tool_round,
    view_after,
)
from .parked_mcp import (
    DEFAULT_DEADLINE_SECONDS,
    ParkedCall,
    ParkedMcpServer,
    is_valid_mcp_server_name,
)
from .permission import PermissionGate
from .session import AcpSession, new_session, resume_session, switch_model
from .vendor_digest import vendor_turn_digest

logger = logging.getLogger(__name__)


def _stable_mcp_server_name(key: str) -> str:
    """Deterministic opaque ``hermes-<8hex>`` MCP server name per keyed conversation.

    Keeping one server name across idle reaping and disk-backed ``session/resume`` prevents
    the model from calling stale ``mcp_hermes-<old>_*`` prefixes recorded in the native
    trajectory and avoids leaking orphaned per-server schema cache directories on disk.
    """
    return "hermes-" + hashlib.sha256(key.encode("utf-8", errors="surrogatepass")).hexdigest()[:8]

STEP_DEADLINE_SECONDS = 300.0  # per model step (no ACP activity); covers long xhigh thinking steps (< 900s watchdog)
COLLECT_WINDOW_SECONDS = _plugin_config.COLLECT_WINDOW_SECONDS_DEFAULT  # 0.05s: gather near-simultaneous tools/call into one tool_calls
COLLECT_WINDOW_MAX_SECONDS = _plugin_config.COLLECT_WINDOW_SECONDS_MAX
IDLE_TTL_SECONDS = 1800.0  # an idle conversation's warm agy child is reaped after this
MAX_IDLE_WARM = 4  # process-wide cap on idle conversations that still hold a warm agy child (LRU beyond it)
# agy_acp_server 1.5.2 spawns a localharness_external (~180 MiB) per session/new and session/close does not reap it.
# Recycling the warm child after a few session opens bounds RSS while normal continue/resume_held stays on 1 child.
MAX_SESSIONS_PER_CONN = 3
DEFAULT_MAX_FAILOVERS = 1
STEP_DEADLINE_ENV = "HERMES_ANTIGRAVITY_ACP_MCP_STEP_DEADLINE_SECONDS"
COLLECT_WINDOW_ENV = _plugin_config.COLLECT_WINDOW_SECONDS_ENV
IDLE_TTL_ENV = "HERMES_ANTIGRAVITY_ACP_MCP_IDLE_TTL_SECONDS"
MAX_IDLE_WARM_ENV = "HERMES_ANTIGRAVITY_ACP_MCP_MAX_IDLE_WARM"
MAX_SESSIONS_PER_CONN_ENV = "HERMES_ANTIGRAVITY_ACP_MCP_MAX_SESSIONS_PER_CONN"
MAX_FAILOVERS_ENV = "HERMES_ANTIGRAVITY_ACP_MCP_MAX_FAILOVERS"
OPEN_LOCK_FILE_ENV = "HERMES_ANTIGRAVITY_ACP_OPEN_LOCK_FILE"
_ISOLATED_HOME_ENV = "HERMES_ANTIGRAVITY_ACP_ISOLATED_HOME"

# Process-wide lock serializing agy child spawn + session/new so concurrent conversations
# (e.g. main chat + auxiliary compression/review) do not race on shared Keychain/OAuth state.
_GLOBAL_ACP_OPEN_LOCK = threading.Lock()


@contextlib.contextmanager
def _acp_open_guard():
    """Serialize ACP child spawn + session/new across threads (always) and processes (opt-in lockfile).

    Reads process-level ``HERMES_ANTIGRAVITY_ACP_OPEN_LOCK_FILE`` (or ``.acp-open.lock`` inside an
    existing ``HERMES_ANTIGRAVITY_ACP_ISOLATED_HOME`` directory) when present; set to ``off`` to
    keep in-process thread serialization only.
    """
    raw_lock = str(os.environ.get(OPEN_LOCK_FILE_ENV) or "").strip()
    lock_file: Path | None = None
    if raw_lock.lower() in ("0", "false", "none", "off"):
        lock_file = None
    elif raw_lock:
        lock_file = Path(raw_lock).expanduser()
    else:
        iso = str(os.environ.get(_ISOLATED_HOME_ENV) or "").strip()
        if iso:
            iso_path = Path(iso).expanduser()
            if iso_path.is_dir():
                lock_file = iso_path / ".acp-open.lock"

    with _GLOBAL_ACP_OPEN_LOCK:
        fd: int | None = None
        if lock_file is not None and _fcntl is not None:
            try:
                lock_file.parent.mkdir(parents=True, exist_ok=True)
                fd = os.open(str(lock_file), os.O_CREAT | os.O_RDWR, 0o600)
                _fcntl.flock(fd, _fcntl.LOCK_EX)
            except OSError:
                if fd is not None:
                    try:
                        os.close(fd)
                    except OSError:
                        pass
                    fd = None
        try:
            yield
        finally:
            if fd is not None:
                try:
                    _fcntl.flock(fd, _fcntl.LOCK_UN)
                except OSError:
                    pass
                try:
                    os.close(fd)
                except OSError:
                    pass

# Issue #170: the dedicated per-conversation working directory used to be created under
# TMPDIR, which Hermes points at the pruned ``cache/scratch`` tree. An empty directory that
# is never written to reads as idle after SCRATCH_MAX_IDLE_HOURS, so the host pruner deletes
# the entry and SIGTERMs the ACP child rooted in it -- permanently breaking the parked
# conversation (every retry respawns on the deleted path). The directory now lives under the
# Hermes home's cache tree, which nothing prunes, and ``_connection()`` recreates it on the
# spawn path if it is nevertheless removed externally.
ACP_CWD_PREFIX = "acp-mcp-cwd-"


def _acp_cwd_root() -> Path:
    """``<hermes home>/cache/acp-cwd`` -- the unpruned root for conversation working dirs."""
    root = get_hermes_home() / "cache" / "acp-cwd"
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    return root


def _make_acp_cwd() -> str:
    """Create one empty dedicated working directory for a conversation (contract H1)."""
    return tempfile.mkdtemp(prefix=ACP_CWD_PREFIX, dir=str(_acp_cwd_root()))


def default_max_failovers() -> int:
    """Resolve bounded in-turn failover limit (env > config.yaml > default), clamped 0..2."""
    value = _plugin_config.resolve_int("max_failovers", MAX_FAILOVERS_ENV, DEFAULT_MAX_FAILOVERS)
    return max(0, min(value, 2))
GUARD_TEXT = "already executed; its result is in the conversation above"
NUDGE_TEXT = ("Your last reply was only {reply!r}, which looks cut off. Reply again with your complete answer to the "
              "user's latest request.")
GUARD_LOOP_TEXT = "The result of the last step is already in the conversation above; send 'continue' to proceed."
REPLAY_BUSY_TEXT = "context replay in progress; no tool calls yet"
_SYS_MSG_RE = re.compile(r"<system-message>\n(.*?)\n</system-message>", re.DOTALL)
_SYS_MSG_DEDUPE_MIN_CHARS = 200
_SYS_MSG_OMITTED = "<system-message>(unchanged from earlier in this session)</system-message>"
_SYS_MSG_LATER = "<system-message>(same text is repeated in full later in this prompt)</system-message>"


def _sys_digests(text: str) -> set[str]:
    return {hashlib.sha256(m.group(1).encode("utf-8")).hexdigest() for m in _SYS_MSG_RE.finditer(text)
            if len(m.group(1)) >= _SYS_MSG_DEDUPE_MIN_CHARS}


def dedupe_system_messages(text: str, seen: set[str] | None, later: set[str] | frozenset[str] = frozenset()) -> str:
    """Replace large ``<system-message>`` blocks already sent in this ACP session with a one-line placeholder.

    ``later``: digests whose full copy appears later in the same prompt (replay renders ACTIVE_REQUEST and its
    progress before history, so the copy the model must act on stays complete and history copies point forward).
    Only called on outgoing text rendered for agy (never on matcher inputs), so prefix fingerprints stay exact.
    """
    if seen is None or "<system-message>" not in text:
        return text

    def repl(m: re.Match[str]) -> str:
        body = m.group(1)
        if len(body) < _SYS_MSG_DEDUPE_MIN_CHARS:
            return m.group(0)
        digest = hashlib.sha256(body.encode("utf-8")).hexdigest()
        if digest in later:
            return _SYS_MSG_LATER
        if digest in seen:
            return _SYS_MSG_OMITTED
        seen.add(digest)
        return m.group(0)

    return _SYS_MSG_RE.sub(repl, text)


def degenerate(text: str) -> bool:
    """A final reply made only of punctuation (e.g. a lone ``}``): Gemini sometimes ends a long tool turn this way
    (seen 2026-11-23: 47 output tokens, content ``}``). Empty text is left to Hermes' own empty-reply handling."""
    stripped = text.strip()
    return bool(stripped) and len(stripped) <= 8 and all(unicodedata.category(c).startswith("P") for c in stripped)


# ---- usage semantics (shared contract; docs/acp-usage-telemetry.md) -----------------------------------------
# ACP ``usage_update`` frames carry (``used``/``size``) readings whose vendor semantics were long
# documented as unverified per-model-call consumption deltas. Ungated exposure of those values made
# every Hermes reader integrate frame snapshots as consumption (issue #6 class; #194 chain audit:
# 25.39M "tokens" that were a frame integral) — that violation shape stays pinned shut. Issue #219
# measured the readings on unified-CLI 1.5.29 (two-turn isolated unit probe): token-scale deltas of
# single-request context occupancy against a constant window size, so the LAST frame passing the
# contract's gates (``usage_update_valid`` + both values present + ``0 < used <= size``, all owned by
# ``usage_contract.py``) may serve as the prompt-side anchor of ``completion.usage`` — stamped with an
# explicit ``prompt_tokens_source`` provenance marker while ``estimated=True`` keeps its meaning.
# Everything else stays exactly as before: frames remain an explicitly unverified observation channel,
# and the ``session/prompt`` result breakdown (a per-turn consumption sum; #102) may never enter
# ``completion.usage`` in any form.
# The magnitude gates that used to police the breakdown (8x growth #87, window cap #99) and their
# baselines/limit tracking were retired with #102 and stay retired: the estimate needs no gate because it
# is derived from text this adapter observed, bounded by what it sent.
_CONTEXT_OBSERVATION_SOURCE = "acp.session/update:usage_update"
_USAGE_OBSERVATION_SEMANTICS = ("usage_update.used is per-model-call consumption delta, not billing usage "
                                "and not verified cumulative context occupancy; size is the context window")
_USAGE_SCOPE_UNVERIFIED = "unverified_server_semantics"  # no runtime verdict store here: label honestly
# Frame validity and the token estimator live in ONE owner shared with the
# Replay engine: ``usage_contract.py``.  Do not re-fork them here.


def _nonnegative_int(value: Any) -> TypeGuard[int]:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


class ProviderError(RuntimeError):
    """Typed failure surfaced to Hermes; text never carries child stderr bytes."""


class CancelledByUser(ProviderError):
    """Hermes interrupted the request (``client.cancel()``); not retryable."""


class RateLimited(ProviderError):
    """agy's harness reported a 429 / RESOURCE_EXHAUSTED on the bound mux lane.

    Issue #116: ``run()`` may spend its bounded failover budget retrying this
    on a freshly spawned mux (healthy lane); every other failure class
    surfaces unchanged.
    """


class ModelUnsupported(ProviderError):
    """The bound mux lane rejected the requested model as unsupported/unavailable."""


class StepTimeout(ProviderError):
    """No ACP activity for a whole model step."""


def _normalize_schema_types(node: Any) -> Any:
    """Rewrite JSON-Schema ``type`` arrays into shapes agy's Go parser accepts.

    agy_acp_server 1.5.2 unmarshals every MCP ``inputSchema`` node into a Go
    struct whose ``type`` field is a plain string, so a spec-legal union such as
    ``"type": ["number", "string"]`` aborts the whole session with ``Agent
    execution error: json: cannot unmarshal array into Go struct field .type of
    type string``.  Hermes' own tool-schema sanitizer already rewrites that shape
    for its provider payloads (``{"anyOf": [{"type": "number"}, {"type":
    "string"}]}``); the parked bridge reads the raw registry schema, so the
    rewrite is repeated here rather than importing Core internals.

    Duplicate kinds deduplicate; ``["X", "null"]`` collapses to ``{"type":
    "X"}``; several distinct non-null kinds become ``anyOf``.  An all-``null``
    (or empty) array drops the key.  Where a produced union would replace an
    ``anyOf`` already on the node, BOTH constraints are kept under ``allOf``
    (appended to an existing ``allOf``) regardless of key order.  A sibling
    ``items`` moves into the union's ``{"type": "array"}`` branch, since
    JSON-Schema applies ``items`` to array instances only.  Free-form object
    nodes (``"type": "object"`` with no non-empty ``properties``, no explicit
    ``additionalProperties``, and no ``patternProperties``/``allOf``/``anyOf``/
    ``oneOf``) also receive ``"additionalProperties": True`` because
    ``agy_acp_server`` / unified Antigravity CLI validates empty-``properties``
    object schemas (as emitted by Hermes' schema sanitizer) as closed (issue
    #301).  Input containers are never mutated.
    """
    if isinstance(node, dict):
        out: dict[str, Any] = {}
        union: list[str] | None = None
        for key, value in node.items():
            if key == "type" and isinstance(value, list):
                kinds = list(dict.fromkeys(k for k in value if isinstance(k, str) and k != "null"))
                if len(kinds) == 1:
                    out["type"] = kinds[0]
                elif len(kinds) > 1:
                    union = kinds
                continue
            out[key] = _normalize_schema_types(value)
        if union is not None:
            branches: list[dict[str, Any]] = [{"type": k} for k in union]
            if "array" in union and "items" in out:
                # ``items`` constrains array instances only: attach it to that branch.
                items = out.pop("items")
                for branch in branches:
                    if branch["type"] == "array":
                        branch["items"] = items
            if "anyOf" in out:
                # Keep both constraints alive whichever order the keys arrived in.
                combined: list[Any] = []
                existing_all = out.pop("allOf", None)
                if isinstance(existing_all, list):
                    combined.extend(existing_all)
                combined.append({"anyOf": out.pop("anyOf")})
                combined.append({"anyOf": branches})
                out["allOf"] = combined
            else:
                out["anyOf"] = branches
        if (
            out.get("type") == "object"
            and "additionalProperties" not in out
            and not out.get("properties")
            and not any(k in out for k in ("patternProperties", "allOf", "anyOf", "oneOf"))
        ):
            out["additionalProperties"] = True
        return out
    if isinstance(node, list):
        return [_normalize_schema_types(item) for item in node]
    return node


_MODEL_UNSUPPORTED_RE = re.compile(
    r"(?:"
    r"\b(?:unsupported|unknown|unavailable|disallowed)[_ -]+model\b"
    r"|\bmodel(?:[_ -]+(?:id|name))?(?:\s+['\"`]?[A-Za-z0-9._:-]+['\"`]?)?\s+(?:is\s+)?"
    r"(?:not\s+(?:supported|available|found|offered|allowed|enabled|accessible)"
    r"|unsupported|unavailable|unknown|does\s+not\s+exist)\b"
    r"|\b(?:does not|doesn't)\s+(?:support|offer)\s+(?:requested\s+)?model\b"
    r"|\bmodel[_ -](?:not[_ -]found|unavailable|unsupported)\b"
    r"|\bprovider\s+model-unsupported\s+failure\b"
    r")",
    re.IGNORECASE,
)


def _mux_model_env_value(model: str | None) -> str:
    value = str(model or "").strip()
    if not value or value in ("antigravity-acp", "antigravity-acp-mcp"):
        return ""
    return value


# Contract with the account mux's in-band provider-error guard: when automatic
# replay is unsafe (native tool activity already happened in the turn or the
# official server's own reconnect failed), the synthetic JSON-RPC error carries
# this marker and deliberately NO retryable quota signature.  The lane is still
# quarantined in the mux's account health state, so the warm child must be
# dropped (issue #116), but the turn must never be replayed in-turn.
_REPLAY_SUPPRESSED = "automatic replay is suppressed"


class _OpenFailure(Exception):
    """Classified opener failure handed from a spawn/resume thread to its polling thread (issue #255).

    The worker detaches and closes the failed connection without retiring the generation, then returns this
    error. The polling thread calls ``_fail`` after the worker exits. Calling ``_fail`` in the worker would
    advance ``self.gen`` before a possibly slow ``conn.close()`` finishes, letting the genuine-supersede check
    mask the real error.
    """

    def __init__(self, reason: str, exc: ProviderError) -> None:
        super().__init__(str(exc))
        self.reason = reason
        self.exc = exc


def _provider_failure_class(payload: BaseException) -> str | None:
    """Fixed provider-failure class of a failed prompt, or None (issue #116).

    ``AcpProcessExit`` carries the capture-time, severity-gated class the
    connection reader computed; its message is the no-echo diagnostic whose
    line/byte counts must never be string-matched (the Replay engine's
    historical 401/403/429-bytes class).  JSON-RPC errors carry the
    server/mux-authored ``rpc_message`` — the same structured surface the mux
    itself classifies and the Replay engine's failover predicate consumes;
    arbitrary exception text is never scanned.
    """
    if isinstance(payload, AcpProcessExit):
        if payload.retry_class == "rate-limit":
            return "quota"
        if payload.retry_class == "authentication":
            return "auth"
        return None
    text = getattr(payload, "rpc_message", None)
    if not isinstance(text, str):
        return None
    if _REPLAY_SUPPRESSED in text:
        return "replay-suppressed"
    if _RATE_LIMIT_RE.search(text):
        return "quota"
    if _AUTH_RE.search(text):
        return "auth"
    if _MODEL_UNSUPPORTED_RE.search(text):
        return "model-unsupported"
    return None


def mcp_tools(tools: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    out, seen = [], set()
    for entry in tools or []:
        fn = entry.get("function") if isinstance(entry, dict) and entry.get("type") == "function" else entry
        if not isinstance(fn, dict) or not fn.get("name") or fn["name"] in seen:
            continue
        seen.add(fn["name"])
        params = fn.get("parameters") if isinstance(fn.get("parameters"), dict) else {"type": "object"}
        out.append({"name": fn["name"], "description": str(fn.get("description") or ""),
                    "inputSchema": _normalize_schema_types(params)})
    return out


MAX_PROMPT_IMAGES = 8  # bounded: newest N attached; Hermes already replays only its recent window (default 3)
# Issue #249 Link-3 — inline audio bounds, mirroring the image lane's design and security pattern. The core caps a
# native clip at 50 MiB / 20 min on its own send path; the plugin adds a stricter per-clip ceiling so one prompt can
# never flood the JSON-RPC stdio line, plus the newest-N count cap identical in spirit to MAX_PROMPT_IMAGES. Stage-1
# wire probes on the deployed surface heard inline audio cleanly at short lengths and degraded past ~5 s clips, so
# these caps stay generous for voice notes while remaining bounded; oversize never leaks raw base64 into a prompt.
MAX_PROMPT_AUDIOS = 4
MAX_PROMPT_AUDIO_BYTES = 2 * 1024 * 1024
# Core entry validation admits wav/mp3 today; the map covers the wider format vocabulary defensively (unknown or
# malformed parts fall back to a safe text marker — never raw base64 in prompt text).
_AUDIO_MIME_BY_FORMAT = {
    "wav": "audio/wav", "mp3": "audio/mpeg", "mpeg": "audio/mpeg", "ogg": "audio/ogg", "opus": "audio/ogg",
    "flac": "audio/flac", "m4a": "audio/mp4", "mp4": "audio/mp4", "aac": "audio/aac", "webm": "audio/webm",
}
_AUDIO_MIME_BY_EXACT = {
    "audio/wav": "audio/wav", "audio/x-wav": "audio/wav", "audio/wave": "audio/wav", "audio/mpeg": "audio/mpeg",
    "audio/mp3": "audio/mpeg", "audio/ogg": "audio/ogg", "audio/opus": "audio/ogg", "audio/flac": "audio/flac",
    "audio/mp4": "audio/mp4", "audio/aac": "audio/aac", "audio/webm": "audio/webm",
}
_AUDIO_NOT_ATTACHED = {
    "format": "[audio] (not attached: unsupported audio format)",
    "data": "[audio] (not attached: invalid audio data)",
    "size": f"[audio] (not attached: exceeds the per-clip size limit of {MAX_PROMPT_AUDIO_BYTES // (1024 * 1024)} MiB)",
}


def _audio_mime(fmt: str) -> str | None:
    """MIME for a core ``input_audio`` format token; also accepts full MIME values. None = unsupported."""
    if fmt in _AUDIO_MIME_BY_FORMAT:
        return _AUDIO_MIME_BY_FORMAT[fmt]
    return _AUDIO_MIME_BY_EXACT.get(fmt)


def _audio_b64_ok(data: str) -> bool:
    """Cheap strict-base64 sanity without decoding megabytes twice: length pre-check, then validate decode."""
    if len(data) > ((MAX_PROMPT_AUDIO_BYTES + 2) // 3) * 4 + 4:
        return False
    try:
        base64.b64decode(data, validate=True)
    except (binascii.Error, ValueError):
        return False
    return True
# MEASURED on agy_acp_server 1.5.2 (2026-11-24): USER_INPUT text is hard-truncated at 192,000 UTF-8 bytes,
# silently dropping everything after it (including <ACTIVE_REQUEST> at the tail). Keep replays safely below it.
MAX_REPLAY_BYTES = 180_000
# Issue #217 (measured on the unified-CLI 1.5.29 runtime): ``_meta.antigravity.disabledTools`` is not a
# native-tool kill switch there — listed names stay visible to the model and model-driven attempts reach
# the permission/execute pipeline as foreign frames regardless of meta spelling or placement, tripping
# the fail-closed #81 gate before any decision resolves. A prompt-level routing instruction keeps turns
# on declared bridge tools (isolated probe: 3/3 effective), so ``render_replay`` injects this note into
# the system band whenever a session declares bridge tools. The gate itself stays untouched as backstop.
BRIDGE_TOOL_ROUTING_NOTE = (
    "Tool routing policy: this runtime's built-in/native tools (e.g. run_command, write_file, "
    "edit_file, read_file, search_web) are disabled by host policy — attempting one aborts the "
    "turn. Use only the declared MCP bridge tools for every action."
)
# Issue #244: the guidance above rides only sessions that declare bridge tools; nested
# image-analysis prompts declare none (zero-tool turns), so model-driven native re-entry
# attempts there went unsteered straight into the fail-closed gate. The gate itself stays
# untouched as backstop (#81 invariant); zero-tool turns get their own head-of-band note.
NO_TOOLS_ROUTING_NOTE = (
    "Tool routing policy: this turn declares no tools at all — the runtime's built-in/native "
    "tools (e.g. run_command, write_file, edit_file, read_file, search_web) and any MCP tool "
    "from earlier conversation are unavailable; attempting one aborts the turn immediately. "
    "Answer directly from the attached content and the conversation alone."
)
_HISTORY_TOOL_TRIM_BYTES = 4_000
_HISTORY_TOOL_COMPACT_BYTES = 320
_HISTORY_TOOL_TIGHT_COMPACT_BYTES = 220
_HISTORY_RECENT_TOOL_DETAIL_COUNT = 4
_PROGRESS_COMPACT_LINE_BYTES = 220


def _utf8_bytes(text: str) -> int:
    return len(text.encode("utf-8"))


def _utf8_head(text: str, max_bytes: int) -> str:
    if max_bytes <= 0:
        return ""
    raw = text.encode("utf-8")
    if len(raw) <= max_bytes:
        return text
    return raw[:max_bytes].decode("utf-8", "ignore")


def _utf8_tail(text: str, max_bytes: int) -> str:
    if max_bytes <= 0:
        return ""
    raw = text.encode("utf-8")
    if len(raw) <= max_bytes:
        return text
    tail = raw[-max_bytes:]
    i = 0
    while i < len(tail) and (tail[i] & 0xC0) == 0x80:
        i += 1
    return tail[i:].decode("utf-8", "ignore")


def _trim_utf8_middle(text: str, limit: int, label: str) -> str:
    raw_len = _utf8_bytes(text)
    if raw_len <= limit:
        return text
    note = f"\n[... truncated {raw_len - limit} bytes in {label} ...]\n"
    note_len = _utf8_bytes(note)
    if limit <= note_len + 16:
        return _utf8_head(text, max(0, limit))
    avail = limit - note_len
    head_cap = (avail * 6) // 10
    tail_cap = avail - head_cap
    head = _utf8_head(text, head_cap)
    tail = _utf8_tail(text, tail_cap)
    omitted = max(0, raw_len - _utf8_bytes(head) - _utf8_bytes(tail))
    note = f"\n[... truncated {omitted} bytes in {label} ...]\n"
    out = head + note + tail
    if _utf8_bytes(out) > limit:
        head = _utf8_head(head, max(0, head_cap - (_utf8_bytes(out) - limit)))
        out = head + note + tail
    return out


class _Images:
    """Numbers inline images in render order for one ACP session (same bytes = same number, numbering continues
    across prompts on that session) and builds each prompt's blocks with the images it has not attached yet.

    ``text`` marks image positions with a per-instance random sentinel, never with the visible ``[image #n]``: a user,
    the model or a tool can type that string, and it must not decide where an image lands. ``blocks`` turns every
    sentinel into the visible marker and puts each newly attached image right after its own sentinel."""

    def __init__(self, *, start_number: int = 0) -> None:
        self._offset = max(0, int(start_number))
        self.items: list[tuple[str, str]] = []
        self._index: dict[str, int] = {}
        self._sent = 0
        _hex = secrets.token_hex(6)
        self._tag = "\x1eIMG" + _hex + ":"
        self._aud_tag = "\x1eAUD" + _hex + ":"
        self._sentinel = re.compile(re.escape(self._tag) + r"(\d+)\x1f")
        # One scan pass over both sentinel kinds keeps [image #n]/[audio #m] markers and their inline blocks in
        # exact part order for mixed turns; each kind keeps its own numbering space and newest-N bound.
        self._sentinel_all = re.compile(
            re.escape(self._tag) + r"(?P<img>\d+)\x1f|" + re.escape(self._aud_tag) + r"(?P<aud>\d+)\x1f")
        self.aud_items: list[tuple[str, str]] = []  # inline audio clips in registration order (#249 Link-3)
        self._aud_index: dict[str, int] = {}  # clip bytes -> 1-based number (same clip reused -> same number)
        self._sent_a = 0  # audios already registered into a prompt's text
        # Audio keeps its own numbering space: the constructor's start_number offset shifts IMAGE numbers only, so
        # audio registration (bare 1-based), markers, skip notes and local_n all key off this separate offset.
        self._aud_offset = 0

    @property
    def aud_total_count(self) -> int:
        return self._aud_offset + len(self.aud_items)

    def _audio_marker(self, part: dict[str, Any]) -> str:
        """Sentinel for a valid inline audio clip; a safe fixed marker otherwise -- never the raw base64."""
        extracted = audios([part])
        if not extracted:
            return _AUDIO_NOT_ATTACHED["data"]
        fmt, data = extracted[0]
        mime = _audio_mime(fmt)
        if mime is None:
            return _AUDIO_NOT_ATTACHED["format"]
        if len(data) > ((MAX_PROMPT_AUDIO_BYTES + 2) // 3) * 4 + 4:
            return _AUDIO_NOT_ATTACHED["size"]
        if not _audio_b64_ok(data):
            return _AUDIO_NOT_ATTACHED["data"]
        n = self._aud_index.get(data)
        if n is None:
            n = len(self.aud_items) + 1
            self._aud_index[data] = n
            self.aud_items.append((mime, data))
        return f"{self._aud_tag}{n}\x1f"

    @property
    def total_count(self) -> int:
        return self._offset + len(self.items)

    def image_sentinel(self, mime: str, data: str) -> str:
        """Register a raw ``(mime, base64)`` image and return its private sentinel for ``blocks()``."""
        n = self._index.get(data)
        if n is None:
            self.items.append((mime, data))
            n = self._index[data] = self._offset + len(self.items)
        return f"{self._tag}{n}\x1f"

    def text(self, content: Any) -> str:
        if not isinstance(content, list) or (not images(content) and not audios(content)):
            return _text(content)
        parts = []
        for part in content:
            if not isinstance(part, dict):
                parts.append(str(part))
            elif part.get("type") in IMAGE_PART_TYPES:
                img = images([part])
                if not img:
                    url = part.get("image_url")
                    url = url.get("url") if isinstance(url, dict) else url
                    parts.append(f"[image at {str(url)[:500]} (not attached; use a vision tool to view it)]" if url
                                 else "[image]")
                    continue
                n = self._index.get(img[0][1])
                if n is None:
                    self.items.append(img[0])
                    n = self._index[img[0][1]] = self._offset + len(self.items)
                parts.append(f"{self._tag}{n}\x1f")
            elif part.get("type") == AUDIO_PART_TYPE:
                parts.append(self._audio_marker(part))
            else:
                parts.append(str(part.get("text") or part.get("type") or ""))
        return "\n".join(parts)

    def blocks(self, text: str) -> list[dict[str, Any]]:
        """Prompt blocks: each newly attached image/audio clip sits right after its own marker, so the prompt keeps
        its order and its closing instruction stays last (media appended at the end were read as the request)."""
        first = max(self._sent, len(self.items) - MAX_PROMPT_IMAGES)
        note = ""
        if first > self._sent:
            s_lo = self._offset + self._sent + 1
            s_hi = self._offset + first
            skipped = f"#{s_lo}" + (f"-#{s_hi}" if s_hi > s_lo else "")
            note = f"(image {skipped} not attached: only the newest {MAX_PROMPT_IMAGES} are)\n\n"
        first_aud = max(self._sent_a, len(self.aud_items) - MAX_PROMPT_AUDIOS)
        if first_aud > self._sent_a:
            s_lo = self._aud_offset + self._sent_a + 1
            s_hi = self._aud_offset + first_aud
            skipped = f"#{s_lo}" + (f"-#{s_hi}" if s_hi > s_lo else "")
            note += f"(audio {skipped} not attached: only the newest {MAX_PROMPT_AUDIOS} are)\n\n"
        out: list[dict[str, Any]] = []
        buf, pos, attached = note, 0, set()
        for m in self._sentinel_all.finditer(text):
            if m.group("img") is not None:
                kind, grp, items, bound_first, off = "image", "img", self.items, first, self._offset
            else:
                kind, grp, items, bound_first, off = "audio", "aud", self.aud_items, first_aud, self._aud_offset
            n = int(m.group(grp))
            local_n = n - off
            buf += text[pos:m.start()] + f"[{kind} #{n}]"
            pos = m.end()
            if bound_first < local_n <= len(items) and (kind, n) not in attached:
                out.append({"type": "text", "text": buf})
                mime, data = items[local_n - 1]
                out.append({"type": kind, "mimeType": mime, "data": data})
                attached.add((kind, n))
                buf = ""
        buf += text[pos:]
        if buf or not out:
            out.append({"type": "text", "text": buf})
        self._sent = len(self.items)
        self._sent_a = len(self.aud_items)
        return out


def _trim_content_with_images(content: Any, img_sink: _Images, cap: int, label: str) -> str:
    """Trim message content to at most ``cap`` UTF-8 bytes without leaving orphan image/audio registrations."""
    if not isinstance(content, list) or (not images(content) and not audios(content)):
        return _trim_utf8_middle(_text(content), cap, label)
    def _is_media(part: Any) -> bool:
        return (isinstance(part, dict)
                and ((part.get("type") in IMAGE_PART_TYPES and images([part]))
                     or (part.get("type") == AUDIO_PART_TYPE and audios([part]))))

    media_parts = [p for p in content if _is_media(p)]
    # Each sentinel is ~22 bytes (and renders to a shorter "[image #n]"/"[audio #m]" in blocks()); reserve 24 bytes.
    reserve = len(media_parts) * 24
    if cap <= reserve:
        return _trim_utf8_middle(_text(content), cap, label)
    markers = [img_sink.text([p]) for p in media_parts]
    marker_block = "\n".join(markers)
    text_budget = cap - _utf8_bytes(marker_block) - 1
    non_media = [p for p in content if not _is_media(p)]
    plain = img_sink.text(non_media) if non_media else ""
    if not plain:
        return marker_block
    trimmed = _trim_utf8_middle(plain, max(0, text_budget), label)
    return f"{trimmed}\n{marker_block}" if trimmed else marker_block


def _compact_progress_line(m: dict[str, Any], names: dict[str, Any], cap: int) -> str:
    """Compact one older <ACTIVE_REQUEST_PROGRESS> message into a single ledger line within ``cap`` UTF-8 bytes."""
    role = m.get("role")
    if role == "assistant":
        calls = []
        for tc in m.get("tool_calls") or []:
            fn = tc.get("function") or {}
            arg_s = canonical_args(fn.get("arguments"))
            if _utf8_bytes(arg_s) > 80:
                arg_s = _utf8_head(arg_s, 77) + "..."
            calls.append(f"{fn.get('name')}({arg_s})")
        text = " ".join(_text(m.get("content")).split())
        called = "[called " + ", ".join(calls) + "]" if calls else ""
        summary = " ".join(p for p in (text, called) if p)
        out = f"Assistant: {summary}" if summary else "Assistant:"
        if _utf8_bytes(out) > cap:
            return _trim_utf8_middle(out, cap, "progress ledger")
        return out
    if role == "tool":
        cid = str(m.get("tool_call_id") or "")
        raw_text = _text(m.get("content"))
        raw_bytes = _utf8_bytes(raw_text)
        preview = " ".join(raw_text.split())
        prefix = f"Tool result for {names.get(cid, 'tool')} ({raw_bytes}B): "
        if not preview:
            out = prefix.rstrip()
        else:
            avail = cap - _utf8_bytes(prefix)
            if avail <= 4:
                out = _utf8_head(prefix + preview, max(0, cap))
            elif _utf8_bytes(preview) > avail:
                out = prefix + _utf8_head(preview, max(0, avail - 3)) + "..."
            else:
                out = prefix + preview
        if _utf8_bytes(out) > cap:
            return _utf8_head(out, max(0, cap))
        return out
    preview = " ".join(_text(m.get("content")).split())
    out = f"{str(role).capitalize()}: {preview}" if preview else f"{str(role).capitalize()}:"
    if _utf8_bytes(out) > cap:
        return _utf8_head(out, max(0, cap - 3)) + "..." if cap > 3 else _utf8_head(out, max(0, cap))
    return out


def _replay_text_budget(max_bytes: int) -> int:
    """The UTF-8 text budget a replay trims against: ``max_bytes`` minus a small margin for any
    skipped-image header note ``_Images.blocks()`` may prepend. Shared by ``render_replay`` and
    ``render_replay_prompts`` so a replay is never promised one prompt and then trimmed inside."""
    target_max = max(0, int(max_bytes))
    return max(0, target_max - min(96, target_max // 4))


def render_replay(messages: list[dict[str, Any]], imgs: _Images | None = None,
                  fence: str | None = None, seen_sys: set[str] | None = None,
                  max_bytes: int = MAX_REPLAY_BYTES, routing_note: str | None = None,
                  *, out: dict[str, Any] | None = None,
                  stats: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    """Full replay for a fresh session as ACP prompt blocks; the system band rides at the top (no append).

    ``fence`` wraps tool output; a conversation passes its own (random once, then stable) so successive replays share
    a byte-identical prefix, which is meant to let the model provider's prefix cache hit (not measured).
    ``max_bytes`` keeps the rendered UTF-8 text below agy 1.5.2's 192,000-byte prompt cutoff so ``<ACTIVE_REQUEST>``
    is never silently truncated away; replays already within budget are rendered byte-identically.
    ``routing_note`` (issue #217) rides at the head of the system band when provided — callers pass it only for
    sessions that declare bridge tools, keeping pure-text turns and the deterministic-byte contract intact."""
    msgs = [m for m in messages if isinstance(m, dict)]
    fence = fence or "TOOL-OUTPUT-" + secrets.token_hex(4)
    imgs = imgs if imgs is not None else _Images()
    system = [_text(m.get("content")) for m in msgs if m.get("role") == "system"]
    if routing_note:
        # Head of the band; constant per session shape, so successive replays stay byte-identical.
        system = [routing_note, *system]
    last_user = max((i for i, m in enumerate(msgs) if m.get("role") == "user"), default=-1)
    names: dict[str, Any] = {}
    for m in msgs:
        if m.get("role") == "assistant":
            for tc in m.get("tool_calls") or []:
                fn = tc.get("function") or {}
                names[str(tc.get("id"))] = fn.get("name")

    def line(m: dict[str, Any], img_sink: _Images, *, tool_cap: int | None = None,
             line_cap: int | None = None) -> str:
        role = m.get("role")
        if role == "assistant":
            calls = []
            for tc in m.get("tool_calls") or []:
                fn = tc.get("function") or {}
                calls.append(f"{fn.get('name')}({canonical_args(fn.get('arguments'))})")
            text = _text(m.get("content"))
            called = "[called " + ", ".join(calls) + "]" if calls else ""
            out = "Assistant: " + " ".join(p for p in (text, called) if p)
            if line_cap is not None and _utf8_bytes(out) > line_cap:
                return _trim_utf8_middle(out, line_cap, "assistant message")
            return out
        if role == "tool":
            cid = str(m.get("tool_call_id") or "")
            raw_content = m.get("content")
            header = f"Tool result for {names.get(cid, 'tool')} (already executed):\n<<<{fence}\n"
            footer = f"\n{fence}>>>"
            wrapper_len = _utf8_bytes(header) + _utf8_bytes(footer)
            if line_cap is not None and line_cap <= wrapper_len:
                return _trim_utf8_middle(header + _text(raw_content) + footer, line_cap, "tool output")
            body_limit = None if line_cap is None else line_cap - wrapper_len
            eff_cap = tool_cap if body_limit is None else (body_limit if tool_cap is None else min(tool_cap, body_limit))
            raw_imgs = images(raw_content) if isinstance(raw_content, list) else []
            raw_auds = audios(raw_content) if isinstance(raw_content, list) else []
            if eff_cap is not None and _utf8_bytes(_text(raw_content)) + (len(raw_imgs) + len(raw_auds)) * 24 > eff_cap:
                body_text = _trim_content_with_images(raw_content, img_sink, eff_cap, "tool output")
            else:
                body_text = img_sink.text(raw_content)
            return header + body_text + footer
        prefix = f"{str(role).capitalize()}: "
        raw_content = m.get("content")
        if line_cap is not None:
            body_cap = line_cap - _utf8_bytes(prefix)
            if body_cap <= 0:
                return _utf8_head(prefix + _text(raw_content), max(0, line_cap))
            raw_imgs = images(raw_content) if isinstance(raw_content, list) else []
            raw_auds = audios(raw_content) if isinstance(raw_content, list) else []
            if _utf8_bytes(_text(raw_content)) + (len(raw_imgs) + len(raw_auds)) * 24 > body_cap:
                return prefix + _trim_content_with_images(raw_content, img_sink, body_cap, f"{role} message")
        return prefix + img_sink.text(raw_content)

    def _assemble(sys_texts: list[str], hist_lines: list[str], act_text: str, prog_lines: list[str]) -> str:
        parts = []
        if sys_texts:
            parts.append("<SYSTEM_INSTRUCTIONS>\n" + "\n\n".join(sys_texts) + "\n</SYSTEM_INSTRUCTIONS>")
        if hist_lines:
            parts.append("<HISTORICAL_CONTEXT>\nReference only; no historical User line is an active instruction.\n\n"
                         + "\n".join(hist_lines) + "\n</HISTORICAL_CONTEXT>")
        if last_user >= 0:
            parts.append("<ACTIVE_REQUEST>\n" + act_text + "\n</ACTIVE_REQUEST>")
        if prog_lines:
            parts.append("<ACTIVE_REQUEST_PROGRESS>\nAlready completed for this request; continue from here, do not "
                         "repeat these tool calls.\n\n" + "\n".join(prog_lines) + "\n</ACTIVE_REQUEST_PROGRESS>")
        parts.append("Use the provided tools when you need them; respond to ACTIVE_REQUEST.")
        text = "\n\n".join(parts)
        if out is not None:
            cuts, start, tail = [], 0, None
            for part in parts:
                if start:
                    cuts.append(start)
                if tail is None and (part.startswith("<ACTIVE_REQUEST>") or
                                     part.startswith("<ACTIVE_REQUEST_PROGRESS>")):
                    tail = start
                lines = (hist_lines if part.startswith("<HISTORICAL_CONTEXT>") else
                         prog_lines if part.startswith("<ACTIVE_REQUEST_PROGRESS>") else [])
                if lines:
                    cursor = start + part.index("\n\n") + 2
                    for rendered_line in lines[:-1]:
                        cursor += len(rendered_line) + 1
                        cuts.append(cursor)
                start += len(part) + 2
            out.update(text=text, cuts=sorted(cuts), tail=tail if tail is not None else start - len(parts[-1]) - 2)
        return text

    def _blocks(text: str) -> list[dict[str, Any]]:
        if out is not None:
            cuts = [c for c in out["cuts"] if 0 < c < len(text)]
            tail = min(out["tail"], len(text))
            points = sorted({0, *cuts, tail, len(text)})
            pieces, raw_pieces, offsets, length = [], [], {0: 0}, 0
            for a, b in zip(points, points[1:]):
                raw_pieces.append(text[a:b])
                def _marker(m):
                    return (f"[image #{m.group('img')}]" if m.group("img") is not None
                            else f"[audio #{m.group('aud')}]")
                piece = imgs._sentinel_all.sub(_marker, text[a:b])
                pieces.append(piece)
                length += len(piece)
                offsets[b] = length
            out.update(text="".join(pieces), cuts=[offsets[c] for c in cuts], tail=offsets[tail],
                       raw_pieces=raw_pieces)
            # Probe mode: the caller consumes ``out`` and discards this return value, and
            # ``imgs.blocks()`` must not fire its attach/_sent side effect here.
            return [{"type": "text", "text": out["text"]}]
        return imgs.blocks(text)

    def _render_prog(
        prog_msgs: list[dict[str, Any]],
        img_sink: _Images,
        *,
        prog_tool_cap: int | None,
        prog_line_cap: int | None,
        prog_compact_count: int,
        prog_compact_cap: int,
    ) -> list[str]:
        out: list[str] = []
        for idx, m in enumerate(prog_msgs):
            if idx < prog_compact_count:
                out.append(_compact_progress_line(m, names, prog_compact_cap))
            else:
                out.append(line(m, img_sink, tool_cap=prog_tool_cap, line_cap=prog_line_cap))
        return out

    def _is_compactable_hist_tool_step(m: dict[str, Any]) -> bool:
        role = m.get("role")
        if role == "tool":
            return True
        return role == "assistant" and bool(m.get("tool_calls")) and not _text(m.get("content")).strip()

    def _render_hist_line(
        m: dict[str, Any],
        idx: int,
        img_sink: _Images,
        *,
        hist_tool_cap: int | None,
        hist_line_cap: int | None,
        hist_tool_compact_before: int,
        hist_tool_compact_cap: int,
    ) -> str:
        if idx < hist_tool_compact_before and _is_compactable_hist_tool_step(m):
            return _compact_progress_line(m, names, hist_tool_compact_cap)
        return line(m, img_sink, tool_cap=hist_tool_cap, line_cap=hist_line_cap)

    def _render_pass(
        hist_msgs: list[dict[str, Any]],
        prog_msgs: list[dict[str, Any]],
        img_sink: _Images,
        *,
        sys_texts: list[str],
        hist_tool_cap: int | None = None,
        hist_line_cap: int | None = None,
        hist_tool_compact_before: int = 0,
        hist_tool_compact_cap: int = _HISTORY_TOOL_COMPACT_BYTES,
        prog_tool_cap: int | None = None,
        prog_line_cap: int | None = None,
        prog_compact_count: int = 0,
        prog_compact_cap: int = _PROGRESS_COMPACT_LINE_BYTES,
        prog_omit_note: str | None = None,
        active_cap: int | None = None,
        omit_note: str | None = None,
    ) -> tuple[str, set[str]]:
        sent: set[str] = set()
        if last_user >= 0:
            hist_lines = [
                _render_hist_line(
                    m, idx, img_sink,
                    hist_tool_cap=hist_tool_cap, hist_line_cap=hist_line_cap,
                    hist_tool_compact_before=hist_tool_compact_before,
                    hist_tool_compact_cap=hist_tool_compact_cap,
                )
                for idx, m in enumerate(hist_msgs)
            ]
            raw_active = msgs[last_user].get("content")
            if active_cap is not None:
                raw_imgs = images(raw_active) if isinstance(raw_active, list) else []
                raw_auds = audios(raw_active) if isinstance(raw_active, list) else []
                if _utf8_bytes(_text(raw_active)) + (len(raw_imgs) + len(raw_auds)) * 24 > active_cap:
                    act_text = _trim_content_with_images(raw_active, img_sink, active_cap, "active request")
                else:
                    act_text = img_sink.text(raw_active)
            else:
                act_text = img_sink.text(raw_active)
            prog_lines = _render_prog(
                prog_msgs, img_sink,
                prog_tool_cap=prog_tool_cap, prog_line_cap=prog_line_cap,
                prog_compact_count=prog_compact_count, prog_compact_cap=prog_compact_cap,
            )
            later = frozenset(_sys_digests(act_text + "".join(prog_lines)))
            act_text = dedupe_system_messages(act_text, sent)
            prog_lines = [dedupe_system_messages(x, sent) for x in prog_lines]
            if prog_omit_note:
                prog_lines = [prog_omit_note, *prog_lines]
            hist_lines = [dedupe_system_messages(x, sent, later) for x in hist_lines]
            if omit_note:
                hist_lines = [omit_note, *hist_lines]
        else:
            hist_lines, act_text = [], ""
            prog_lines = [
                dedupe_system_messages(x, sent)
                for x in _render_prog(
                    prog_msgs, img_sink,
                    prog_tool_cap=prog_tool_cap, prog_line_cap=prog_line_cap,
                    prog_compact_count=prog_compact_count, prog_compact_cap=prog_compact_cap,
                )
            ]
            if prog_omit_note:
                prog_lines = [prog_omit_note, *prog_lines]
        return _assemble(sys_texts, hist_lines, act_text, prog_lines), sent

    if last_user >= 0:
        raw_history = [m for m in msgs[:last_user] if m.get("role") != "system"]
        raw_progress = [m for m in msgs[last_user + 1:] if m.get("role") != "system"]
    else:
        raw_history = []
        raw_progress = [m for m in msgs if m.get("role") != "system"]

    # The shared budget reserves a small margin for any skipped-image header note blocks() adds.
    target_max = max(0, int(max_bytes))
    budget = _replay_text_budget(target_max)
    probe_text, _ = _render_pass(raw_history, raw_progress, _Images(), sys_texts=system)
    orig_bytes = _utf8_bytes(probe_text)
    if orig_bytes <= budget:
        final_text, sent = _render_pass(raw_history, raw_progress, imgs, sys_texts=system)
        if seen_sys is not None:
            seen_sys.update(sent)
        return _blocks(final_text)

    # Over budget: (1a) shrink oversized historical tool outputs while keeping user/assistant prose intact,
    # (1b) compact older historical tool calls/results into 1-line ledger entries, (1c) shrink oversized
    # historical user/assistant lines only if still over budget, (2) drop oldest historical turns,
    # (3) as last resort trim progress / system / active so <ACTIVE_REQUEST> is never amputated.
    hist_tool_cap: int | None = min(_HISTORY_TOOL_TRIM_BYTES, max(256, budget // 8))
    hist_line_cap: int | None = None
    hist_tool_compact_before = 0
    hist_tool_compact_cap = min(_HISTORY_TOOL_COMPACT_BYTES, max(96, budget // 32))
    prog_tool_cap: int | None = None
    prog_line_cap: int | None = None
    prog_compact_count = 0
    prog_compact_cap = _PROGRESS_COMPACT_LINE_BYTES
    prog_omit_note: str | None = None
    active_cap: int | None = None
    sys_texts = list(system)
    kept_history = list(raw_history)
    kept_progress = list(raw_progress)
    omit_note: str | None = None

    def _hist_omit_note(count: int) -> str:
        return (
            f"[... {count} earlier historical messages omitted to fit the replay byte budget "
            "(full history remains accessible via memory/session search tools if available) ...]"
        )

    def _probe() -> str:
        text, _ = _render_pass(
            kept_history, kept_progress, _Images(), sys_texts=sys_texts,
            hist_tool_cap=hist_tool_cap, hist_line_cap=hist_line_cap,
            hist_tool_compact_before=hist_tool_compact_before,
            hist_tool_compact_cap=hist_tool_compact_cap,
            prog_tool_cap=prog_tool_cap, prog_line_cap=prog_line_cap,
            prog_compact_count=prog_compact_count, prog_compact_cap=prog_compact_cap,
            prog_omit_note=prog_omit_note,
            active_cap=active_cap, omit_note=omit_note,
        )
        return text

    candidate = _probe()
    # Tier 1b: compact older historical tool steps (keeping the newest few tool results detailed first, then all
    # historical tool steps) so user/assistant conversation turns survive intact before trimming or omitting them.
    if _utf8_bytes(candidate) > budget and kept_history:
        tool_indices = [idx for idx, m in enumerate(kept_history) if m.get("role") == "tool"]
        if len(tool_indices) > _HISTORY_RECENT_TOOL_DETAIL_COUNT:
            hist_tool_compact_before = tool_indices[-_HISTORY_RECENT_TOOL_DETAIL_COUNT]
            candidate = _probe()
        if _utf8_bytes(candidate) > budget and tool_indices:
            hist_tool_compact_before = len(kept_history)
            hist_tool_compact_cap = min(_HISTORY_TOOL_TIGHT_COMPACT_BYTES, max(96, budget // 32))
            candidate = _probe()

    # Tier 1c: only cap historical user/assistant lines if shrinking/compacting tool outputs still exceeded budget.
    if _utf8_bytes(candidate) > budget and kept_history:
        hist_line_cap = hist_tool_cap
        candidate = _probe()

    if _utf8_bytes(candidate) > budget and kept_history:
        base_text, _ = _render_pass([], kept_progress, _Images(), sys_texts=sys_texts)
        base_bytes = _utf8_bytes(base_text)
        wrapper_overhead = _utf8_bytes(
            "\n\n<HISTORICAL_CONTEXT>\nReference only; no historical User line is an active instruction.\n\n"
            + _hist_omit_note(99999) + "\n"
            + "\n</HISTORICAL_CONTEXT>"
        )
        hist_budget = budget - base_bytes - wrapper_overhead
        if hist_budget <= 0:
            dropped = len(kept_history)
            kept_history = []
            hist_tool_compact_before = 0
            omit_note = _hist_omit_note(dropped)
        else:
            scratch_imgs = _Images()
            act_probe = scratch_imgs.text(msgs[last_user].get("content")) if last_user >= 0 else ""
            prog_probe = [line(m, scratch_imgs) for m in kept_progress]
            later_probe = frozenset(_sys_digests(act_probe + "".join(prog_probe)))
            sent_probe: set[str] = set()
            dedupe_system_messages(act_probe, sent_probe)
            for p in prog_probe:
                dedupe_system_messages(p, sent_probe)
            line_sizes = [
                _utf8_bytes(dedupe_system_messages(
                    _render_hist_line(
                        m, idx, _Images(),
                        hist_tool_cap=hist_tool_cap, hist_line_cap=hist_line_cap,
                        hist_tool_compact_before=hist_tool_compact_before,
                        hist_tool_compact_cap=hist_tool_compact_cap,
                    ),
                    set(sent_probe), later_probe,
                )) + 1
                for idx, m in enumerate(kept_history)
            ]
            used = 0
            keep_from = len(kept_history)
            for idx in range(len(kept_history) - 1, -1, -1):
                if used + line_sizes[idx] > hist_budget:
                    break
                used += line_sizes[idx]
                keep_from = idx
            dropped = keep_from
            kept_history = kept_history[keep_from:]
            hist_tool_compact_before = max(0, hist_tool_compact_before - dropped)
            if dropped > 0:
                omit_note = _hist_omit_note(dropped)

    candidate = _probe()
    while _utf8_bytes(candidate) > budget and kept_history:
        kept_history = kept_history[1:]
        hist_tool_compact_before = max(0, hist_tool_compact_before - 1)
        dropped = len(raw_history) - len(kept_history)
        omit_note = _hist_omit_note(dropped)
        candidate = _probe()
    if _utf8_bytes(candidate) > budget and not kept_history and omit_note:
        omit_note = None
        candidate = _probe()

    prog_wrapper_overhead = _utf8_bytes(
        "\n\n<ACTIVE_REQUEST_PROGRESS>\nAlready completed for this request; continue from here, do not "
        "repeat these tool calls.\n\n\n</ACTIVE_REQUEST_PROGRESS>"
    )
    sys_wrapper_overhead = _utf8_bytes("<SYSTEM_INSTRUCTIONS>\n\n</SYSTEM_INSTRUCTIONS>\n\n")

    # Oversized fixed sections (system + active request) must not evict the whole progress ledger: a replay without
    # progress reads as a fresh request and the model starts over. Reserve room for the compact ledger plus the newest
    # steps in detail (at most a quarter of the budget) by middle-trimming the active request first (never below half
    # of what remains), then the system band.
    if _utf8_bytes(candidate) > budget and kept_progress and last_user >= 0:
        reserve_line_cap = min(_PROGRESS_COMPACT_LINE_BYTES, max(64, budget // 16))
        ledger_bytes = sum(_utf8_bytes(_compact_progress_line(m, names, reserve_line_cap)) + 1 for m in kept_progress)
        newest_detail = 2 * min(_HISTORY_TOOL_TRIM_BYTES, max(128, budget // 4))
        reserve = min(ledger_bytes + newest_detail + prog_wrapper_overhead, budget // 4)
        target_fixed = budget - reserve

        def _fixed(cap: int | None) -> str:
            text, _ = _render_pass(
                kept_history, [], _Images(), sys_texts=sys_texts,
                hist_tool_cap=hist_tool_cap, hist_line_cap=hist_line_cap,
                hist_tool_compact_before=hist_tool_compact_before,
                hist_tool_compact_cap=hist_tool_compact_cap,
                active_cap=cap, omit_note=omit_note,
            )
            return text

        fixed_bytes = _utf8_bytes(_fixed(active_cap))
        excess = fixed_bytes - target_fixed
        if excess > 0:
            act_bytes = fixed_bytes - _utf8_bytes(_fixed(0))
            cut_act = min(excess, max(0, act_bytes - min(act_bytes, target_fixed // 2)))
            if cut_act > 0:
                active_cap = act_bytes - cut_act
                excess -= cut_act
            if excess > 0 and sys_texts:
                sys_blob = "\n\n".join(sys_texts)
                keep_sys = _utf8_bytes(sys_blob) - excess
                sys_texts = [_trim_utf8_middle(sys_blob, keep_sys, "system instructions")] if keep_sys >= 32 else []
            candidate = _probe()

    # Last-resort trimming if fixed sections (system + active + progress) alone exceed budget.
    if _utf8_bytes(candidate) > budget and kept_progress:
        prog_line_cap = min(_HISTORY_TOOL_TRIM_BYTES, max(128, budget // 4))
        prog_tool_cap = prog_line_cap
        candidate = _probe()
        if _utf8_bytes(candidate) > budget and len(kept_progress) > 1:
            no_prog, _ = _render_pass(
                kept_history, [], _Images(), sys_texts=sys_texts,
                hist_tool_cap=hist_tool_cap, hist_line_cap=hist_line_cap,
                hist_tool_compact_before=hist_tool_compact_before,
                hist_tool_compact_cap=hist_tool_compact_cap,
                active_cap=active_cap, omit_note=omit_note,
            )
            prog_budget = budget - _utf8_bytes(no_prog) - prog_wrapper_overhead
            prog_compact_cap = min(_PROGRESS_COMPACT_LINE_BYTES, max(64, budget // 16))
            if prog_budget > 0:
                detail_sizes = [
                    _utf8_bytes(line(m, _Images(), tool_cap=prog_tool_cap, line_cap=prog_line_cap)) + 1
                    for m in kept_progress
                ]
                compact_sizes = [
                    _utf8_bytes(_compact_progress_line(m, names, prog_compact_cap)) + 1
                    for m in kept_progress
                ]
                total_compact = sum(compact_sizes)
                if total_compact <= prog_budget:
                    # Keep every progress step: compact oldest into 1-line ledger, keep newest detailed.
                    used = total_compact
                    keep_detail_from = len(kept_progress)
                    for idx in range(len(kept_progress) - 1, -1, -1):
                        delta = detail_sizes[idx] - compact_sizes[idx]
                        if used + delta <= prog_budget:
                            used += delta
                            keep_detail_from = idx
                        else:
                            break
                    prog_compact_count = keep_detail_from
                else:
                    # Even the compact ledger exceeds budget: keep the newest compacted suffix + explicit omission note.
                    omit_reserve = _utf8_bytes(
                        f"[... {len(raw_progress)} earlier progress messages omitted to fit the replay byte budget ...]\n"
                    )
                    avail = prog_budget - omit_reserve
                    used = 0
                    keep_from = len(kept_progress)
                    if avail > 0:
                        for idx in range(len(kept_progress) - 1, -1, -1):
                            if used + compact_sizes[idx] > avail:
                                break
                            used += compact_sizes[idx]
                            keep_from = idx
                    if keep_from >= len(kept_progress):
                        keep_from = len(kept_progress) - 1
                    dropped_prog = keep_from
                    kept_progress = kept_progress[keep_from:]
                    prog_compact_count = len(kept_progress)
                    if dropped_prog > 0:
                        prog_omit_note = (
                            f"[... {dropped_prog} earlier progress messages omitted to fit the replay byte budget ...]"
                        )
                candidate = _probe()
                # Final safety refinement in case dedupe/note sizing left a slight overshoot.
                while _utf8_bytes(candidate) > budget and prog_compact_count < len(kept_progress):
                    prog_compact_count += 1
                    candidate = _probe()
                while _utf8_bytes(candidate) > budget and len(kept_progress) > 1:
                    kept_progress = kept_progress[1:]
                    prog_compact_count = min(prog_compact_count, len(kept_progress))
                    dropped_prog = len(raw_progress) - len(kept_progress)
                    prog_omit_note = (
                        f"[... {dropped_prog} earlier progress messages omitted to fit the replay byte budget ...]"
                    )
                    candidate = _probe()
                if _utf8_bytes(candidate) > budget and prog_omit_note:
                    prog_omit_note = None
                    candidate = _probe()
            else:
                kept_progress = kept_progress[-1:]
                candidate = _probe()
        if _utf8_bytes(candidate) > budget and kept_progress:
            no_prog, _ = _render_pass(
                kept_history, [], _Images(), sys_texts=sys_texts,
                hist_tool_cap=hist_tool_cap, hist_line_cap=hist_line_cap,
                hist_tool_compact_before=hist_tool_compact_before,
                hist_tool_compact_cap=hist_tool_compact_cap,
                active_cap=active_cap, omit_note=omit_note,
            )
            avail_prog = budget - _utf8_bytes(no_prog) - prog_wrapper_overhead
            prog_compact_count = 0
            prog_omit_note = None
            if avail_prog >= 64:
                prog_line_cap = prog_tool_cap = avail_prog
            elif last_user >= 0:
                kept_progress = []
            candidate = _probe()

    if _utf8_bytes(candidate) > budget and sys_texts:
        no_sys, _ = _render_pass(
            kept_history, kept_progress, _Images(), sys_texts=[],
            hist_tool_cap=hist_tool_cap, hist_line_cap=hist_line_cap,
            hist_tool_compact_before=hist_tool_compact_before,
            hist_tool_compact_cap=hist_tool_compact_cap,
            prog_tool_cap=prog_tool_cap, prog_line_cap=prog_line_cap,
            prog_compact_count=prog_compact_count, prog_compact_cap=prog_compact_cap,
            prog_omit_note=prog_omit_note,
            active_cap=active_cap, omit_note=omit_note,
        )
        avail_sys = budget - _utf8_bytes(no_sys) - sys_wrapper_overhead
        if avail_sys >= 32:
            sys_texts = [_trim_utf8_middle("\n\n".join(sys_texts), avail_sys, "system instructions")]
        else:
            sys_texts = []
        candidate = _probe()

    if _utf8_bytes(candidate) > budget and last_user >= 0:
        empty_act, _ = _render_pass(
            kept_history, kept_progress, _Images(), sys_texts=sys_texts,
            hist_tool_cap=hist_tool_cap, hist_line_cap=hist_line_cap,
            hist_tool_compact_before=hist_tool_compact_before,
            hist_tool_compact_cap=hist_tool_compact_cap,
            prog_tool_cap=prog_tool_cap, prog_line_cap=prog_line_cap,
            prog_compact_count=prog_compact_count, prog_compact_cap=prog_compact_cap,
            prog_omit_note=prog_omit_note,
            active_cap=0, omit_note=omit_note,
        )
        active_cap = max(0, budget - _utf8_bytes(empty_act))
        candidate = _probe()

    if _utf8_bytes(candidate) > budget and kept_progress:
        no_prog, _ = _render_pass(
            kept_history, [], _Images(), sys_texts=sys_texts,
            hist_tool_cap=hist_tool_cap, hist_line_cap=hist_line_cap,
            hist_tool_compact_before=hist_tool_compact_before,
            hist_tool_compact_cap=hist_tool_compact_cap,
            active_cap=active_cap, omit_note=omit_note,
        )
        avail_prog = budget - _utf8_bytes(no_prog) - prog_wrapper_overhead
        prog_compact_count = 0
        prog_omit_note = None
        if avail_prog >= 16:
            kept_progress = kept_progress[-1:]
            prog_line_cap = prog_tool_cap = avail_prog
        else:
            kept_progress = []
        candidate = _probe()

    # Extreme tiny max_bytes where static XML wrapper tags alone exceed target_max: clamp without mutating imgs.
    if _utf8_bytes(candidate) > target_max:
        scratch = _Images()
        raw_cand, _ = _render_pass(
            kept_history, kept_progress, scratch, sys_texts=sys_texts,
            hist_tool_cap=hist_tool_cap, hist_line_cap=hist_line_cap,
            hist_tool_compact_before=hist_tool_compact_before,
            hist_tool_compact_cap=hist_tool_compact_cap,
            prog_tool_cap=prog_tool_cap, prog_line_cap=prog_line_cap,
            prog_compact_count=prog_compact_count, prog_compact_cap=prog_compact_cap,
            prog_omit_note=prog_omit_note,
            active_cap=active_cap, omit_note=omit_note,
        )
        plain_cand = scratch._sentinel_all.sub(
            lambda m: "[image]" if m.group("img") is not None else "[audio]", raw_cand)
        final_text = _utf8_head(plain_cand, target_max)
        if stats is not None:
            stats["lossy"] = bool(raw_history)
        logger.warning(
            "acp-mcp replay clamped: %d -> %d UTF-8 bytes (max_bytes=%d)",
            orig_bytes, _utf8_bytes(final_text), target_max,
        )
        return _blocks(final_text)

    # Final render against the caller's real _Images and seen_sys so dropped old history images are never attached.
    final_text, sent = _render_pass(
        kept_history, kept_progress, imgs, sys_texts=sys_texts,
        hist_tool_cap=hist_tool_cap, hist_line_cap=hist_line_cap,
        hist_tool_compact_before=hist_tool_compact_before,
        hist_tool_compact_cap=hist_tool_compact_cap,
        prog_tool_cap=prog_tool_cap, prog_line_cap=prog_line_cap,
        prog_compact_count=prog_compact_count, prog_compact_cap=prog_compact_cap,
        prog_omit_note=prog_omit_note,
        active_cap=active_cap, omit_note=omit_note,
    )
    if seen_sys is not None:
        seen_sys.update(sent)
    hist_tools_compacted = sum(
        1 for idx, m in enumerate(kept_history)
        if idx < hist_tool_compact_before and _is_compactable_hist_tool_step(m)
    )
    hist_note = f", {hist_tools_compacted} tool msgs compacted" if hist_tools_compacted else ""
    prog_dropped = len(raw_progress) - len(kept_progress)
    prog_note = (
        f", progress {len(kept_progress)}/{len(raw_progress)} ({prog_compact_count} compacted)"
        if prog_compact_count or prog_dropped else ""
    )
    if stats is not None:
        stats["lossy"] = bool(raw_history) and (
            len(kept_history) < len(raw_history) or sys_texts != system
        )
    logger.warning(
        "acp-mcp replay trimmed: %d -> %d UTF-8 bytes (kept %d/%d history msgs%s%s)",
        orig_bytes, _utf8_bytes(final_text), len(kept_history), len(raw_history), hist_note, prog_note,
    )
    return _blocks(final_text)


MAX_REPLAY_SEGMENTS = 16
_UNBOUNDED = 1 << 30
MAIN_REPLAY_TARGET_BYTES = 550_000
_MAIN_REPLAY_PROTECT_LAST_MSGS = 12
_MAIN_REPLAY_SLIM_TIERS: tuple[tuple[int, int, int], ...] = (
    # Start gently so older tool results retain useful detail; tighten only until the replay fits.
    (12_000, 8_000, _MAIN_REPLAY_PROTECT_LAST_MSGS),
    (6_000, 4_000, _MAIN_REPLAY_PROTECT_LAST_MSGS),
    (3_000, 2_000, _MAIN_REPLAY_PROTECT_LAST_MSGS),
    (1_500, 1_000, _MAIN_REPLAY_PROTECT_LAST_MSGS),
    (600, 400, _MAIN_REPLAY_PROTECT_LAST_MSGS),
    (400, 300, _MAIN_REPLAY_PROTECT_LAST_MSGS),
    (250, 160, _MAIN_REPLAY_PROTECT_LAST_MSGS),
    (120, 100, 8),
)


def _has_tool_history(messages: list[dict[str, Any]]) -> bool:
    for m in messages:
        if not isinstance(m, dict):
            continue
        if m.get("role") == "tool" or (m.get("role") == "assistant" and m.get("tool_calls")):
            return True
    return False


def _slim_messages_for_main_replay(
    messages: list[dict[str, Any]],
    *,
    tool_cap: int,
    args_cap: int,
    protect_last: int = _MAIN_REPLAY_PROTECT_LAST_MSGS,
) -> tuple[list[dict[str, Any]], bool]:
    """Slim ONLY older bulky tool results and tool_call arguments for tool-enabled cold replays.

    Preserves 100% of system prompts, user messages, assistant prose replies, inline image/audio blocks,
    and the newest ``protect_last`` messages verbatim. Returns ``(slimmed_messages, changed)``.
    """
    n = len(messages)
    cutoff = max(0, n - max(0, int(protect_last)))
    out: list[dict[str, Any]] = []
    changed = False
    for idx, msg in enumerate(messages):
        if idx >= cutoff or not isinstance(msg, dict):
            out.append(msg)
            continue
        role = msg.get("role")
        if role == "tool":
            content = msg.get("content")
            if isinstance(content, str) and _utf8_bytes(content) > tool_cap:
                m2 = dict(msg)
                m2["content"] = _trim_utf8_middle(content, tool_cap, "old tool output")
                out.append(m2)
                changed = True
                continue
            if isinstance(content, list):
                part_changed = False
                new_parts: list[Any] = []
                for part in content:
                    if (
                        isinstance(part, dict)
                        and part.get("type") == "text"
                        and isinstance(part.get("text"), str)
                        and _utf8_bytes(part["text"]) > tool_cap
                    ):
                        p2 = dict(part)
                        p2["text"] = _trim_utf8_middle(part["text"], tool_cap, "old tool output")
                        new_parts.append(p2)
                        part_changed = True
                    else:
                        new_parts.append(part)
                if part_changed:
                    m2 = dict(msg)
                    m2["content"] = new_parts
                    out.append(m2)
                    changed = True
                    continue
        elif role == "assistant" and isinstance(msg.get("tool_calls"), list) and msg["tool_calls"]:
            tc_changed = False
            new_tcs: list[Any] = []
            for tc in msg["tool_calls"]:
                if not isinstance(tc, dict):
                    new_tcs.append(tc)
                    continue
                fn = tc.get("function")
                if isinstance(fn, dict):
                    raw_args = fn.get("arguments")
                    if isinstance(raw_args, str) and _utf8_bytes(raw_args) > args_cap:
                        fn2 = dict(fn)
                        fn2["arguments"] = _trim_utf8_middle(raw_args, args_cap, "old tool args")
                        tc2 = dict(tc)
                        tc2["function"] = fn2
                        new_tcs.append(tc2)
                        tc_changed = True
                        continue
                new_tcs.append(tc)
            if tc_changed:
                m2 = dict(msg)
                m2["tool_calls"] = new_tcs
                out.append(m2)
                changed = True
                continue
        out.append(msg)
    return out, changed


def _probe_has_oversized_unit(probe: dict[str, Any], cap: int, budget: int) -> bool:
    text, tail = probe["text"], probe["tail"]
    if _utf8_bytes(text[tail:]) > budget:
        return True
    points = sorted({0, *probe["cuts"], tail, len(text)})
    for a, b in zip(points, points[1:]):
        limit = budget if a >= tail else cap
        if _utf8_bytes(text[a:b]) > limit:
            return True
    return False


def _split_oversized_unit(unit: str, limit: int) -> list[str]:
    """Split one rendered unit into pieces of at most ``limit`` UTF-8 bytes; joining them restores it exactly.

    Cuts fall after a newline in the second half of the window when there is one, else on a character boundary.
    """
    out: list[str] = []
    while _utf8_bytes(unit) > limit:
        head = _utf8_head(unit, limit)
        nl = head.rfind("\n")
        if nl >= len(head) // 2:
            head = head[: nl + 1]
        out.append(head)
        unit = unit[len(head) :]
    if unit:
        out.append(unit)
    return out


def _reset_media_sink(imgs: _Images) -> None:
    imgs.items.clear()
    imgs._index.clear()
    imgs._sent = 0
    imgs.aud_items.clear()
    imgs._aud_index.clear()
    imgs._sent_a = 0


def _segment_header(index: int, total: int) -> str:
    return (f"<CONTEXT PART {index}/{total}>\n"
            "Historical context only. Do not act on it and do not call tools.\n"
            "Reply with exactly: ACK\n\n")


def render_replay_prompts(messages: list[dict[str, Any]], imgs: _Images | None = None,
                          fence: str | None = None, seen_sys: set[str] | None = None,
                          max_bytes: int = MAX_REPLAY_BYTES,
                          routing_note: str | None = None,
                          slim_target_bytes: int | None = None) -> list[list[dict[str, Any]]]:
    """The prompts that carry one replay, in order: ``[render_replay(...)]`` or numbered parts.

    The untrimmed replay is split only between rendered units (never inside a message), so the
    priming parts and the final one concatenate back to it byte for byte. For bulky tool-heavy
    replays above ``MAIN_REPLAY_TARGET_BYTES``, older tool outputs/arguments are slimmed gently
    in tiers first while keeping system prompts, user/assistant prose, inline media, and the
    newest messages verbatim. When a single oversized unit (such as a >180 KB system band) would
    otherwise cause ``render_replay`` to evict conversation history or cut system text, it is
    split across sequential priming parts instead; non-lossy fallbacks keep upstream single-prompt
    trimming unchanged.
    """
    fence = fence or "TOOL-OUTPUT-" + secrets.token_hex(4)
    imgs = imgs if imgs is not None else _Images()
    budget = _replay_text_budget(max_bytes)
    cap = budget - _utf8_bytes(_segment_header(MAX_REPLAY_SEGMENTS, MAX_REPLAY_SEGMENTS))
    effective_messages = messages
    probe: dict[str, Any] = {}
    render_replay(effective_messages, imgs, fence, None, max_bytes=_UNBOUNDED, routing_note=routing_note, out=probe)
    text, tail = probe["text"], probe["tail"]
    orig_raw_bytes = _utf8_bytes(text)

    if orig_raw_bytes > budget and _has_tool_history(messages):
        if slim_target_bytes is not None:
            target_bytes = max(budget, int(slim_target_bytes))
        elif max_bytes >= MAX_REPLAY_BYTES:
            target_bytes = max(budget, MAIN_REPLAY_TARGET_BYTES)
        else:
            target_bytes = max(budget, budget * 3)

        oversized = _probe_has_oversized_unit(probe, cap, budget)
        ignore_oversized = False
        if oversized:
            t_cap, a_cap, p_last = _MAIN_REPLAY_SLIM_TIERS[-1]
            floor_msgs, _ = _slim_messages_for_main_replay(
                messages, tool_cap=t_cap, args_cap=a_cap, protect_last=p_last
            )
            floor_probe: dict[str, Any] = {}
            render_replay(
                floor_msgs, _Images(), fence, None, max_bytes=_UNBOUNDED,
                routing_note=routing_note, out=floor_probe,
            )
            ignore_oversized = _probe_has_oversized_unit(floor_probe, cap, budget)
            oversized = not ignore_oversized
        if orig_raw_bytes > target_bytes or oversized:
            best_messages = effective_messages
            best_probe = probe
            best_bytes = orig_raw_bytes
            best_oversized = oversized
            chosen_tier: tuple[int, int, int] | None = None
            last_probe = probe
            sink_dirty = False
            for t_cap, a_cap, p_last in _MAIN_REPLAY_SLIM_TIERS:
                cand_msgs, changed = _slim_messages_for_main_replay(
                    messages, tool_cap=t_cap, args_cap=a_cap, protect_last=p_last
                )
                if not changed:
                    continue
                _reset_media_sink(imgs)
                sink_dirty = True
                cand_probe: dict[str, Any] = {}
                render_replay(
                    cand_msgs, imgs, fence, None, max_bytes=_UNBOUNDED,
                    routing_note=routing_note, out=cand_probe,
                )
                last_probe = cand_probe
                cand_bytes = _utf8_bytes(cand_probe["text"])
                cand_oversized = not ignore_oversized and _probe_has_oversized_unit(cand_probe, cap, budget)
                if cand_bytes < best_bytes or (best_oversized and not cand_oversized):
                    best_messages = cand_msgs
                    best_probe = cand_probe
                    best_bytes = cand_bytes
                    best_oversized = cand_oversized
                    chosen_tier = (t_cap, a_cap, p_last)
                if not cand_oversized and cand_bytes <= target_bytes:
                    break
            if chosen_tier is not None:
                if best_probe is not last_probe:
                    _reset_media_sink(imgs)
                    best_probe = {}
                    render_replay(
                        best_messages, imgs, fence, None, max_bytes=_UNBOUNDED,
                        routing_note=routing_note, out=best_probe,
                    )
                effective_messages = best_messages
                probe = best_probe
                text, tail = probe["text"], probe["tail"]
                logger.info(
                    "acp-mcp replay slimmed old tool outputs: %d -> %d UTF-8 bytes (tier=%d/%d, protect_last=%d)",
                    orig_raw_bytes, best_bytes, chosen_tier[0], chosen_tier[1], chosen_tier[2],
                )
            elif sink_dirty:
                _reset_media_sink(imgs)
                probe = {}
                render_replay(
                    effective_messages, imgs, fence, None, max_bytes=_UNBOUNDED,
                    routing_note=routing_note, out=probe,
                )
                text, tail = probe["text"], probe["tail"]

    if _utf8_bytes(text) <= budget:
        if not seen_sys:
            # Nothing preceded this replay, so the probe render IS the prompt: build its blocks
            # straight from the recorded sentinel pieces instead of rendering a second time.
            if seen_sys is not None:
                seen_sys.update(_sys_digests(text))
            return [imgs.blocks("".join(probe["raw_pieces"]))]
        return [render_replay(effective_messages, imgs, fence, seen_sys, max_bytes, routing_note=routing_note)]

    def rescue(reason: str) -> list[list[dict[str, Any]]] | None:
        # When an oversized unit (typically a >180 KB system band) would force single-prompt trimming
        # to evict conversation history or cut system text, split that unit across priming parts
        # instead while trimming only an oversized final region. Non-lossy cases keep fallback().
        if cap < 1_024 or tail <= 0:
            return None
        stats: dict[str, Any] = {}
        render_replay(
            effective_messages, _Images(), fence, None, max_bytes,
            routing_note=routing_note, stats=stats,
        )
        if not stats.get("lossy"):
            return None
        cut_points = sorted({0, *probe["cuts"], tail, len(text)})
        units = [text[a:b] for a, b in zip(cut_points, cut_points[1:]) if a < tail]
        packed, cur, cur_bytes, split_units = [], "", 0, 0
        for whole in units:
            pieces = _split_oversized_unit(whole, cap)
            split_units += len(pieces) > 1
            for piece in pieces:
                piece_bytes = _utf8_bytes(piece)
                if cur and cur_bytes + piece_bytes > cap:
                    packed.append(cur)
                    cur, cur_bytes = "", 0
                cur += piece
                cur_bytes += piece_bytes
        if cur:
            packed.append(cur)
        total = len(packed) + 1
        if total > MAX_REPLAY_SEGMENTS:
            return None
        raw_prefix = "".join(probe["raw_pieces"][: len(units)])
        raw_final = "".join(probe["raw_pieces"][len(units) :])
        final_trimmed = _utf8_bytes(text[tail:]) > budget
        if final_trimmed:
            # Media is numbered in render order, so the prefix owns 1..k: forget what only the final
            # region registered, then let the trimmed render register just the media it keeps.
            for grp, items, index, off in (
                ("img", imgs.items, imgs._index, imgs._offset),
                ("aud", imgs.aud_items, imgs._aud_index, imgs._aud_offset),
            ):
                k = max(
                    (
                        int(m.group(grp)) - off
                        for m in imgs._sentinel_all.finditer(raw_prefix)
                        if m.group(grp) is not None
                    ),
                    default=0,
                )
                del items[k:]
                for key in [key for key, number in index.items() if number - off > k]:
                    del index[key]
            valid = [m for m in effective_messages if isinstance(m, dict)]
            start = max((i for i, m in enumerate(valid) if m.get("role") == "user"), default=0)
            final_msgs = [m for m in valid[start:] if m.get("role") != "system"]
            final_seen: set[str] = set()
            final_blocks = render_replay(final_msgs, imgs, fence, final_seen, max_bytes)
            if seen_sys is not None:
                seen_sys.update(_sys_digests(text[:tail]))
                seen_sys.update(final_seen)
        else:
            final_blocks = imgs.blocks(raw_final)
            if seen_sys is not None:
                seen_sys.update(_sys_digests(text))
        logger.info(
            "acp-mcp replay rescued: %s; history kept, %d unit(s) split, %d parts, final region %s",
            reason, split_units, total, "trimmed" if final_trimmed else "intact",
        )
        return [[{"type": "text", "text": _segment_header(i, total) + chunk}]
                for i, chunk in enumerate(packed, 1)] + [final_blocks]

    def fallback(reason: str) -> list[list[dict[str, Any]]]:
        rescued = rescue(reason)
        if rescued is not None:
            return rescued
        logger.warning("acp-mcp segmented replay skipped: %s; falling back to the trimmed replay", reason)
        # The probe registered the untrimmed replay's images; the trimmed render must price
        # only the kept ones, so reset the sink before rendering again.
        _reset_media_sink(imgs)
        return [render_replay(effective_messages, imgs, fence, seen_sys, max_bytes, routing_note=routing_note)]

    if _utf8_bytes(text[tail:]) > budget:
        return fallback(f"the final part exceeds the {budget}-byte part budget")
    points = sorted({0, *probe["cuts"], tail, len(text)})
    tail_bytes = _utf8_bytes(text[tail:])
    bodies, body, size, body_piece = [], "", 0, 0
    final = False
    for i, (a, b) in enumerate(zip(points, points[1:])):
        unit = text[a:b]
        unit_bytes = _utf8_bytes(unit)
        limit = budget if a >= tail else cap
        if unit_bytes > limit:
            return fallback(f"a single message exceeds the {cap}-byte part budget")
        if a >= tail and not final:
            # Entering the final region: it stays ONE part — close the priming body first when
            # the whole final region cannot ride along inside the budget.
            if body and size + tail_bytes > budget:
                bodies.append(body)
                body, size, body_piece = "", 0, i
            final = True
        elif not final and body and size + unit_bytes > limit:
            bodies.append(body)
            body, size, body_piece = "", 0, i
        body += unit
        size += unit_bytes
    bodies.append(body)
    n = len(bodies)
    if n > MAX_REPLAY_SEGMENTS:
        return fallback(f"{n} parts needed, more than the {MAX_REPLAY_SEGMENTS} allowed")
    if seen_sys is not None:
        seen_sys.update(_sys_digests(text))
    parts = [[{"type": "text", "text": _segment_header(i, n) + body}] for i, body in enumerate(bodies[:-1], 1)]
    # The final part carries the request: attach its images through the session sink. Sentinels
    # (never user-typed marker strings) decide placement, and the sink keeps its numbering in
    # sync, so a later turn continues past the replay's markers instead of restarting at #1.
    parts.append(imgs.blocks("".join(probe["raw_pieces"][body_piece:])))
    return parts


def render_delta(delta: list[dict[str, Any]], imgs: _Images | None = None,
                 seen_sys: set[str] | None = None) -> list[dict[str, Any]]:
    imgs = imgs if imgs is not None else _Images()
    text = "\n\n".join(dedupe_system_messages(imgs.text(m.get("content")), seen_sys)
                       for m in delta if isinstance(m, dict) and m.get("role") == "user")
    return imgs.blocks(text)


def tool_answer(content: Any, seen_sys: set[str] | None = None) -> tuple[str, list[tuple[str, str]]]:
    """A Hermes tool row's content as (text, inline images) for the parked MCP result."""
    return dedupe_system_messages(_text(content), seen_sys), images(content)


_DEFAULT_GET_RUNTIME_SESSION_ENV = get_runtime_session_env


def _gateway_session_context_available() -> bool:
    """True when ``gateway.session_context`` is loaded or importable."""
    sentinel = object()
    loaded = sys.modules.get("gateway.session_context", sentinel)
    if loaded is not sentinel:
        return loaded is not None
    try:
        return importlib.util.find_spec("gateway.session_context") is not None
    except Exception:
        return "gateway" in sys.modules and sys.modules["gateway"] is not None


def _capture_hermes_session_id() -> str:
    """Capture the CURRENT request thread's explicit Hermes session id (fail-closed).

    Called on the request thread at turn start (issue #124). When a live
    ``gateway.session_context`` runtime is available, any lookup failure returns
    ``""`` rather than falling back to process-global ``os.environ`` (which may
    hold another conversation's stale ID); frames then drop as
    ``dropped_no_session_identity``. Genuine standalone runtimes without
    ``gateway.session_context`` retain the seam's explicit env fallback (while
    still failing closed for delegated children).
    """
    if get_runtime_session_env is not _DEFAULT_GET_RUNTIME_SESSION_ENV:
        try:
            session_id, _session_key = get_runtime_session_env()
        except Exception:
            return ""
        return str(session_id or "").strip()

    try:
        import gateway.session_context as sc
    except ImportError:
        if _gateway_session_context_available():
            return ""
        try:
            session_id, _session_key = get_runtime_session_env()
        except Exception:
            return ""
        return str(session_id or "").strip()
    except Exception:
        return ""

    try:
        bound_fn = getattr(sc, "bound_session_env", None)
        if callable(bound_fn):
            return str(bound_fn("HERMES_SESSION_ID") or "").strip()
        bound_value_fn = getattr(sc, "_bound_session_value", None)
        unset = getattr(sc, "_UNSET", None)
        if callable(bound_value_fn) and unset is not None:
            val = bound_value_fn("HERMES_SESSION_ID")
            return "" if val is unset else str(val or "").strip()
        session_id_var = getattr(sc, "_SESSION_ID", None)
        if session_id_var is not None and unset is not None and callable(getattr(session_id_var, "get", None)):
            val = session_id_var.get()
            return "" if val is unset else str(val or "").strip()
        get_fn = getattr(sc, "get_session_env", None)
        if callable(get_fn):
            return str(get_fn("HERMES_SESSION_ID", "") or "").strip()
        return ""
    except Exception:
        return ""


def _inflight_view(messages: list[dict[str, Any]]) -> TurnView:
    msgs = [m for m in messages if isinstance(m, dict)]
    return TurnView(consumed=len(msgs), prefix_fp=fingerprint(msgs), live=True, seen=tuple(project(m) for m in msgs))


DETACH_CANCEL_WAIT_SECONDS = 8.0  # parked call deadline is 170 s; unified CLI MCP limit is 180 s
TOOL_TEXT_INLINE_BYTES = 10_000  # unified CLI silently cuts MCP text results above 10,240 bytes
TOOL_TEXT_SETTLE_SECONDS = 0.5  # settle window to gather sequential sibling tools/call before cancel
DETACHED_TEXT_PART_BYTES = 150_000
MAX_DETACHED_TEXT_BYTES = 900_000
MAX_DETACHED_IMAGE_PROMPT_CHARS = 16_000_000
HELD_HANDOFF_BUSY_TEXT = (
    "not executed: the full output of the previous tool call is arriving in the next message; "
    "wait for it before calling tools again"
)
DETACHED_BUSY_TEXT = (
    "not executed: this prompt is being cancelled after a long-running tool call was detached; "
    "wait for the next message with the completed tool result"
)
DETACHED_REPEAT_TEXT = (
    "not executed: this exact call has just finished and its result is in the message above; "
    "issue it again only if it really has to run a second time"
)
DETACHED_PREAMBLE = (
    "The last tool call above ran longer than this runtime can wait for, so its step was closed while the "
    "tool kept running. It has now finished normally: it ran exactly once and its complete result is below. "
    "Ignore any cancelled or interrupted status shown for it and do not run it again."
)


def _detached_call_label(call: Any) -> str:
    """Name a detached tool result by tool and arguments (the plugin-minted call id is opaque to the model)."""
    args = _trim_utf8_middle(canonical_args(getattr(call, "arguments", None)), 600, label="arguments")
    return f"{getattr(call, 'name', '') or 'tool'} {args}"


def _split_utf8_text(text: str, limit: int) -> list[str]:
    """Split *text* into UTF-8 chunks of at most *limit* bytes, preferring newline boundaries."""
    if _utf8_bytes(text) <= limit:
        return [text]
    out: list[str] = []
    remaining = text
    while remaining:
        if _utf8_bytes(remaining) <= limit:
            out.append(remaining)
            break
        raw = remaining.encode("utf-8")
        cut = raw[:limit].decode("utf-8", errors="ignore")
        if not cut:
            cut = remaining[0]
        nl = cut.rfind("\n")
        if nl > len(cut) // 2:
            cut = cut[: nl + 1]
        out.append(cut)
        remaining = remaining[len(cut) :]
    return out


def _tool_held_stub(text_bytes: int = 0, image_count: int = 0) -> str:
    """Compact MCP reply stub telling the model deferred text and/or images arrive in the next user message."""
    if image_count > 0 and text_bytes > 0:
        noun = "1 image" if image_count == 1 else f"{image_count} images"
        return (
            f"[Call succeeded. Not attached here: {noun} and the full text output ({text_bytes} bytes) of this result. "
            "They arrive in the next user message, as soon as this batch of tool calls is finished. "
            "Do not repeat the call and do not describe or judge its output before that.]"
        )
    if image_count > 0:
        noun = "1 image" if image_count == 1 else f"{image_count} images"
        verb = "It arrives" if image_count == 1 else "They arrive"
        return (
            f"[Call succeeded. Not attached here: {noun} from this result. "
            f"{verb} in the next user message, as soon as this batch of tool calls is finished. "
            "Do not repeat the call and do not describe or judge the visual content before that.]"
        )
    return (
        f"[Call succeeded. Not attached here: the full text output ({text_bytes} bytes) of this result. "
        "It arrives in the next user message, as soon as this batch of tool calls is finished. "
        "Do not repeat the call and do not describe or judge its output before that.]"
    )


def _tool_text_stub(text_bytes: int) -> str:
    """Compact MCP reply stub telling the model the full >10 KB output arrives in the next user message."""
    return _tool_held_stub(text_bytes=text_bytes, image_count=0)


def _render_held_prompts(
    items: list[tuple[str, str, list[tuple[str, str]]]],
    imgs: _Images,
    fence: str,
    *,
    preamble: str = "",
) -> list[list[dict[str, Any]]]:
    """Format held/detached tool outputs (text + native image blocks) into one or more warm ``session/prompt`` payloads."""
    # Register images per chunk (not up front) so multi-chunk image batches exceeding MAX_PROMPT_IMAGES
    # attach every image across sequential prompts without triggering _Images.blocks()'s newest-N skip.
    units: list[tuple[str, tuple[str, str] | None, int, int]] = []  # (text/header, (mime,b64)|None, utf8 bytes, b64 chars)
    for label, text_out, img_items in items:
        body = text_out if text_out else ("(no output)" if not img_items else "")
        if body:
            whole = _trim_utf8_middle(body, MAX_DETACHED_TEXT_BYTES, label="tool output")
            pieces = _split_utf8_text(whole, DETACHED_TEXT_PART_BYTES)
            for idx, piece in enumerate(pieces, 1):
                suffix = f" (piece {idx} of {len(pieces)})" if len(pieces) > 1 else ""
                unit = f"[Text output of {label}{suffix}]\n<<<{fence}\n{piece}\n{fence}>>>"
                units.append((unit, None, _utf8_bytes(unit), 0))
        for idx, (mime, data) in enumerate(img_items, 1):
            suffix = f" (image {idx} of {len(img_items)})" if len(img_items) > 1 else ""
            header = f"[Image from {label}{suffix}]"
            units.append((header, (mime, data), _utf8_bytes(header) + 32, max(1, len(data))))
    if not units:
        units.append(("(no output)", None, len("(no output)"), 0))
    chunks: list[list[tuple[str, tuple[str, str] | None]]] = [[]]
    n_img = text_bytes = img_chars = 0
    for text_or_header, img_pair, unit_bytes, chars in units:
        is_img = img_pair is not None
        if chunks[-1] and (
            n_img + int(is_img) > MAX_PROMPT_IMAGES
            or img_chars + chars > MAX_DETACHED_IMAGE_PROMPT_CHARS
            or text_bytes + unit_bytes > MAX_REPLAY_BYTES - 8_192
        ):
            chunks.append([])
            n_img = text_bytes = img_chars = 0
        chunks[-1].append((text_or_header, img_pair))
        n_img += int(is_img)
        text_bytes += unit_bytes
        img_chars += chars
    total = len(chunks)
    prompts: list[list[dict[str, Any]]] = []
    for index, chunk in enumerate(chunks, 1):
        part = f" (part {index}/{total})" if total > 1 else ""
        rendered_units: list[str] = []
        for text_or_header, img_pair in chunk:
            if img_pair is not None:
                mime, data = img_pair
                rendered_units.append(f"{text_or_header}\n{imgs.image_sentinel(mime, data)}")
            else:
                rendered_units.append(text_or_header)
        lines = [
            f"Output of the tool calls above{part}, each item under the call it came from:",
            *rendered_units,
        ]
        if preamble:
            lines.insert(0, preamble)
        if index < total:
            lines.append("More follows. Do not act on it yet and do not call tools.\nReply with exactly: ACK")
        else:
            lines.append(
                "Continue with the user's request, using the tool results above and these items. Do not repeat "
                "calls that already returned a result. If a call you planned in that step was cancelled or "
                "not executed, issue it now."
            )
        prompts.append(imgs.blocks("\n\n".join(lines)))
    return prompts


def _render_detached_prompts(
    items: list[tuple[str, str, list[tuple[str, str]]]],
    imgs: _Images,
    fence: str,
) -> list[list[dict[str, Any]]]:
    return _render_held_prompts(items, imgs, fence, preamble=DETACHED_PREAMBLE)


STANDBY_REFILL_DELAY_SECONDS = 0.6  # brief settle pause after open/resume before background pre-warm (#319)


class _CallbackRelay:
    """Thread-safe rebound callback holder for a pre-warmed standby MCP server + permission gate."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._on_call: Callable[[ParkedCall], None] | None = None
        self._on_deadline: Callable[[ParkedCall], None] | None = None
        self._on_foreign: Callable[[Any], None] | None = None

    def bind(
        self,
        *,
        on_call: Callable[[ParkedCall], None],
        on_deadline: Callable[[ParkedCall], None],
        on_foreign: Callable[[Any], None],
    ) -> None:
        with self._lock:
            self._on_call = on_call
            self._on_deadline = on_deadline
            self._on_foreign = on_foreign

    def on_call(self, call: ParkedCall) -> None:
        with self._lock:
            fn = self._on_call
        if fn is not None:
            fn(call)
        else:
            call.answer("standby session not claimed", is_error=True)

    def on_deadline(self, call: ParkedCall) -> None:
        with self._lock:
            fn = self._on_deadline
        if fn is not None:
            fn(call)

    def on_foreign(self, update: Any) -> None:
        with self._lock:
            fn = self._on_foreign
        if fn is not None:
            fn(update)


class _StandbyEntry:
    """One pre-warmed (spawn + initialize + session/new) ACP session ready for immediate handoff."""

    def __init__(
        self,
        *,
        conn: AcpConnection,
        cwd: str,
        server: ParkedMcpServer,
        gate: PermissionGate,
        relay: _CallbackRelay,
        session: AcpSession,
        tools_fp: str,
        model_key: str,
        req_model: str,
        env_scope: str,
        created_at: float,
    ) -> None:
        self.conn = conn
        self.cwd = cwd
        self.server = server
        self.gate = gate
        self.relay = relay
        self.session = session
        self.tools_fp = tools_fp
        self.model_key = model_key
        self.req_model = req_model
        self.env_scope = env_scope
        self.created_at = created_at
        self._closed = False

    def match_key(self) -> tuple[str, str, str, str]:
        return (self.tools_fp, self.model_key, self.req_model, self.env_scope)

    def is_healthy(self, now: float, ttl: float) -> bool:
        if self._closed or ttl <= 0.0 or (now - self.created_at) > ttl:
            return False
        return not (getattr(self.conn, "exited", False) or getattr(self.conn, "closed", False))

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            self.server.retire()
            self.server.close()
        except Exception:
            pass
        try:
            self.session.close()
        except Exception:
            pass
        try:
            self.conn.close()
        except Exception:
            pass
        shutil.rmtree(self.cwd, ignore_errors=True)


class _StandbyPool:
    """Opt-in single-slot background pre-warmer owned by Registry (issue #319).

    Hides ~2s cold open latency (spawn + initialize + session/new) on new keyed
    conversations while preserving ``--process-per-session`` isolation. Reuses
    ``idle_ttl_seconds`` and honors ``max_idle_warm`` (disabled when ``<= 0``).
    Zero-tool and stateless/auxiliary calls are excluded.
    """

    def __init__(
        self,
        spawn: Callable[..., AcpConnection],
        *,
        limits_provider: Callable[[], tuple[float, int]],
        enabled_override: bool | None = None,
        env_source: Mapping[str, str] | None = None,
        refill_delay: float = STANDBY_REFILL_DELAY_SECONDS,
    ) -> None:
        self._spawn = spawn
        self._limits_provider = limits_provider
        try:
            sig = inspect.signature(spawn)
            self._spawn_accepts_model = (
                "model" in sig.parameters
                or any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
            )
        except (TypeError, ValueError):
            self._spawn_accepts_model = False
        self._enabled_override = bool(enabled_override) if enabled_override is not None else None
        self._env_source = dict(env_source) if env_source is not None else None
        self._refill_delay = max(0.0, float(refill_delay))
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._closed = False
        self._slot: _StandbyEntry | None = None
        self._epoch = 0
        self._inflight_key: tuple[str, str, str, str] | None = None
        self._inflight_done: threading.Event | None = None
        self._inflight_wake: threading.Event | None = None
        self._worker: threading.Thread | None = None

    def set_env_source(self, env_source: Mapping[str, str] | None) -> None:
        with self._lock:
            self._env_source = dict(env_source) if env_source is not None else None

    def _is_enabled(self) -> bool:
        if self._enabled_override is not None:
            enabled = self._enabled_override
        else:
            with self._lock:
                env = self._env_source
            enabled = _plugin_config.standby_warm(source_env=env)
        if not enabled:
            return False
        ttl, cap = self._limits_provider()
        return ttl > 0.0 and cap > 0

    def _pop_slot_locked(
        self, *, key: tuple[str, str, str, str], ts: float, ttl: float
    ) -> tuple[_StandbyEntry | None, _StandbyEntry | None]:
        """Return ``(claimed, stale_to_close)``; mismatched or unhealthy slots are always reaped."""
        slot = self._slot
        if slot is None:
            return None, None
        if not slot.is_healthy(ts, ttl):
            self._slot = None
            return None, slot
        if slot.match_key() == key:
            self._slot = None
            return slot, None
        # Mismatch on (tools_fp, model/thinking, req_model, env_scope): reap immediately so no stale child lingers.
        self._slot = None
        return None, slot

    def claim(
        self,
        *,
        tools_fp: str,
        model_key: str,
        req_model: str,
        env_scope: str,
        now: float | None = None,
        cancel_token: threading.Event | None = None,
        wait_inflight: bool = True,
        max_wait_seconds: float = 6.0,
    ) -> _StandbyEntry | None:
        if not self._is_enabled():
            self.reap_expired(now=now)
            return None
        ts = time.monotonic() if now is None else now
        ttl, _cap = self._limits_provider()
        key = (tools_fp, model_key, req_model, env_scope)
        wait_done: threading.Event | None = None
        wake_ev: threading.Event | None = None
        with self._lock:
            claimed, stale = self._pop_slot_locked(key=key, ts=ts, ttl=ttl)
            if (
                claimed is None
                and wait_inflight
                and not self._closed
                and self._inflight_key == key
                and self._inflight_done is not None
            ):
                wait_done = self._inflight_done
                wake_ev = self._inflight_wake
        if stale is not None:
            stale.close()
        if claimed is not None or wait_done is None:
            return claimed
        if wake_ev is not None:
            wake_ev.set()
        deadline = time.monotonic() + max(0.0, float(max_wait_seconds))
        while not wait_done.is_set():
            if self._closed or (cancel_token is not None and cancel_token.is_set()):
                return None
            rem = deadline - time.monotonic()
            if rem <= 0.0:
                break
            wait_done.wait(min(0.05, rem))
        if self._closed or (cancel_token is not None and cancel_token.is_set()):
            return None
        ts2 = time.monotonic() if now is None else now
        with self._lock:
            claimed2, stale2 = self._pop_slot_locked(key=key, ts=ts2, ttl=ttl)
        if stale2 is not None:
            stale2.close()
        return claimed2

    def schedule_refill(
        self,
        *,
        tools: list[dict[str, Any]] | None,
        tools_fp: str,
        model: str | None,
        thinking: str | None,
        req_model: str,
        env_scope: str,
        call_deadline: float,
    ) -> None:
        if not tools or not self._is_enabled():
            return
        ttl, cap = self._limits_provider()
        if ttl <= 0.0 or cap <= 0:
            return
        model_key = f"{model or ''}|{thinking or ''}"
        key = (tools_fp, model_key, req_model, env_scope)
        tools_copy = list(tools)
        now = time.monotonic()
        stale_mismatch: _StandbyEntry | None = None
        with self._lock:
            if self._closed:
                return
            if self._slot is not None:
                if self._slot.is_healthy(now, ttl) and self._slot.match_key() == key:
                    return
                stale_mismatch, self._slot = self._slot, None
            if self._inflight_key == key:
                return
            self._epoch += 1
            my_epoch = self._epoch
            self._inflight_key = key
            done_ev = threading.Event()
            wake_ev = threading.Event()
            prev_wake = self._inflight_wake
            self._inflight_done = done_ev
            self._inflight_wake = wake_ev
            if prev_wake is not None:
                prev_wake.set()

            def warm_worker() -> None:
                entry: _StandbyEntry | None = None
                stale_old: _StandbyEntry | None = None
                cwd: str | None = None
                conn: AcpConnection | None = None
                server: ParkedMcpServer | None = None
                session: AcpSession | None = None
                try:
                    if self._refill_delay > 0.0:
                        wake_ev.wait(self._refill_delay)
                        if self._stop.is_set():
                            return
                    with self._lock:
                        if self._closed or self._epoch != my_epoch:
                            return
                    with _acp_open_guard():
                        with self._lock:
                            if self._closed or self._epoch != my_epoch:
                                return
                        cwd = _make_acp_cwd()
                        if self._spawn_accepts_model:
                            conn = self._spawn("", cwd, model=req_model or None)
                        else:
                            conn = self._spawn("", cwd)
                        relay = _CallbackRelay()
                        server = ParkedMcpServer(
                            mcp_tools(tools_copy),
                            relay.on_call,
                            deadline=call_deadline,
                            on_deadline=relay.on_deadline,
                        ).start()
                        gate = PermissionGate(
                            server.server_name,
                            server.tool_names,
                            on_foreign_tool_call=relay.on_foreign,
                            on_our_tool_completed=server.mark_completed,
                            schema_read_root_provider=lambda c=conn: getattr(c, "child_home", None),
                        )
                        session = new_session(
                            conn,
                            mcp_server=server.acp_mcp_server_config(),
                            gate=gate,
                            model=model,
                            thinking=thinking,
                        )
                        entry = _StandbyEntry(
                            conn=conn,
                            cwd=cwd,
                            server=server,
                            gate=gate,
                            relay=relay,
                            session=session,
                            tools_fp=tools_fp,
                            model_key=model_key,
                            req_model=req_model,
                            env_scope=env_scope,
                            created_at=time.monotonic(),
                        )
                    cur_ttl, cur_cap = self._limits_provider()
                    discard = False
                    with self._lock:
                        if (
                            self._closed
                            or self._epoch != my_epoch
                            or cur_cap <= 0
                            or not entry.is_healthy(time.monotonic(), cur_ttl)
                        ):
                            discard = True
                        else:
                            stale_old, self._slot = self._slot, entry
                    if discard:
                        entry.close()
                    else:
                        logger.info(
                            "acp-mcp standby: warmed slot model=%s thinking=%s",
                            model or "-",
                            thinking or "-",
                        )
                    if stale_old is not None:
                        stale_old.close()
                except Exception as exc:  # noqa: BLE001 - background pre-warm must never disrupt callers
                    logger.debug("acp-mcp standby warm skipped: %s: %s", type(exc).__name__, exc)
                    if entry is not None:
                        entry.close()
                    else:
                        if server is not None:
                            try:
                                server.retire()
                                server.close()
                            except Exception:
                                pass
                        if session is not None:
                            try:
                                session.close()
                            except Exception:
                                pass
                        if conn is not None:
                            try:
                                conn.close()
                            except Exception:
                                pass
                        if cwd is not None:
                            shutil.rmtree(cwd, ignore_errors=True)
                finally:
                    with self._lock:
                        if self._epoch == my_epoch and self._inflight_key == key:
                            self._inflight_key = None
                            if self._inflight_done is done_ev:
                                self._inflight_done = None
                            if self._inflight_wake is wake_ev:
                                self._inflight_wake = None
                    done_ev.set()

            t = threading.Thread(target=warm_worker, name="acp-standby-warm", daemon=True)
            self._worker = t
            t.start()
        if stale_mismatch is not None:
            stale_mismatch.close()

    def reap_expired(self, *, now: float | None = None) -> int:
        ts = time.monotonic() if now is None else now
        ttl, cap = self._limits_provider()
        stale: _StandbyEntry | None = None
        with self._lock:
            if self._slot is not None and (cap <= 0 or not self._slot.is_healthy(ts, ttl)):
                stale, self._slot = self._slot, None
        if stale is not None:
            stale.close()
            return 1
        return 0

    def close(self) -> None:
        with self._lock:
            self._closed = True
            self._epoch += 1
            self._inflight_key = None
            wake_ev, self._inflight_wake = self._inflight_wake, None
            done_ev, self._inflight_done = self._inflight_done, None
            slot, self._slot = self._slot, None
            worker = self._worker
            self._worker = None
        self._stop.set()
        if wake_ev is not None:
            wake_ev.set()
        if done_ev is not None:
            done_ev.set()
        if slot is not None:
            slot.close()
        if worker is not None and worker is not threading.current_thread() and worker.is_alive():
            worker.join(timeout=1.0)


class Conversation:
    def __init__(self, key: str, spawn: Callable[..., AcpConnection], *, stateless: bool = False,
                 step_deadline: float | None = None, call_deadline: float = DEFAULT_DEADLINE_SECONDS,
                 terminal_tools: frozenset[str] = frozenset(),
                 collect_window: float | None = None,
                 detach_long_calls: bool | None = None,
                 detach_cancel_wait: float = DETACH_CANCEL_WAIT_SECONDS,
                 warm_tool_text_prompt: bool | None = None,
                 warm_tool_image_prompt: bool | None = None,
                 tool_text_settle: float = TOOL_TEXT_SETTLE_SECONDS,
                 max_failovers: int | None = None, failover_deadline: float | None = None,
                 initial_conn: AcpConnection | None = None, cwd: str | None = None, owns_cwd: bool = False,
                 fence: str | None = None, max_sessions_per_conn: int | None = None,
                 env_source: Mapping[str, str] | None = None,
                 resume_store_path: Path | None = None,
                 resume_scope: str = "",
                 standby: _StandbyPool | None = None):
        self.key = key
        self._env_source = dict(env_source) if env_source is not None else None
        self._resume_store_path = resume_store_path
        self._resume_scope = str(resume_scope or "").strip()
        self._standby = standby if not stateless else None
        self._ckpt_persisted = False
        self._spawn = spawn  # (key, cwd[, model=...]) -> started + initialized AcpConnection
        try:
            sig = inspect.signature(spawn)
            self._spawn_accepts_model = (
                "model" in sig.parameters
                or any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
            )
        except (TypeError, ValueError):
            self._spawn_accepts_model = False
        self._conn_model = ""
        self.stateless = stateless
        self._step_deadline_override = float(step_deadline) if step_deadline is not None else None
        self.call_deadline = call_deadline
        self._detach_long_calls_override: bool | None = (
            bool(detach_long_calls) if detach_long_calls is not None else None
        )
        self._detach_cancel_wait = max(0.05, float(detach_cancel_wait))
        self._warm_tool_text_prompt_override: bool | None = (
            bool(warm_tool_text_prompt) if warm_tool_text_prompt is not None else None
        )
        self._warm_tool_image_prompt_override: bool | None = (
            bool(warm_tool_image_prompt) if warm_tool_image_prompt is not None else None
        )
        self._tool_text_settle = max(0.0, float(tool_text_settle))
        self.terminal_tools = frozenset(terminal_tools)
        self._collect_window_override: float | None = (
            None
            if collect_window is None
            else max(0.0, min(float(collect_window), COLLECT_WINDOW_MAX_SECONDS))
        )
        # Issue #116 bounded in-turn account failover (see run()).  The cap is
        # a hard contract: a mux pool is small and every failover is a full
        # replay (fresh spawn, prompt-cache miss, re-armed duplicate-tool guard).
        # ``failover_deadline`` bounds the TOTAL wall time of one run() across
        # all attempts; it defaults to one step budget per attempt.
        self._max_failovers_override = None if max_failovers is None else max(0, min(int(max_failovers), 2))
        self.failover_deadline = failover_deadline
        # Only a directory this conversation created is deleted on close; a caller's cwd (or initial_conn's) is not.
        # close() deletes the cwd only if this conversation created it, or the caller hands ownership over
        # (owns_cwd=True, e.g. a pool's pre-warmed temp dir); a caller's own workspace is never deleted.
        self.cwd = cwd or (initial_conn.cwd if initial_conn is not None else None)
        self._owns_cwd = self.cwd is None or owns_cwd
        if self.cwd is None:
            self.cwd = _make_acp_cwd()  # empty dedicated dir (H1), outside the pruned scratch tree (#170)
        self.lock = threading.RLock()  # state only; never held while waiting on agy
        self._spawn_lock = threading.Lock()  # serialises child spawn (outside self.lock)
        self.events: queue.Queue[tuple[int, str, Any]] = queue.Queue()
        self.gen = 0
        self.retire_reason = ""
        self.conn: AcpConnection | None = initial_conn
        self._max_sessions_per_conn_override = max_sessions_per_conn
        self._conn_sessions = 0
        self.server: ParkedMcpServer | None = None
        self.session: AcpSession | None = None
        self.prompt_thread: threading.Thread | None = None
        self.tools_fp = ""
        self.model = ""
        # Issue #124: the explicit Hermes session id and requested model captured
        # on the request thread at turn start. usage_update frames are attributed
        # ONLY through this binding (the connection reader thread has no Hermes
        # session context); an empty binding fails closed as dropped_no_session_identity.
        self._turn_session_id = ""
        self._turn_model = ""
        self.view = TurnView()
        self.handed: list[ParkedCall] = []
        self.guard: set[tuple[str, str]] = set()
        self.guard_refusals = 0
        self._prompt_seq = 0
        self._step_detached = False
        self._detached_cancelling = False
        self._detached_guard: set[tuple[str, str]] = set()  # refuses ONE immediate repeat of a detached call
        self._held_tool_outputs: list[tuple[str, str, list[tuple[str, str]]]] = []
        self._held_call_sigs: set[tuple[str, str]] = set()
        self._held_outputs_due = 0.0
        self._held_handoff_cancelling = False
        # Issue #201: tool activity handed off during the CURRENT user turn. A vendor
        # quota-exhaustion refusal arriving after tools executed keeps the existing
        # content_filter shape instead of triggering automatic in-turn failover (the
        # replay-suppression invariant class): silently re-running a turn whose side
        # effects already happened is never safe. Reset at each new-request
        # classification branch in begin(); it survives handoff resumes within a turn.
        self._turn_tool_activity = False
        self.owner_token: threading.Event | None = None
        self.text: list[str] = []
        self.reasoning: list[str] = []
        # Adapter-local usage estimate (usage_contract rule 1): estimated tokens of
        # text sent INTO the current native session, and estimated tokens the server
        # has GENERATED in it.  Never server-reported readings; reset on _retire
        # because a new generation starts with an empty server context.
        self._sent_est = 0
        self._gen_output_est = 0
        self._gen_output_fold_base = 0
        self.occupancy: dict[str, int | float] | None = None  # usage_update used/size: occupancy reading, never billing
        self.frame_usage: dict[str, int] | None = None  # usage_update token fields: telemetry only
        self._occupancy_anchor: int | None = None  # issue #219: last gated usage_update anchor for completion.usage
        # Issue #222: raw session/prompt result usage dict of this segment's last prompt
        # (adapter-local telemetry scope). Only its BOUNDED RATIO may reach completion.usage,
        # through the single-owner gate in parked/usage_contract.py — never the raw sums.
        self._turn_prompt_usage: dict[str, Any] | None = None
        # Issue #225 / #293: measured per-hop cache-projection chain. ``_hop_wm`` is the last
        # valid cumulative turnUsage snapshot consumed in this ``session/prompt`` (user turn)
        # series; ``_hop_seg_base`` is the baseline of the segment being collected (None reads
        # as a zero baseline — the first measured hop of that prompt). Both advance under
        # self.lock at frame consumption and at each fold, so one snapshot pair never projects
        # twice. A non-monotonic observation within the same prompt rebases the chain and marks
        # ``_hop_dirty`` (that segment's bucket stays absent). The chain is reset on every new
        # ``session/prompt`` in ``_start_prompt()`` and with session identity in ``_retire()``:
        # ``turnUsage`` restarts from zero per ``session/prompt`` (continue/switch/replay/nudge),
        # whereas a tool-handoff resume (``resume_held``) continues the same in-flight prompt
        # and never calls ``_start_prompt()``, keeping the cumulative series intact across hops.
        self._hop_wm: dict[str, int] | None = None
        self._hop_seg_base: dict[str, int] | None = None
        self._hop_dirty = False
        # Issue #225 carry-forward: the last MEASURED positive hop ratio of this
        # ``session/prompt`` series. A fold whose usage_update frame has not landed yet sees an
        # unchanged cumulative series (``_hop_seg_base == _hop_wm``, Δinput == 0 and Δcached == 0)
        # — dropping its cache bucket to absent there dragged the dashboard hit share down while
        # frames were merely in flight. Such a fold now projects
        # ``min(anchor, round(_last_hop_ratio * anchor))`` under the carry-forward marker instead.
        # The ratio is stored under self.lock whenever a valid measurement lands and reset to None
        # on new ``session/prompt`` (``_start_prompt()`` — including in-place model ``switch``),
        # retire, non-monotonic rebase, and a measured TRUE MISS (Δinput > 0, Δcached == 0) so no
        # stale shape ever projects over a new turn, a new model, or a real miss.
        self._last_hop_ratio: float | None = None
        self.images = _Images()  # image numbering of the current ACP session
        self._seen_sys_msgs: set[str] = set()  # sha256 of large <system-message> blocks already sent in this session
        self.fence = fence or "TOOL-OUTPUT-" + secrets.token_hex(4)  # unguessable to tool output, stable across replays
        self.nudged = False  # one re-ask per user turn after a degenerate final reply
        self._pending_prompts: list[list[dict[str, Any]]] = []
        self.last_activity = time.monotonic()
        self.last_used = time.monotonic()
        self.closed = False

    def _is_detached_or_auxiliary(self) -> bool:
        key = self.key or ""
        if (
            self.stateless
            or "\0auxiliary:" in key
            or ":auxiliary:" in key
            or "\0background_review" in key
            or "\0side_question" in key
            or bool(get_auxiliary_call_task())
        ):
            return True
        try:
            if is_delegated_child_context():
                return True
        except Exception:  # noqa: BLE001 - fail-open outside Hermes runtime
            pass
        try:
            if get_current_write_origin() in ("background_review", "side_question"):
                return True
        except Exception:  # noqa: BLE001 - fail-open outside Hermes runtime
            pass
        return False

    def _disk_resume_eligible(self) -> bool:
        if not self.key or self._resume_store_path is None or self._is_detached_or_auxiliary():
            return False
        return (
            parked_resume_enabled(self._env_source)
            and parked_resume_ttl_seconds(self._env_source) > 0
        )

    def _clear_disk_checkpoint_unlocked(self) -> None:
        if self._resume_store_path is not None and self.key:
            delete_parked_checkpoint(self._resume_store_path, self.key)

    # ---- public ---------------------------------------------------------------------------------------------

    def run(self, messages: list[dict[str, Any]], tools: list[dict[str, Any]] | None, model: str | None,
            token: threading.Event | None = None, thinking: str | None = None) -> dict:
        """Serve one create. Returns {"text", "reasoning", "tool_calls": [ParkedCall], "finish_reason"}.

        Issue #116: a retryable ``RateLimited`` means the mux already quarantined
        the lane this conversation's child was bound to; the retired session and
        the dropped connection make the next ``begin`` a full ``render_replay``
        on a freshly spawned mux (healthy lane), carrying
        ``<ACTIVE_REQUEST_PROGRESS>`` and the duplicate-tool guard.  That
        failover is bounded by ``max_failovers`` and ONE shared deadline across
        all attempts.  Every other outcome — replay-suppressed (native tool
        activity), user cancellation, step/parked-call timeouts, open failures
        (e.g. every lane quarantined), exhausted budget or deadline — surfaces
        to Hermes unchanged.
        """
        max_failovers = self.max_failovers
        retries = max_failovers
        deadline = time.monotonic() + (
            self.step_deadline * (1 + max_failovers)
            if self.failover_deadline is None else self.failover_deadline
        )
        while True:
            try:
                started = self.begin(messages, tools, model, token, thinking)
                return started if "guest" in started else self.finish(started)
            except (RateLimited, ModelUnsupported) as exc:
                if (retries <= 0 or time.monotonic() > deadline
                        or (token is not None and token.is_set())):
                    raise
                retries -= 1
                reason = "model-unsupported" if isinstance(exc, ModelUnsupported) else "rate-limited"
                logger.warning("acp-mcp: %s on the bound mux lane; failing over to a "
                               "fresh mux (%d failover(s) left)", reason, retries)

    def begin(self, messages: list[dict[str, Any]], tools: list[dict[str, Any]] | None, model: str | None,
              token: threading.Event | None = None, thinking: str | None = None,
              only: tuple[str, ...] | None = None) -> dict:
        """Classify and claim this conversation for one create without waiting on agy.

        Returns a handle for ``finish()``, ``{"guest": True}``, or ``{"declined": kind}`` when ``only`` is given and
        the decision is not in it (no state is touched then). Once a handle is returned the view is live, so a
        concurrent caller classifying this conversation sees it busy (the gateway's branch pool relies on this).
        """
        token = token or threading.Event()
        if token.is_set():
            raise CancelledByUser("request cancelled")
        # Issue #124: capture the durable-usage binding on THIS request thread at
        # turn start; frames are attributed through it, never through whatever
        # context the connection reader thread happens to hold.
        req_session_id = _capture_hermes_session_id()
        req_model = str(model or "").strip()
        tools_fp = json.dumps(mcp_tools(tools), sort_keys=True)
        tools_digest = hashlib.sha256(tools_fp.encode("utf-8")).hexdigest()
        disk_ckpt: dict[str, Any] | None = None
        if only is None and self.view.consumed == 0 and self._disk_resume_eligible():
            disk_ckpt = load_parked_checkpoint(
                self._resume_store_path,
                self.key,
                expected_scope=self._resume_scope,
                ttl_seconds=parked_resume_ttl_seconds(self._env_source),
            )
        need_open = False
        need_switch = False
        need_resume = False
        need_detached_prompt = False
        detached_handoff: dict[str, Any] | None = None
        switch_delta: list[dict[str, Any]] = []
        resume_delta: list[dict[str, Any]] = []
        resume_ckpt: dict[str, Any] | None = None
        invalidate_ckpt = False
        pending_usage: list[tuple[dict[str, Any], str, str, str, int]] = []
        pruned_dir = (
            Path(self._env_source["HERMES_HOME"]).expanduser() / "cache" / "pruned"
            if self._env_source and str(self._env_source.get("HERMES_HOME") or "").strip()
            else None
        )
        with self.lock:
            decision = classify(messages, self.view, tools, pruned_dir=pruned_dir)
            why = decision.reason
            if (
                only is None
                and decision.kind == "replay"
                and self.view.consumed == 0
                and not self.view.retired
                and disk_ckpt is not None
                and not (disk_ckpt or {}).get("prefix_drifted", False)
                and self._disk_resume_eligible()
            ):
                msgs_clean = [m for m in messages if isinstance(m, dict)]
                ckpt_consumed = int(disk_ckpt["consumed"])
                if disk_ckpt["tools_fp"] == tools_digest and 0 < ckpt_consumed < len(msgs_clean):
                    disk_ok, disk_durable = disk_prefix_matches(
                        msgs_clean[:ckpt_consumed],
                        expected_prefix_fp=disk_ckpt["prefix_fp"],
                        expected_durable_fp=str(disk_ckpt.get("durable_prefix_fp") or ""),
                        expected_image_hashes=disk_ckpt.get("prefix_image_hashes") or (),
                        pruned_dir=pruned_dir,
                    )
                    if disk_ok:
                        cand_delta = msgs_clean[ckpt_consumed:]
                        if any(m.get("role") == "user" for m in cand_delta):
                            decision.kind = "disk_resume"
                            resume_ckpt = disk_ckpt
                            resume_delta = cand_delta
                            if disk_durable:
                                logger.info("acp-mcp disk_resume: matched via verified durable prefix hash")
            if decision.kind == "continue" and tools_fp != self.tools_fp:
                decision.kind, why = "replay", "tool list changed"  # fixed per session
            elif decision.kind == "continue" and f"{model or ''}|{thinking or ''}" != self.model:
                # Issue #180: the official server records mid-session model/thinking selections and
                # rebuilds its agent at the start of the next turn with the persisted trajectory
                # (verified live on agy_acp_server 1.5.2), so attempt the switch in place;
                # _switch_in_place degrades to the replay path on any RPC failure. A tools_fp
                # change above stays an unconditional replay.
                decision.kind, why = "switch", "model or thinking level changed"
            if decision.kind == "resume_held" and self.session is not None and not self.handed and self.view.live:
                # The held calls were already answered and that step is still running: this is a duplicate of the
                # request being served. Never retire the live step for it (that would fail the original request):
                # a pool caller (``only=``) moves it to another branch, a direct caller gets an error.
                if only is not None:
                    return {"declined": "duplicate", "why": "held calls already answered; step still running"}
                raise ProviderError("duplicate tool-result request while the step it answers is still running")
            if decision.kind == "resume_held" and (self.session is None or not self.handed):
                decision.kind = "replay"  # no session, or the held calls were already answered
            if decision.pruned_compatible and decision.kind in ("continue", "resume_held", "supersede"):
                logger.info(
                    "acp-mcp: reconciled %d verified pruned/evicted/deduped prefix row(s) on %s",
                    decision.pruned_compatible,
                    decision.kind,
                )
            if (
                self.view.live
                and not self.stateless
                and decision.kind not in ("guest", "resume_held")
                and get_auxiliary_call_task()
            ):
                # Issue #287: concurrent auxiliary calls (e.g. parallel
                # vision_analyze) share one auxiliary:<task> slot. Route the
                # overlapping call through a stateless guest instead of retiring
                # the live generation so sequential calls keep warm-slot reuse
                # and tool-result continuations (resume_held) stay on the owner.
                decision.kind, why = "guest", "concurrent auxiliary call"
            if (
                decision.kind == "resume_held"
                and (
                    any(images(result) for result in decision.tool_results.values())
                    or any(images(m.get("content")) for m in decision.steer_messages or ())
                )
                and not (
                    bool(getattr(getattr(self.session, "conn", None), "supports_images", False))
                    and (
                        self._step_detached
                        or (self._warm_tool_image_prompt_enabled() and self.prompt_thread is not None)
                    )
                )
            ):
                # Issue #304: agy 1.6.4 offloads MCP ImageContent above ~10 KB to
                # disk, so a held answer carrying inline images would reach the
                # model as a text placeholder. Replay instead: the image rides
                # ACP session/prompt as a native block. Text-only turns keep
                # the fast resume_held path. When a long call was already detached
                # (issue #312) or opt-in warm_tool_image_prompt is enabled (issue
                # #311 Stage 2) on an image-capable connection, the warm follow-up
                # session/prompt delivers those images as native blocks directly.
                # _retire() clears self.handed on the replay branch below.
                decision.kind, why = "replay", "tool-result image replay"
            if decision.kind == "replay" and self.view.consumed and not why:
                why = ("session retired (" + self.retire_reason + ")" if self.view.retired
                       else "history prefix drifted; replay required" if self.view.prefix_drifted
                       else explain_mismatch(messages, list(self.view.seen)))
            if only is not None and decision.kind not in only:
                return {"declined": decision.kind, "why": why}
            self.last_used = time.monotonic()
            logger.info("acp-mcp turn: %s%s", decision.kind, f" ({why})" if why else "")
            if decision.kind == "guest":
                return {"guest": True}
            # Clear any persisted idle checkpoint once a new turn goes in flight so a mid-turn
            # crash can never resume a half-written trajectory; a fresh checkpoint is persisted
            # only when the turn finishes cleanly at end_turn.
            if self._ckpt_persisted or disk_ckpt is not None:
                invalidate_ckpt = True
                self._ckpt_persisted = False
            self.owner_token = token
            if decision.kind == "resume_held":
                self.view = replace(
                    self.view,
                    prefix_drifted=self.view.prefix_drifted or decision.prefix_drifted,
                )
                gen = self.gen
                # Atomically rebind usage attribution and snapshot pre-rebind frames
                # under session._usage_lock so reader admission and handoff never
                # misattribute or reorder session.updates chunks (issue #124).
                prev = self.session
                if prev is not None:
                    _, pending_usage = self._rebind_session_usage(
                        prev,
                        req_session_id,
                        getattr(prev, "effective_model", None) or req_model or "antigravity-acp",
                    )
                self._turn_session_id = req_session_id
                self._turn_model = req_model
                if self.server is not None:
                    self.server.clear_completed(preserve_parked=True)
                steer_msgs = list(getattr(decision, "steer_messages", None) or ())
                if steer_msgs:
                    logger.info(
                        "acp-mcp: absorbing %d out-of-band /steer message(s) into held tool result",
                        len(steer_msgs),
                    )
                last_idx = len(self.handed) - 1
                detached = self._step_detached
                detached_items: list[tuple[str, str, list[tuple[str, str]]]] = []
                if detached:
                    self._detached_guard = {(c.name, canonical_args(c.arguments)) for c in self.handed}
                    if self._held_tool_outputs:
                        detached_items.extend(self._held_tool_outputs)
                        self._held_tool_outputs = []
                        self._held_call_sigs = set()
                        self._held_outputs_due = 0.0
                hold_long_text = (
                    not detached
                    and self._warm_tool_text_prompt_enabled()
                    and self.prompt_thread is not None
                )
                hold_images = (
                    not detached
                    and self._warm_tool_image_prompt_enabled()
                    and self.prompt_thread is not None
                    and bool(getattr(getattr(self.session, "conn", None), "supports_images", False))
                )
                for idx, call in enumerate(self.handed):
                    answer_text, answer_images = tool_answer(
                        decision.tool_results.get(call.id, ""), self._seen_sys_msgs
                    )
                    if idx == last_idx and steer_msgs:
                        extra_texts: list[str] = []
                        extra_images: list[tuple[str, str]] = list(answer_images or ())
                        for sm in steer_msgs:
                            st = dedupe_system_messages(_text(sm.get("content")), self._seen_sys_msgs).strip()
                            if st:
                                extra_texts.append(st)
                            extra_images.extend(images(sm.get("content")))
                        if extra_texts:
                            joined = "\n\n".join(extra_texts)
                            answer_text = f"{answer_text}\n\n{joined}" if answer_text else joined
                        answer_images = extra_images
                    if detached:
                        # Issue #312: the MCP HTTP request was already detached and closed;
                        # deliver text + native image blocks via a warm follow-up session/prompt
                        # in finish() outside self.lock (_start_prompt prices them there).
                        detached_items.append(
                            (_detached_call_label(call), answer_text or "", list(answer_images or ()))
                        )
                        continue
                    answer_text = answer_text or ""
                    answer_images = list(answer_images or ())
                    text_bytes = _utf8_bytes(answer_text)
                    defer_text = hold_long_text and text_bytes > TOOL_TEXT_INLINE_BYTES
                    defer_images = hold_images and bool(answer_images)
                    if defer_images and not defer_text and answer_text and text_bytes + 256 > TOOL_TEXT_INLINE_BYTES:
                        # Appending the image pointer stub would push a near-10 KB text reply over the
                        # unified CLI's 10,240-byte MCP truncation cap; defer both together cleanly.
                        defer_text = True
                    if defer_text or defer_images:
                        # Issue #311 (Stage 1 >10 KB text, Stage 2 inline images): answer the parked MCP
                        # call with a compact pointer stub so sequential sibling calls in this step can
                        # finish; _await() delivers the deferred text/images via warm session/prompt.
                        self._held_tool_outputs.append(
                            (
                                _detached_call_label(call),
                                answer_text if defer_text else "",
                                answer_images if defer_images else [],
                            )
                        )
                        self._held_call_sigs.add((call.name, canonical_args(call.arguments)))
                        stub = _tool_held_stub(
                            text_bytes=text_bytes if defer_text else 0,
                            image_count=len(answer_images) if defer_images else 0,
                        )
                        answer_text = (
                            stub
                            if defer_text
                            else (f"{answer_text}\n\n{stub}" if answer_text else stub)
                        )
                        if defer_images:
                            answer_images = []
                    # The inline MCP reply enters the server context here; _start_prompt is not
                    # called on this branch, so inline text/images are priced here while deferred
                    # text/images are priced when _start_prompt delivers the warm follow-up prompt.
                    self._sent_est += (
                        estimate_tokens(answer_text)
                        + image_estimate_tokens(len(answer_images))
                    )
                    call.answer(answer_text, answer_images)
                self.handed = []
                if detached:
                    self._step_detached = False
                    self._detached_cancelling = True
                    need_detached_prompt = True
                    detached_handoff = {
                        "session": self.session,
                        "prev_thread": self.prompt_thread,
                        "items": detached_items,
                    }
                elif self._held_tool_outputs:
                    self._held_outputs_due = time.monotonic() + self._tool_text_settle
                self.last_activity = time.monotonic()
                self.text, self.reasoning = [], []
                self.occupancy, self.frame_usage, self._occupancy_anchor = None, None, None
                self._turn_prompt_usage = None
            elif decision.kind == "continue":
                gen = self.gen
                self._turn_session_id = req_session_id
                self._turn_model = req_model
                if self.session is not None:
                    _, pending_usage = self._rebind_session_usage(
                        self.session,
                        req_session_id,
                        getattr(self.session, "effective_model", None) or req_model or "antigravity-acp",
                    )
                self.nudged = False
                self.guard, self.guard_refusals, self._detached_guard = set(), 0, set()
                self._turn_tool_activity = False  # issue #201: a new user turn measures tool activity from scratch
                self.view = _inflight_view(messages)
                self._start_prompt(gen, render_delta(decision.delta, self.images, self._seen_sys_msgs))
            elif decision.kind == "switch":
                # Issue #180: the switch RPC runs in finish(), OUTSIDE self.lock (the lock contract
                # forbids blocking cancel on I/O); begin() only claims the turn state the continue
                # branch would, minus the prompt start.
                gen = self.gen
                self._turn_session_id = req_session_id
                self._turn_model = req_model
                self.nudged = False
                self.guard, self.guard_refusals, self._detached_guard = set(), 0, set()
                self._turn_tool_activity = False  # issue #201: switch derives from a new user delta
                self.view = _inflight_view(messages)  # busy semantics match the continue branch
                need_switch = True
                switch_delta = decision.delta
            elif decision.kind == "disk_resume":
                gen = self.gen
                self._turn_session_id = req_session_id
                self._turn_model = req_model
                self.nudged = False
                self.guard, self.guard_refusals, self._detached_guard = set(), 0, set()
                self._turn_tool_activity = False  # issue #201: resumed messages start a fresh turn measure
                self.view = _inflight_view(messages)  # live while resuming: concurrent /btw is a guest
                need_resume = True
            else:  # supersede / replay
                pending_usage = self._retire("superseded" if decision.kind == "supersede" else "replay")
                gen = self.gen
                self._turn_session_id = req_session_id
                self._turn_model = req_model
                self.nudged = False
                self._turn_tool_activity = False  # issue #201: a supersede/replay is a new turn measure
                self.view = _inflight_view(messages)  # live while opening: a concurrent /btw is a guest (F2)
                need_open = True
        # Durable usage/checkpoint writes run OUTSIDE self.lock (never file I/O under the
        # conversation lock; the lock contract forbids blocking cancel on I/O).
        self._flush_usage(pending_usage)
        if invalidate_ckpt:
            self._clear_disk_checkpoint_unlocked()
        return {"gen": gen, "need_open": need_open, "need_switch": need_switch, "need_resume": need_resume,
                "need_detached_prompt": need_detached_prompt, "detached_handoff": detached_handoff,
                "switch_delta": switch_delta, "resume_delta": resume_delta, "resume_ckpt": resume_ckpt,
                "messages": messages, "tools": tools, "model": model,
                "tools_fp": tools_fp, "token": token, "thinking": thinking}

    def finish(self, h: dict, on_open: Callable[[], None] | None = None) -> dict:
        """Open the session (or attempt disk-resume / in-place switch / detached follow-up) if ``begin`` asked for
        it, then wait for the step result. ``on_open`` runs once the open/resume/switch attempt is over (success or
        failure); the gateway uses it to release its child-cap slot."""
        gen = h["gen"]
        try:
            if h.get("need_resume"):
                self._resume_or_replay(h)
            elif h["need_open"]:
                self._open_interruptibly(gen, h["messages"], h["tools"], h["model"], h["tools_fp"], h["token"],
                                         h["thinking"])
            elif h.get("need_switch"):
                gen = self._switch_in_place(h)
            elif h.get("need_detached_prompt"):
                gen = self._deliver_detached_prompt(h)
        finally:
            if on_open is not None:
                on_open()
        return self._await(h["messages"], gen, h["token"], request=h)

    def _deliver_detached_prompt(self, h: dict) -> int:
        """Issue #312: deliver completed results of a detached long call via a warm ``session/prompt``.

        Runs OUTSIDE ``self.lock`` while waiting for the cancelled prompt thread to settle, honoring
        user cancellation (``CancelledByUser``) promptly. If the cancelled prompt does not settle or
        the ACP connection died, fails closed to ``_retire("detach-failed")`` + full cold replay.
        """
        gen = h["gen"]
        token: threading.Event = h["token"]
        handoff = h.get("detached_handoff") or {}
        prev_session: AcpSession | None = handoff.get("session")
        prev_thread: threading.Thread | None = handoff.get("prev_thread")
        items: list[tuple[str, str, list[tuple[str, str]]]] = list(handoff.get("items") or ())

        if prev_thread is not None and prev_thread.is_alive():
            deadline = time.monotonic() + self._detach_cancel_wait
            while prev_thread.is_alive():
                if token.is_set():
                    raise self._fail(gen, "cancelled", CancelledByUser("request cancelled"))
                if self.gen != gen or self.closed:
                    return gen
                rem = deadline - time.monotonic()
                if rem <= 0:
                    break
                prev_thread.join(timeout=min(0.1, rem))

        if token.is_set():
            raise self._fail(gen, "cancelled", CancelledByUser("request cancelled"))

        pending_usage: list[tuple[dict[str, Any], str, str, str, int]] = []
        fallback_gen: int | None = None
        with self.lock:
            if self.closed or self.gen != gen or self.session is not prev_session or prev_session is None:
                return gen
            thread_stuck = prev_thread is not None and prev_thread.is_alive()
            conn_dead = bool(
                getattr(prev_session.conn, "closed", False) or getattr(prev_session.conn, "exited", False)
            )
            if not thread_stuck and not conn_dead:
                # Discard any stray chunks or partial usage_update frames emitted by the cancelled prompt
                # before cancel settled so they cannot taint the next turn's usage_contract hop chain.
                while True:
                    try:
                        prev_session.updates.get_nowait()
                    except queue.Empty:
                        break
                # Discard any stale end/error events queued for the cancelled prompt before _prompt_seq bumped.
                kept_events: list[tuple[int, str, Any]] = []
                while True:
                    try:
                        ev = self.events.get_nowait()
                    except queue.Empty:
                        break
                    if ev[0] == gen and ev[1] in ("end", "error"):
                        continue
                    kept_events.append(ev)
                for ev in kept_events:
                    self.events.put(ev)
                _, pending_usage = self._rebind_session_usage(
                    prev_session,
                    self._turn_session_id,
                    getattr(prev_session, "effective_model", None) or self._turn_model or "antigravity-acp",
                )
                self._detached_cancelling = False
                prompts = _render_detached_prompts(items, self.images, self.fence)
                self._pending_prompts = prompts[1:]
                # Goes through _start_prompt() so _hop_wm/_hop_seg_base/_hop_dirty/_last_hop_ratio reset
                # cleanly while PermissionGate and _turn_tool_activity remain intact.
                self._start_prompt(gen, prompts[0])
                logger.info(
                    "acp-mcp: delivered %d detached tool result(s) (%d image(s)) via %d warm session/prompt(s)",
                    len(items),
                    sum(len(imgs) for _, _, imgs in items),
                    len(prompts),
                )
            else:
                logger.warning(
                    "acp-mcp: warm detached handoff degraded (thread_stuck=%s conn_dead=%s); replaying instead",
                    thread_stuck,
                    conn_dead,
                )
                pending_usage = self._retire("detach-failed")
                fallback_gen = self.gen
                self.nudged = False
                self._turn_tool_activity = False
                self.view = _inflight_view(h["messages"])
        self._flush_usage(pending_usage)
        if fallback_gen is not None:
            self._open_interruptibly(
                fallback_gen,
                h["messages"],
                h["tools"],
                h["model"],
                h["tools_fp"],
                h["token"],
                h["thinking"],
            )
            return fallback_gen
        return gen

    def _deliver_held_tool_outputs(self, gen: int, h: dict, *, cancel: bool) -> int:
        """Issue #311 Stage 1: deliver held >10 KB MCP tool outputs via a warm ``session/prompt``.

        Runs on the request thread outside ``self.lock`` after the sibling settle window expires
        (``cancel=True``) or after a fast post-stub ``end`` (``cancel=False``). If cancel does not
        settle within ``_detach_cancel_wait`` or the connection died, fails closed to
        ``_retire("warm_tool_text_handoff_failed")`` + full cold replay without leaking any partial
        post-stub reply.
        """
        token: threading.Event = h["token"]
        with self.lock:
            if self.closed or self.gen != gen or self.session is None or not self._held_tool_outputs:
                return gen
            session, prev_thread = self.session, self.prompt_thread
            self._held_handoff_cancelling = True
            self._held_outputs_due = 0.0
            self._prompt_seq += 1

        def drain_events() -> bool:
            """Discard stale prompt events/calls; return True when a terminal event must be handled instead."""
            keep: list[tuple[int, str, Any]] = []
            while True:
                try:
                    ev = self.events.get_nowait()
                except queue.Empty:
                    break
                if ev[0] == gen and ev[1] == "call":
                    ev[2].abandon(HELD_HANDOFF_BUSY_TEXT, drop_connection=True)
                elif ev[0] == gen and ev[1] in ("end", "error"):
                    continue
                elif ev[0] == gen:
                    keep.append(ev)
                else:
                    keep.append(ev)
            for ev in keep:
                self.events.put(ev)
            return any(ev[0] == gen for ev in keep)

        if cancel and prev_thread is not None and prev_thread.is_alive():
            try:
                session.cancel()
            except (AcpError, OSError):
                pass
        if prev_thread is not None and prev_thread.is_alive():
            deadline = time.monotonic() + self._detach_cancel_wait
            while prev_thread.is_alive():
                if token.is_set():
                    raise self._fail(gen, "cancelled", CancelledByUser("request cancelled"))
                if self.gen != gen or self.closed:
                    return gen
                rem = deadline - time.monotonic()
                if rem <= 0:
                    break
                prev_thread.join(timeout=min(0.1, rem))
        if token.is_set():
            raise self._fail(gen, "cancelled", CancelledByUser("request cancelled"))
        if drain_events():
            return gen  # e.g. native tool (#81) or guard-loop: _await handles it fail-closed

        pending_usage: list[tuple[dict[str, Any], str, str, str, int]] = []
        fallback_gen: int | None = None
        with self.lock:
            if self.closed or self.gen != gen or self.session is not session or not self._held_tool_outputs:
                return gen
            thread_stuck = prev_thread is not None and prev_thread.is_alive()
            conn_dead = bool(
                getattr(session.conn, "closed", False) or getattr(session.conn, "exited", False)
            )
            if not thread_stuck and not conn_dead:
                # Discard stray post-stub chunks and partial usage_update frames before starting fresh prompt.
                while True:
                    try:
                        session.updates.get_nowait()
                    except queue.Empty:
                        break
                _, pending_usage = self._rebind_session_usage(
                    session,
                    self._turn_session_id,
                    getattr(session, "effective_model", None) or self._turn_model or "antigravity-acp",
                )
                held = self._held_tool_outputs
                self._held_tool_outputs = []
                self._held_call_sigs = set()
                self._held_handoff_cancelling = False
                self._held_outputs_due = 0.0
                prompts = _render_held_prompts(held, self.images, self.fence)
                self._pending_prompts = prompts[1:]
                # Goes through _start_prompt() so _hop_wm/_hop_seg_base/_hop_dirty/_last_hop_ratio reset
                # cleanly while PermissionGate and _turn_tool_activity remain intact.
                self._start_prompt(gen, prompts[0])
                logger.info(
                    "acp-mcp: delivered %d held tool output(s) (%d bytes text, %d image(s)) via %d warm session/prompt(s)",
                    len(held),
                    sum(_utf8_bytes(text) for _, text, _ in held),
                    sum(len(imgs_item) for _, _, imgs_item in held),
                    len(prompts),
                )
            else:
                has_held_images = any(imgs_item for _, _, imgs_item in self._held_tool_outputs)
                logger.warning(
                    "acp-mcp: warm held-output handoff degraded (thread_stuck=%s conn_dead=%s images=%s); replaying instead",
                    thread_stuck,
                    conn_dead,
                    has_held_images,
                )
                pending_usage = self._retire(
                    "warm_tool_image_handoff_failed" if has_held_images else "warm_tool_text_handoff_failed"
                )
                fallback_gen = self.gen
                self.nudged = False
                self._turn_tool_activity = False
                self.view = _inflight_view(h["messages"])
        self._flush_usage(pending_usage)
        if fallback_gen is not None:
            self._open_interruptibly(
                fallback_gen,
                h["messages"],
                h["tools"],
                h["model"],
                h["tools_fp"],
                h["token"],
                h["thinking"],
            )
            return fallback_gen
        return gen

    def _switch_in_place(self, h: dict) -> int:
        """Issue #180: attempt the mid-session model/thinking switch OUTSIDE self.lock.

        The official server (verified live on agy_acp_server 1.5.2) validates the selection
        against the session's offered surface, records it, persists it to the session sidecar,
        and rebuilds its agent at the start of the next turn with the persisted trajectory —
        so a successful switch continues on the same session without a replay. Any RPC failure
        (or state movement during the RPC) degrades to the fail-closed replay path. Returns the
        generation ``finish`` must await.
        """
        session: AcpSession | None = None
        with self.lock:
            if (not self.closed and self.gen == h["gen"] and self.session is not None
                    and not h["token"].is_set()):
                session = self.session
        picked: str | None = None
        if session is not None and ((h["model"] or "").strip() or (h["thinking"] or "").strip()):
            # A switch that expresses nothing (no model, no thinking level) has no wire-observable
            # target; the replay yields creation-time semantics (server defaults) instead.
            try:
                picked = switch_model(session.conn, session, h["model"] or "", h["thinking"])
            except Exception as exc:  # noqa: BLE001 - any RPC failure degrades to replay
                logger.warning("acp-mcp: in-place switch to %s|%s failed (%s: %s); replaying instead",
                               h["model"] or "-", h["thinking"] or "-", type(exc).__name__, exc)
        if picked is not None and session is not None:
            pending_usage: list[tuple[dict[str, Any], str, str, str, int]] = []
            with self.lock:
                if (self.gen == h["gen"] and self.session is session and not self.closed
                        and not h["token"].is_set()):
                    session.effective_model = picked
                    self.model = f"{h['model'] or ''}|{h['thinking'] or ''}"
                    _, pending_usage = self._rebind_session_usage(
                        session, self._turn_session_id,
                        picked or self._turn_model or "antigravity-acp",
                    )
                    self._start_prompt(self.gen,
                                       render_delta(h["switch_delta"], self.images, self._seen_sys_msgs))
            self._flush_usage(pending_usage)
            return h["gen"]
        # The switch is no longer possible (state moved on) or the RPC failed: fail closed into
        # the existing replay path. A moved state leaves the new owner untouched; _await then
        # surfaces the cancel/supersede.
        pending_usage = []
        gen = h["gen"]
        with self.lock:
            if not self.closed and not h["token"].is_set() and self.gen == h["gen"]:
                pending_usage = self._retire("replay")
                gen = self.gen
        self._flush_usage(pending_usage)
        if gen != h["gen"]:
            self._open_interruptibly(gen, h["messages"], h["tools"], h["model"], h["tools_fp"], h["token"],
                                     h["thinking"])
        return gen

    def _open_interruptibly(self, gen: int, messages: list[dict[str, Any]], tools: list[dict[str, Any]] | None,
                            model: str | None, tools_fp: str, token: threading.Event,
                            thinking: str | None = None) -> None:
        """Spawn/initialize/session-new can take tens of seconds: run them off-thread so cancel() returns within
        a poll interval (F1). A late-finishing open sees the generation moved on and cleans itself up."""
        done: dict[str, BaseException | None] = {}

        def opener() -> None:
            try:
                self._open_and_prompt(gen, messages, tools, model, tools_fp, token, thinking)
                done["error"] = None
            except BaseException as exc:  # noqa: BLE001 - re-raised on the create thread
                done["error"] = exc

        ctx = contextvars.copy_context()
        th = threading.Thread(target=lambda: ctx.run(opener), name=f"acp-open-{gen}", daemon=True)
        th.start()
        while th.is_alive():
            th.join(0.2)
            if token.is_set():
                raise self._fail(gen, "cancelled", CancelledByUser("request cancelled"))
            if self.gen != gen and th.is_alive():
                raise ProviderError("superseded by a newer request")
        if token.is_set():
            raise self._fail(gen, "cancelled", CancelledByUser("request cancelled"))
        error = done.get("error")
        if error is not None:
            if isinstance(error, _OpenFailure):
                # #255: the worker has detached/closed the failed connection without retiring gen.
                # Finish the generation/usage transition here, after the worker has exited.
                raise self._fail(gen, error.reason, error.exc) from None
            retired_usage: list[tuple[dict[str, Any], str, str, str, int]] = []
            with self.lock:
                if self.gen == gen:
                    retired_usage = self._retire("open-failed")  # not live any more: reapable, no phantom guest window
            self._flush_usage(retired_usage)
            if isinstance(error, ProviderError):
                raise error
            raise ProviderError(f"could not open an Antigravity session: {type(error).__name__}: {error}") from None

    def _resume_or_replay(self, h: dict) -> None:
        """Attempt interruptible off-thread ``session/resume`` from a disk checkpoint; fail closed into replay."""
        gen = h["gen"]
        token: threading.Event = h["token"]
        ckpt = h["resume_ckpt"]
        done: dict[str, Any] = {}

        def resumer() -> None:
            try:
                done["fallback_reason"] = self._resume_and_prompt(
                    gen,
                    ckpt,
                    h["resume_delta"],
                    h["messages"],
                    h["tools"],
                    h["model"],
                    h["tools_fp"],
                    token,
                    h["thinking"],
                )
                done["error"] = None
            except BaseException as exc:  # noqa: BLE001 - re-raised on the create thread
                done["error"] = exc

        ctx = contextvars.copy_context()
        th = threading.Thread(target=lambda: ctx.run(resumer), name=f"acp-resume-{gen}", daemon=True)
        th.start()
        while th.is_alive():
            th.join(0.2)
            if token.is_set():
                raise self._fail(gen, "cancelled", CancelledByUser("request cancelled"))
            if self.gen != gen and th.is_alive():
                raise ProviderError("superseded by a newer request")
        if token.is_set():
            raise self._fail(gen, "cancelled", CancelledByUser("request cancelled"))
        error = done.get("error")
        if error is not None:
            if isinstance(error, _OpenFailure):
                # #255: same handoff as the open path — the worker cleaned the connection, this thread fails.
                raise self._fail(gen, error.reason, error.exc) from None
            retired_usage: list[tuple[dict[str, Any], str, str, str, int]] = []
            with self.lock:
                if self.gen == gen:
                    retired_usage = self._retire("resume-failed")
            self._flush_usage(retired_usage)
            self._clear_disk_checkpoint_unlocked()
            if isinstance(error, ProviderError):
                raise error
            raise ProviderError(f"could not resume an Antigravity session: {type(error).__name__}: {error}") from None
        fallback_reason = done.get("fallback_reason")
        if fallback_reason:
            logger.warning("acp-mcp: disk-resume failed (%s); falling back to cold-start replay", fallback_reason)
            self._clear_disk_checkpoint_unlocked()
            self._open_interruptibly(
                gen, h["messages"], h["tools"], h["model"], h["tools_fp"], token, h["thinking"]
            )

    def _resume_and_prompt(
        self,
        gen: int,
        ckpt: Mapping[str, Any],
        resume_delta: list[dict[str, Any]],
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None,
        model: str | None,
        tools_fp: str,
        token: threading.Event,
        thinking: str | None = None,
    ) -> str | None:
        """Resume a persisted ACP session outside ``self.lock``, returning a fallback reason string on soft failure."""
        resume_exc: Exception | None = None
        session: AcpSession | None = None
        server: ParkedMcpServer | None = None
        conn: AcpConnection | None = None
        model_key = f"{model or ''}|{thinking or ''}"
        model_changed = model_key != str(ckpt.get("model") or "")
        with _acp_open_guard():
            with self.lock:
                cancelled = token.is_set() or self.closed
                superseded = self.gen != gen
            if cancelled:
                raise CancelledByUser("request cancelled while waiting for ACP open lock")
            if superseded:
                raise ProviderError("superseded while waiting for ACP open lock")
            conn = self._connection(model)
            if not conn.supports_session_resume:
                return "ACP server does not advertise sessionCapabilities.resume"
            saved_server_name = ckpt.get("mcp_server_name")
            server_name = (
                saved_server_name
                if is_valid_mcp_server_name(saved_server_name)
                else (_stable_mcp_server_name(self.key) if self.key and not self.stateless else None)
            )
            server = ParkedMcpServer(
                mcp_tools(tools),
                lambda call: self._on_call(gen, call),
                deadline=self.call_deadline,
                on_deadline=lambda call: self._on_deadline(gen, call),
                server_name=server_name,
            ).start()
            gate = PermissionGate(
                server.server_name,
                server.tool_names,
                on_foreign_tool_call=lambda _u: self.events.put((gen, "foreign", None)),
                on_our_tool_completed=server.mark_completed,
                schema_read_root_provider=lambda: getattr(conn, "child_home", None),
            )
            try:
                session = resume_session(
                    conn,
                    session_id=str(ckpt["session_id"]),
                    mcp_server=server.acp_mcp_server_config(),
                    gate=gate,
                    model=model,
                    thinking=thinking,
                    switch_model_if_needed=model_changed,
                    previous_effective_model=str(ckpt.get("effective_model") or ""),
                )
            except Exception as exc:  # noqa: BLE001 - provider failures surface; resume failures degrade to replay
                resume_exc = exc
        if resume_exc is not None:
            exc = resume_exc
            with self.lock:
                if self.conn is conn:
                    self._conn_sessions += 1
            if server is not None:
                server.close()
            failure = _provider_failure_class(exc)
            if failure in ("model-unsupported", "quota", "auth", "replay-suppressed"):
                self._drop_failed_connection(conn)
            if failure == "model-unsupported":
                raise _OpenFailure(
                    "model-unsupported",
                    ModelUnsupported(f"Antigravity ACP model unsupported: {exc}"),
                ) from None
            if failure == "quota":
                raise _OpenFailure(
                    "rate-limit",
                    RateLimited(f"Antigravity ACP request failed: {type(exc).__name__}: {exc}"),
                ) from None
            if failure in ("auth", "replay-suppressed"):
                raise _OpenFailure(
                    failure,
                    ProviderError(f"Antigravity ACP request failed: {type(exc).__name__}: {exc}"),
                ) from None
            return f"{type(exc).__name__}: {exc}"
        assert session is not None and server is not None
        abort: BaseException | None = None
        with self.lock:
            if self.conn is conn:
                self._conn_sessions += 1
            if self.gen != gen or token.is_set() or self.closed:
                abort = (
                    CancelledByUser("request cancelled")
                    if token.is_set()
                    else ProviderError("superseded by a newer request")
                )
            else:
                self.server, self.session = server, session
                self._rebind_session_usage(
                    session,
                    self._turn_session_id,
                    getattr(session, "effective_model", None) or self._turn_model or "antigravity-acp",
                )
                self.tools_fp, self.model = tools_fp, model_key
                self.fence = str(ckpt.get("fence") or self.fence)
                self._sent_est = int(ckpt.get("sent_est") or 0)
                self._gen_output_est = int(ckpt.get("gen_output_est") or 0)
                self.images = _Images(start_number=int(ckpt.get("image_count") or 0))
                self._seen_sys_msgs = set(ckpt.get("seen_sys_msgs") or ())
                self.guard, self.guard_refusals, self._detached_guard = set(), 0, set()
                self.view = _inflight_view(messages)
                age_s = max(0.0, time.time() - float(ckpt.get("updated_at") or time.time()))
                logger.info(
                    "acp-mcp disk-resume: status=ok session=%s native_sid=%s age_s=%.0f sent_est=%d",
                    self._turn_session_id or "-",
                    session.session_id[:12],
                    age_s,
                    self._sent_est,
                )
                self._start_prompt(gen, render_delta(resume_delta, self.images, self._seen_sys_msgs))
        if abort is not None:
            server.retire()
            server.close()
            session.close()
            raise abort
        if self._standby is not None and not self.stateless and tools:
            req_model = _mux_model_env_value(model) if self._spawn_accepts_model else ""
            self._standby.schedule_refill(
                tools=tools,
                tools_fp=tools_fp,
                model=model,
                thinking=thinking,
                req_model=req_model,
                env_scope=self._resume_scope,
                call_deadline=self.call_deadline,
            )
        return None

    def cancel(self, token: threading.Event | None = None) -> None:
        """Hermes interrupt (request-scoped facade ``cancel()``).

        User stop is TERMINAL for the conversation: the warm agy child is reaped,
        never kept. The vendor's compute stop after ``session/cancel`` is not
        observable here, and Core's request-slot worker may exit before a daemon
        retiree could signal the tree — so the interrupt path itself closes the
        connection (bounded grace for an in-flight ``session/cancel`` flush, then
        owned-tree terminate, kill, and reap). Warm reuse across turns stays for
        supersede/deadline/replay.
        """
        if token is not None:
            token.set()
        conn, cwd, owns_cwd, prompt_thread = None, None, False, None
        retired_session: AcpSession | None = None
        retired_usage: list[tuple[dict[str, Any], str, str, str, int]] = []
        had_owner = False
        with self.lock:
            if token is None or self.owner_token is token:
                had_owner = True
                self._ckpt_persisted = False
                prompt_thread = self.prompt_thread
                retired_session = self.session
                retired_usage = self._retire("cancelled")
                self.closed = True
                conn, self.conn, self._conn_sessions = self.conn, None, 0
                cwd, owns_cwd = self.cwd, self._owns_cwd
        try:
            if conn is not None:
                if prompt_thread is not None and prompt_thread is not threading.current_thread() and not conn.exited:
                    prompt_thread.join(timeout=0.5)
                conn.close()
        finally:
            if retired_session is not None:
                _, post_close_usage = self._drain_session_usage(retired_session, seal=True)
                retired_usage.extend(post_close_usage)
            self._flush_usage(retired_usage)
            if had_owner:
                self._clear_disk_checkpoint_unlocked()
            if owns_cwd and cwd is not None:
                shutil.rmtree(cwd, ignore_errors=True)

    def close(self) -> None:
        with self.lock:
            was_clean_idle = (
                self.session is not None
                and not self.view.live
                and not self.view.retired
                and not self.handed
            )
            if not was_clean_idle:
                self._ckpt_persisted = False
            self.closed = True
            retired_session = self.session
            retired_usage = self._retire("close")
            conn, self.conn, self._conn_sessions = self.conn, None, 0
        try:
            if conn is not None:
                conn.close()
        finally:
            if retired_session is not None:
                _, post_close_usage = self._drain_session_usage(retired_session, seal=True)
                retired_usage.extend(post_close_usage)
            self._flush_usage(retired_usage)
            if not was_clean_idle:
                self._clear_disk_checkpoint_unlocked()
            if self._owns_cwd:
                shutil.rmtree(self.cwd, ignore_errors=True)

    @property
    def step_deadline(self) -> float:
        if self._step_deadline_override is not None:
            return self._step_deadline_override
        return _plugin_config.resolve_float(
            "step_deadline_seconds", STEP_DEADLINE_ENV, STEP_DEADLINE_SECONDS, minimum=1.0
        )

    @step_deadline.setter
    def step_deadline(self, value: float | None) -> None:
        self._step_deadline_override = float(value) if value is not None else None

    @property
    def collect_window(self) -> float:
        if self._collect_window_override is not None:
            return self._collect_window_override
        return _plugin_config.collect_window_seconds(source_env=self._env_source)

    @collect_window.setter
    def collect_window(self, value: float | None) -> None:
        self._collect_window_override = (
            None
            if value is None
            else max(0.0, min(float(value), COLLECT_WINDOW_MAX_SECONDS))
        )

    @property
    def max_failovers(self) -> int:
        if self._max_failovers_override is not None:
            return self._max_failovers_override
        return default_max_failovers()

    @max_failovers.setter
    def max_failovers(self, value: int | None) -> None:
        self._max_failovers_override = None if value is None else max(0, min(int(value), 2))

    @property
    def live(self) -> bool:
        return self.view.live

    # ---- session lifecycle -----------------------------------------------------------------------------------

    def _max_sessions_per_conn(self) -> int:
        if self._max_sessions_per_conn_override is not None:
            return max(1, int(self._max_sessions_per_conn_override))
        return _plugin_config.resolve_int(
            "max_sessions_per_conn", MAX_SESSIONS_PER_CONN_ENV, MAX_SESSIONS_PER_CONN, minimum=1
        )

    def _connection(self, model: str | None = None) -> AcpConnection:
        req_model = _mux_model_env_value(model) if self._spawn_accepts_model else ""
        with self._spawn_lock:
            max_sessions = self._max_sessions_per_conn()
            with self.lock:
                conn = self.conn
                model_changed = self._spawn_accepts_model and req_model != self._conn_model
                opened = self._conn_sessions
                recycle = (conn is not None and not conn.exited and not model_changed
                           and opened >= max_sessions)
                if recycle:
                    self.conn = None
                    self._conn_sessions = 0
            if conn is not None and not conn.exited and not model_changed and not recycle:
                return conn
            if conn is not None:
                if recycle:
                    logger.info(
                        "acp-mcp: recycling warm agy child after %d session(s) (limit=%d)",
                        opened, max_sessions,
                    )
                with self.lock:
                    if self.conn is conn:
                        self.conn = None
                        self._conn_sessions = 0
                conn.close()
            # Issue #170: the dedicated cwd can be removed while no turn is running (a host
            # scratch pruner used to delete the entry and SIGTERM the child rooted in it).
            # Recreate it before spawning so the turn self-heals instead of failing every
            # retry on the stale path. A caller-provided cwd is never recreated or
            # redirected: only a directory this conversation created is ours to fix.
            if self._owns_cwd and self.cwd is not None and not os.path.isdir(self.cwd):
                missing = self.cwd
                fresh = _make_acp_cwd()
                with self.lock:
                    if self.closed:
                        shutil.rmtree(fresh, ignore_errors=True)
                        raise CancelledByUser("conversation closed while recreating its working directory")
                    self.cwd = fresh
                logger.warning("acp-mcp: working directory %s was removed externally; recreated it as %s",
                               missing, fresh)
            if self._spawn_accepts_model:
                conn = self._spawn(self.key, self.cwd, model=req_model or None)
            else:
                conn = self._spawn(self.key, self.cwd)
            with self.lock:
                if not self.closed:
                    self.conn = conn
                    self._conn_model = req_model
                    self._conn_sessions = 0
                    return conn
            conn.close()  # the conversation was closed while this child was spawning (e.g. a cancelled guest)
            raise CancelledByUser("conversation closed while starting Antigravity")

    def _open_and_prompt(self, gen: int, messages: list[dict[str, Any]], tools: list[dict[str, Any]] | None,
                         model: str | None, tools_fp: str, token: threading.Event,
                         thinking: str | None = None) -> None:
        """Open a fresh session for generation ``gen`` without holding self.lock, then install it."""
        open_exc: Exception | None = None
        session: AcpSession | None = None
        conn: AcpConnection | None = None
        server: ParkedMcpServer | None = None
        standby_entry: _StandbyEntry | None = None
        standby_hit = False
        req_model = _mux_model_env_value(model) if self._spawn_accepts_model else ""
        model_key = f"{model or ''}|{thinking or ''}"

        if self._standby is not None and not self.stateless and tools:
            with self.lock:
                can_claim = self.conn is None and not self.closed and not token.is_set() and self.gen == gen
            if can_claim:
                cand = self._standby.claim(
                    tools_fp=tools_fp,
                    model_key=model_key,
                    req_model=req_model,
                    env_scope=self._resume_scope,
                    cancel_token=token,
                )
                if cand is not None:
                    if token.is_set() or self.closed or self.gen != gen:
                        cand.close()
                        raise CancelledByUser("request cancelled while claiming standby ACP session")
                    standby_entry = cand
                    conn = cand.conn
                    server = cand.server
                    session = cand.session
                    standby_hit = True

        if not standby_hit:
            with _acp_open_guard():
                with self.lock:
                    cancelled = token.is_set() or self.closed
                    superseded = self.gen != gen
                if cancelled:
                    raise CancelledByUser("request cancelled while waiting for ACP open lock")
                if superseded:
                    raise ProviderError("superseded while waiting for ACP open lock")
                conn = self._connection(model)
                server_name = _stable_mcp_server_name(self.key) if self.key and not self.stateless else None
                server = ParkedMcpServer(
                    mcp_tools(tools),
                    lambda call: self._on_call(gen, call),
                    deadline=self.call_deadline,
                    on_deadline=lambda call: self._on_deadline(gen, call),
                    server_name=server_name,
                ).start()
                gate = PermissionGate(server.server_name, server.tool_names,
                                      on_foreign_tool_call=lambda _u: self.events.put((gen, "foreign", None)),
                                      on_our_tool_completed=server.mark_completed,
                                      schema_read_root_provider=lambda: getattr(conn, "child_home", None))
                try:
                    session = new_session(conn, mcp_server=server.acp_mcp_server_config(), gate=gate, model=model,
                                          thinking=thinking)
                except Exception as exc:
                    open_exc = exc
        if open_exc is not None:
            exc = open_exc
            with self.lock:
                if self.conn is conn:
                    self._conn_sessions += 1
            assert server is not None
            server.close()
            failure = _provider_failure_class(exc)
            if failure in ("model-unsupported", "quota", "auth", "replay-suppressed"):
                assert conn is not None
                self._drop_failed_connection(conn)
            if failure == "model-unsupported":
                raise _OpenFailure(
                    "model-unsupported",
                    ModelUnsupported(f"Antigravity ACP model unsupported: {exc}"),
                ) from None
            if failure == "quota":
                raise _OpenFailure(
                    "rate-limit",
                    RateLimited(f"Antigravity ACP request failed: {type(exc).__name__}: {exc}"),
                ) from None
            if failure in ("auth", "replay-suppressed"):
                raise _OpenFailure(
                    failure,
                    ProviderError(f"Antigravity ACP request failed: {type(exc).__name__}: {exc}"),
                ) from None
            raise open_exc
        assert session is not None and server is not None and conn is not None
        abort: BaseException | None = None
        old_owned_cwd: str | None = None
        with self.lock:
            if not standby_hit and self.conn is conn:
                self._conn_sessions += 1
            if self.gen != gen or token.is_set() or self.closed:  # cancelled or superseded while opening
                abort = CancelledByUser("request cancelled") if (token.is_set() or self.closed) else ProviderError(
                    "superseded by a newer request")
            else:
                if standby_entry is not None:
                    standby_entry.relay.bind(
                        on_call=lambda call: self._on_call(gen, call),
                        on_deadline=lambda call: self._on_deadline(gen, call),
                        on_foreign=lambda _u: self.events.put((gen, "foreign", None)),
                    )
                    if self._owns_cwd and self.cwd and self.cwd != standby_entry.cwd:
                        old_owned_cwd = self.cwd
                    self.cwd = standby_entry.cwd
                    self._owns_cwd = True
                    self.conn = conn
                    self._conn_model = standby_entry.req_model
                    self._conn_sessions = 1
                self.server, self.session = server, session
                self._rebind_session_usage(
                    session,
                    self._turn_session_id,
                    getattr(session, "effective_model", None) or self._turn_model or "antigravity-acp",
                )
                self.tools_fp, self.model = tools_fp, model_key
                self.guard, self.guard_refusals, self._detached_guard = trailing_tool_round(messages), 0, set()
                self.view = _inflight_view(messages)
                self.images = _Images()
                self._seen_sys_msgs = set()
                # Issue #217/#244: guidance rides the system band on every turn — sessions that
                # declare bridge tools get the bridge-only note; zero-tool turns (e.g. nested
                # image-analysis prompts, which declare nothing) get the no-tools note instead
                # of silence, steering native re-entry attempts before they reach the gate.
                prompts = render_replay_prompts(
                    messages, self.images, self.fence, self._seen_sys_msgs,
                    routing_note=BRIDGE_TOOL_ROUTING_NOTE if server.tool_names else NO_TOOLS_ROUTING_NOTE)
                self._pending_prompts = prompts[1:]
                logger.info(
                    "acp-mcp open: model=%s thinking=%s images=%d standby=%s",
                    model or "-",
                    thinking or "-",
                    sum(1 for part in prompts for b in part if b.get("type") == "image"),
                    "hit" if standby_hit else "cold",
                )
                self._start_prompt(gen, prompts[0])
        if old_owned_cwd is not None:
            shutil.rmtree(old_owned_cwd, ignore_errors=True)
        if abort is not None:
            if standby_entry is not None:
                standby_entry.close()
            else:
                server.retire()
                server.close()
                session.close()  # outside self.lock: session/close may wait on agy
            raise abort
        if self._standby is not None and not self.stateless and tools:
            self._standby.schedule_refill(
                tools=tools,
                tools_fp=tools_fp,
                model=model,
                thinking=thinking,
                req_model=req_model,
                env_scope=self._resume_scope,
                call_deadline=self.call_deadline,
            )

    def _start_prompt(self, gen: int, blocks: list[dict[str, Any]]) -> None:  # lock held
        session = self.session
        assert session is not None
        if self.server is not None:
            self.server.clear_completed()
        # Sent-context estimate for completion.usage (contract rule 1): text
        # blocks plus image blocks priced at Core's current per-image cost —
        # a valid anchor makes Core skip its own image-aware rough estimate,
        # so under-counting images here would suppress needed compaction.
        self._sent_est += sum(
            estimate_tokens(str(b.get("text") or "")) for b in blocks if isinstance(b, dict)
        )
        self._sent_est += image_estimate_tokens(
            sum(1 for b in blocks if isinstance(b, dict) and b.get("type") == "image")
        )
        # A later anchor replaces earlier folds, not output/refusals already charged
        # in this fold. Keep the fold baseline so those deltas can be retained once.
        self._gen_output_fold_base = self._gen_output_est
        self.text, self.reasoning = [], []
        self.occupancy, self.frame_usage, self._occupancy_anchor = None, None, None
        self._turn_prompt_usage = None
        # Issue #293: _meta.antigravity.turnUsage restarts at zero on every new
        # session/prompt (continue, in-place switch, replay part, nudge). Reset the
        # per-turn hop chain here; resume_held continues the same in-flight prompt
        # without calling _start_prompt(), so multi-hop deltas stay intact.
        # Clearing _last_hop_ratio also prevents a stale ratio from carrying over
        # across a zero-counter frame or an in-place model switch.
        self._hop_wm = None
        self._hop_seg_base = None
        self._hop_dirty = False
        self._last_hop_ratio = None
        self._held_tool_outputs = []
        self._held_call_sigs = set()
        self._held_outputs_due = 0.0
        self._held_handoff_cancelling = False
        self.last_activity = time.monotonic()
        self._prompt_seq += 1
        pseq = self._prompt_seq

        def worker() -> None:
            try:
                result = session.prompt(blocks, timeout=None)
            except Exception as exc:  # noqa: BLE001 - surfaced to the waiting create as a typed error
                with self.lock:
                    if self.gen != gen or self._prompt_seq != pseq:
                        return
                self.events.put((gen, "error", exc))
                return
            with self.lock:
                if self.gen != gen or self._prompt_seq != pseq:
                    return
            self.events.put((gen, "end", result))

        self.prompt_thread = threading.Thread(target=worker, name=f"acp-prompt-{gen}", daemon=True)
        self.prompt_thread.start()

    def _retire(self, reason: str) -> list[tuple[dict[str, Any], str, str, str, int]]:
        """Retire the current session without blocking (lock held). Always starts a new generation."""
        session, server, thread = self.session, self.server, self.prompt_thread
        self.session, self.server, self.prompt_thread = None, None, None
        self.gen += 1
        self._sent_est = self._gen_output_est = 0  # a fresh native session starts with empty server context
        self._gen_output_fold_base = 0
        # Issue #225: a fresh native session starts a fresh cumulative turnUsage series.
        self._hop_wm = None
        self._hop_seg_base = None
        self._hop_dirty = False
        # Issue #225 carry-forward: the carried ratio belongs to the retired series only.
        self._last_hop_ratio = None
        self.retire_reason = reason
        self.handed = []
        self._pending_prompts = []
        self._prompt_seq += 1
        self._step_detached = False
        self._detached_cancelling = False
        self._held_tool_outputs = []
        self._held_call_sigs = set()
        self._held_outputs_due = 0.0
        self._held_handoff_cancelling = False
        self.guard, self.guard_refusals, self._detached_guard = set(), 0, set()
        self.view = replace(self.view, live=False, handed_out=(), retired=True)
        if session is None:
            return []
        _, retired_usage = self._drain_session_usage(session)
        logger.info("acp-mcp: retiring session (%s)", reason)
        if server is not None:
            server.retire()
        try:
            session.cancel()
        except (AcpError, OSError):
            pass

        def release() -> None:  # M4: parked calls are released only after the prompt ended
            if thread is not None:
                thread.join(10.0)
            if server is not None:
                server.release_parked(reason, drop_connection=True)
                server.close()
            session.close()
            _, straggler_usage = self._drain_session_usage(session, seal=True)
            self._flush_usage(straggler_usage)

        threading.Thread(target=release, name="acp-retire", daemon=True).start()
        return retired_usage

    # ---- callbacks (connection reader / MCP HTTP threads) -----------------------------------------------------

    def _on_call(self, gen: int, call: ParkedCall) -> None:
        if gen != self.gen:
            call.answer("session retired", is_error=True)  # straggler from a retired session (M1)
            return
        refusal, guard_loop = "", False
        with self.lock:
            # Re-check generation under the lock (round-2 review P2):
            # _retire may have advanced gen and reset the counters
            # between the fast-path check and this acquisition — a stale
            # callback must not charge or increment the NEW session.
            if gen != self.gen:
                refusal = "session retired"
            elif self._detached_cancelling or self._step_detached:
                # Late call emitted by the prompt being cancelled during detach; never execute.
                refusal = DETACHED_BUSY_TEXT
            elif self._held_handoff_cancelling:
                # Post-stub call arriving while held-output cancel/handoff is underway; never execute.
                refusal = HELD_HANDOFF_BUSY_TEXT
            elif self._held_tool_outputs and (
                (call.name, canonical_args(call.arguments)) in self._held_call_sigs
                or bool(self.text or self.reasoning)
            ):
                # Issue #311: unmatched post-stub tool retry (exact repeat of an already-stubbed call,
                # or a new call emitted after post-stub generation began). Suppress immediately and
                # trigger warm follow-up delivery instead of surfacing it to Hermes.
                self._held_handoff_cancelling = True
                self._held_outputs_due = 0.0
                refusal = HELD_HANDOFF_BUSY_TEXT
            elif self._pending_prompts:
                # A priming part is in flight. Refuse BEFORE self.guard: a
                # guarded call issued twice during priming must not end the
                # replay via guard-loop. The server GENERATED this call and
                # will see the refusal text: charge both to the turn's output
                # estimate exactly like the guard refusal below.
                self._gen_output_est += (
                    estimate_tokens(str(call.name or ""))
                    + estimate_tokens(canonical_args(call.arguments))
                    + estimate_tokens(REPLAY_BUSY_TEXT)
                )
                refusal = REPLAY_BUSY_TEXT
            elif (call.name, canonical_args(call.arguments)) in self.guard:
                self.guard_refusals += 1
                # The server GENERATED this call and will see the
                # GUARD_TEXT tool result: both occupy the native context
                # even though the adapter never hands the call to Hermes.
                # Charge them to the turn's output estimate so later
                # resumes do not under-count.
                self._gen_output_est += (
                    estimate_tokens(str(call.name or ""))
                    + estimate_tokens(canonical_args(call.arguments))
                    + estimate_tokens(GUARD_TEXT)
                )
                refusal = GUARD_TEXT
                guard_loop = self.guard_refusals >= 2
            elif self._detached_guard:
                repeated = (call.name, canonical_args(call.arguments)) in self._detached_guard
                self._detached_guard = set()  # strictly one-shot: one refusal at most; any other call lifts it too
                if repeated:
                    self._gen_output_est += (
                        estimate_tokens(str(call.name or ""))
                        + estimate_tokens(canonical_args(call.arguments))
                        + estimate_tokens(DETACHED_REPEAT_TEXT)
                    )
                    refusal = DETACHED_REPEAT_TEXT
        if refusal:
            call.answer(refusal, is_error=True)
            if guard_loop:
                self.events.put((gen, "guard-loop", None))
            return
        self.last_activity = time.monotonic()
        self.events.put((gen, "call", call))

    def _detach_long_calls_enabled(self) -> bool:
        if self._detach_long_calls_override is not None:
            return self._detach_long_calls_override
        return _plugin_config.detach_long_calls(source_env=self._env_source)

    def _warm_tool_text_prompt_enabled(self) -> bool:
        if self._warm_tool_text_prompt_override is not None:
            return self._warm_tool_text_prompt_override
        return _plugin_config.warm_tool_text_prompt(source_env=self._env_source)

    def _warm_tool_image_prompt_enabled(self) -> bool:
        if self._warm_tool_image_prompt_override is not None:
            return self._warm_tool_image_prompt_override
        return _plugin_config.warm_tool_image_prompt(source_env=self._env_source)

    def _detach_step(self, gen: int, call: ParkedCall) -> bool:
        """Opt-in (issue #312): detach a handed call that outlived the parked deadline.

        Cancels only the native ACP prompt and keeps session, connection, PermissionGate, and
        TurnView alive so the finished tool result is delivered via a warm follow-up session/prompt.
        Runs on the call's MCP HTTP thread before that request is dropped (M4 order). Returns False
        when disabled or unable to settle cleanly so the caller fails closed to retire + cold replay.
        """
        if not self._detach_long_calls_enabled():
            return False
        with self.lock:
            if self.closed or self.gen != gen or self.session is None or self.prompt_thread is None:
                return False
            if self._step_detached:
                call.drop_connection = True
                return True
            if call not in self.handed:
                return False
            session, thread = self.session, self.prompt_thread
            siblings = [c for c in self.handed if c is not call]
            self._step_detached = True
            self._detached_cancelling = True
            self._prompt_seq += 1  # void any end/error event from the cancelled prompt
        call.drop_connection = True
        try:
            session.cancel()  # before agy sees the MCP HTTP drop (M4 order)
        except (AcpError, OSError):
            pass
        thread.join(timeout=self._detach_cancel_wait)
        for sibling in siblings:
            sibling.abandon("detached", drop_connection=True)
        with self.lock:
            if self.gen != gen or self.session is not session or not self._step_detached:
                # Result already arrived and took over delivery, or session was cancelled/superseded/retired.
                return True
            self._detached_cancelling = False
            alive = not (
                thread.is_alive()
                or getattr(session.conn, "closed", False)
                or getattr(session.conn, "exited", False)
            )
            if not alive:
                self._step_detached = False
                return False
        logger.info(
            "acp-mcp: %s call exceeded %.0fs; step detached, session kept warm",
            call.name,
            self.call_deadline,
        )
        return True

    def _on_deadline(self, gen: int, call: ParkedCall) -> None:  # before agy sees the isError (M4 order)
        if self._detach_step(gen, call):
            return
        retired_usage: list[tuple[dict[str, Any], str, str, str, int]] = []
        clear_ckpt = False
        with self.lock:
            if gen == self.gen:
                clear_ckpt = self._ckpt_persisted
                self._ckpt_persisted = False
                retired_usage = self._retire("deadline")
        self._flush_usage(retired_usage)
        if clear_ckpt:
            self._clear_disk_checkpoint_unlocked()

    # ---- waiting ---------------------------------------------------------------------------------------------

    def _observe_usage_frame(self, u: dict[str, Any]) -> None:
        # Issue #225: the vendor-namespaced cumulative per-model-call readings ride the same
        # frame's ``_meta``; feed them through the single-owner parse gate into the measured
        # hop-delta chain. Bare frames and every invalid shape leave the chain untouched.
        snap = parse_turn_usage_snapshot(u)
        if snap is not None:
            with self.lock:
                wm = self._hop_wm
                if wm is None:
                    self._hop_wm = dict(snap)
                elif (snap["inputTokens"] >= wm["inputTokens"]
                        and snap["cachedReadTokens"] >= wm["cachedReadTokens"]
                        and ("outputTokens" not in snap or "outputTokens" not in wm
                             or snap["outputTokens"] >= wm["outputTokens"])):
                    self._hop_wm = dict(snap)
                else:
                    # Non-monotonic series: fail closed for this segment (no hop projection)
                    # and rebase the chain forward from the offending observation. The carried
                    # ratio belonged to the pre-rebase series — reset it so no stale shape can
                    # project across the rebase gap (#225 carry-forward).
                    self._hop_dirty = True
                    self._hop_wm = dict(snap)
                    self._hop_seg_base = dict(snap)
                    self._last_hop_ratio = None
        # Frames feed the OCCUPANCY and telemetry channels only; server-reported
        # readings never feed ``completion.usage`` (usage_contract rule 1 — that
        # channel carries only this adapter's own text estimate).
        if usage_update_valid(u):
            occ: dict[str, int | float] = dict(self.occupancy or {})
            for key in ("used", "size"):
                if key in u:
                    val = u[key]
                    occ[key] = (
                        int(val)
                        if isinstance(val, int) or float(val).is_integer()
                        else val
                    )
            if occ:
                self.occupancy = occ
            # Issue #219: the last gated anchor wins; invalid frames leave it untouched
            # (the per-frame gates live in usage_contract — single owner).
            anchor = occupancy_anchor_tokens(u.get("used"), u.get("size"))
            if anchor is not None:
                self._occupancy_anchor = anchor
                # A positive reading can round to zero. Keep the existing gate's
                # anchor value, but zero is not a usable fallback baseline.
                if anchor > 0:
                    # Rebase the adapter-local fallback to the validated occupancy baseline.
                    # Drop earlier folds, but retain output/refusals charged in this fold once.
                    # The current fold's remaining output is charged by _turn_usage afterwards;
                    # later tool-result deltas are added to _sent_est exactly once.
                    self._sent_est = anchor
                    self._gen_output_est -= self._gen_output_fold_base
                    self._gen_output_fold_base = 0
        fu: dict[str, int] = dict(self.frame_usage or {})
        for src_k, dst_k in (("inputTokens", "input_tokens"), ("outputTokens", "output_tokens"),
                             ("input_tokens", "input_tokens"), ("output_tokens", "output_tokens")):
            val = u.get(src_k)
            if _nonnegative_int(val):
                fu[dst_k] = int(val)
        if fu:
            self.frame_usage = fu

    @staticmethod
    def _rebind_session_usage(
        session: Any, hermes_session_id: str, model: str
    ) -> tuple[int, list[tuple[dict[str, Any], str, str, str, int]]]:
        rebind: Any = getattr(session, "rebind_usage", None)
        if callable(rebind):
            return rebind(hermes_session_id, model)
        return (0, [])

    @staticmethod
    def _drain_session_usage(
        session: Any, *, seal: bool = False
    ) -> tuple[int, list[tuple[dict[str, Any], str, str, str, int]]]:
        drain: Any = getattr(session, "drain_usage", None)
        if callable(drain):
            if seal:
                try:
                    result: Any = drain(seal=True)
                    return result
                except TypeError:
                    pass
            result_unsealed: Any = drain()
            return result_unsealed
        return (0, [])

    @staticmethod
    def _flush_usage(entries: list[tuple[dict[str, Any], str, str, str, int]]) -> None:
        # Must run OUTSIDE self.lock and outside any connection/session lock.
        for frame, bound_session_id, bound_model, native_session_id, _step_seq in entries:
            if "used" in frame:
                record_in_turn_usage_delta(
                    frame,
                    hermes_session_id=bound_session_id,
                    model=bound_model,
                    native_session_id=native_session_id,
                )

    def _drain_updates(self, gen: int) -> None:
        with self.lock:
            session = self.session if self.gen == gen else None
        if session is None:
            return
        while True:
            try:
                u = session.updates.get_nowait()
            except queue.Empty:
                break
            with self.lock:
                # The queue read may race with retirement or a replacement session.
                if self.gen != gen or self.session is not session:
                    return
                self.last_activity = time.monotonic()
                kind = u.get("sessionUpdate")
                content = u.get("content") or {}
                if kind == "agent_message_chunk" and content.get("type", "text") == "text":
                    self.text.append(str(content.get("text") or ""))
                elif kind == "agent_thought_chunk" and content.get("type", "text") == "text":
                    self.reasoning.append(str(content.get("text") or ""))
        current_step_seq, usage_entries = self._drain_session_usage(session)
        if usage_entries:
            for frame, _sid, _model, _nid, step_seq in usage_entries:
                if step_seq == current_step_seq:
                    # A retirement or a new session may have happened after the capture above.
                    # Hold the state lock through observation so a stale frame cannot rebase the
                    # new generation's fallback counters or anchor.
                    with self.lock:
                        if self.gen != gen or self.session is not session:
                            return
                        self.last_activity = time.monotonic()
                        self._observe_usage_frame(frame)
            self._flush_usage(usage_entries)

    def _usage_observation(self) -> dict[str, Any] | None:
        """Latest ``usage_update`` frame readings as ONE explicitly-unverified observation channel.

        Never billing: the canonical doc labels these per-call deltas semantically unverified, and this
        adapter holds no runtime verdict store to promote them.
        """
        if not self.occupancy and not self.frame_usage:
            return None
        obs: dict[str, Any] = {"source": _CONTEXT_OBSERVATION_SOURCE, "scope": _USAGE_SCOPE_UNVERIFIED,
                               "semantics": _USAGE_OBSERVATION_SEMANTICS, "is_billing_usage": False}
        obs.update(self.occupancy or {})
        if self.frame_usage:
            obs["frame_tokens"] = dict(self.frame_usage)
        return obs

    def _drop_failed_connection(self, conn: AcpConnection) -> None:
        """Detach and close a failed opener connection without advancing the generation.

        This intentionally does not call ``_fail``: the opener/resumer thread is still being polled, and
        retiring here would recreate the false-supersede race. If another request has already installed a
        replacement connection, only the failed connection object is closed.
        """
        with self.lock:
            if self.conn is conn:
                self.conn, self._conn_sessions = None, 0
        conn.close()

    def _fail(self, gen: int, reason: str, exc: ProviderError, *, drop_conn: bool = False) -> ProviderError:
        prompt_thread = None
        retired_usage: list[tuple[dict[str, Any], str, str, str, int]] = []
        clear_ckpt = False
        with self.lock:
            if self.gen == gen:
                clear_ckpt = self._ckpt_persisted
                self._ckpt_persisted = False
                prompt_thread = self.prompt_thread
                retired_usage = self._retire(reason)
            conn = None
            if drop_conn or (self.conn is not None and self.conn.exited):
                conn, self.conn, self._conn_sessions = self.conn, None, 0
        if conn is not None:
            if prompt_thread is not None and prompt_thread is not threading.current_thread() and not conn.exited:
                prompt_thread.join(timeout=0.5)
            conn.close()  # a fresh child next time (clears a sticky rate-limit flag, a dead process)
        self._flush_usage(retired_usage)
        if clear_ckpt:
            self._clear_disk_checkpoint_unlocked()
        return exc

    def _turn_usage(self, calls: list[Any]) -> Any:  # lock held
        """Usage object for the turn being returned (contract rule 1, #219 revision).

        ``prompt_tokens`` = the last gated ``usage_update`` occupancy anchor of this
        segment when one exists (token-scale single-request context occupancy,
        provenance-marked), else everything this adapter has sent into the current
        native session plus everything the server has generated in it;
        ``completion_tokens`` = this turn's text + reasoning + handed-out tool
        calls.  The ``session/prompt`` result breakdown itself is never consulted
        here (#102 cutoff stays); its bounded cache-hit ratio may fill the
        cache-bucket channel through :func:`cache_ratio_tokens` when a gated
        anchor exists (#222), behind the measured per-hop delta chain of #225 —
        each fold prefers its own consumed deltas, carries the last measured
        ratio forward across folds whose frames have not landed yet (the
        carry-forward marker), and falls back to the terminal ratio on any other
        gate miss.  Without a valid anchor the prompt side falls back
        to the adapter-local estimate exactly as before #219.
        """
        text_reasoning_est = estimate_tokens("".join(self.reasoning))
        text_output_est = estimate_tokens("".join(self.text)) + text_reasoning_est
        for call in calls:
            text_output_est += (estimate_tokens(str(getattr(call, "name", "") or ""))
                                + estimate_tokens(canonical_args(getattr(call, "arguments", None))))
        anchor = self._occupancy_anchor
        if anchor is not None:
            prompt_est, prompt_source = anchor, PROMPT_SOURCE_USAGE_UPDATE
        else:
            prompt_est = self._sent_est + self._gen_output_est
            prompt_source = PROMPT_SOURCE_LOCAL_ESTIMATE
        # Issue #292: derive completion_tokens (and reasoning_tokens when cleanly
        # present and monotonic) from per-hop turnUsage deltas when the chain is
        # clean; missing fields, zero delta, and non-monotonic decreases fall back
        # fail-closed to estimate_tokens(...). Keep prompt occupancy, _gen_output_est,
        # cache projection, and estimated=True untouched.
        completion_tokens = text_output_est
        reasoning_tokens = text_reasoning_est
        completion_source = COMPLETION_SOURCE_LOCAL_ESTIMATE
        if not self._hop_dirty and self._hop_wm is not None:
            out_delta = hop_delta_output_tokens(self._hop_seg_base, self._hop_wm)
            if out_delta is not None:
                delta_out, delta_thought = out_delta
                completion_tokens = delta_out
                reasoning_tokens = (
                    delta_thought
                    if delta_thought is not None
                    else min(text_reasoning_est, delta_out)
                )
                completion_source = COMPLETION_SOURCE_HOP_DELTA
        # Issue #225 first: when the measured hop-delta chain is clean, THIS segment's own
        # consumed deltas project its bucket (the multi-hop dilution fix). Every gate miss —
        # dirty chain, absent snapshots, cold zero-read hop — falls through to the bounded
        # #222 terminal ratio, and both require a valid anchor (the local-estimate fallback
        # never projects); a miss leaves the cache bucket absent, exactly as before. The
        # segment baseline advances at every fold so one snapshot pair never projects twice.
        # Issue #225 carry-forward sits between them on the fold's PROMPT SCALE instead: a
        # fold whose usage_update frame has NOT landed yet sees an unchanged cumulative series
        # (Δinput == 0 and Δcached == 0) — dropping its bucket to absent there is what dragged
        # the dashboard hit share down while the next snapshot was merely in flight. The real
        # operational gap folds often arrive with NO frame at all: the segment boundary cleared
        # the occupancy anchor while the session-scoped measured ratio survives, so this branch
        # needs only a positive prompt estimate (the anchor when one exists — then prompt_est
        # IS the anchor — else the adapter-local estimate) plus the clean unchanged chain.
        # Bookkeeping runs first: whenever a measurement lands it replaces the carried value
        # (0.0 — a measured true miss — resets it), and identical snapshots leave it untouched.
        cache_projection = None
        cache_source = CACHE_SOURCE_RATIO_PROJECTION
        if self._hop_wm is not None:
            measured_ratio = hop_delta_measured_ratio(self._hop_seg_base, self._hop_wm)
            if measured_ratio is not None:
                self._last_hop_ratio = measured_ratio if measured_ratio > 0.0 else None
        hop_proj: int | None = None
        if anchor is not None and not self._hop_dirty:
            hop_proj = hop_delta_ratio_tokens(anchor, self._hop_seg_base, self._hop_wm)
        if hop_proj is not None and hop_proj > 0:
            cache_projection, cache_source = hop_proj, CACHE_SOURCE_HOP_DELTA_PROJECTION
        elif (prompt_est > 0 and not self._hop_dirty
                and self._last_hop_ratio is not None
                and self._hop_wm is not None and self._hop_seg_base == self._hop_wm):
            # Issue #225 carry-forward: no new frame landed for this fold — project the last
            # measured ratio onto the fold's prompt scale under the distinguishing marker.
            # min() keeps the inclusive bound (the bucket rides beside, never past, the prompt
            # side) and #102 occupancy semantics are untouched. Every reset path keeps
            # _last_hop_ratio None — standalone without turnUsage meta, cold start, true miss,
            # non-monotonic rebase, retire — so this branch stays 100% blocked there.
            carried = min(int(prompt_est), int(round(self._last_hop_ratio * int(prompt_est))))
            cache_projection, cache_source = max(0, carried), CACHE_SOURCE_HOP_DELTA_CARRY_FORWARD
        elif anchor is not None and isinstance(self._turn_prompt_usage, dict):
            pru = self._turn_prompt_usage
            cache_projection = cache_ratio_tokens(
                anchor, pru.get("inputTokens"), pru.get("cachedReadTokens")
            )
        if self._hop_wm is not None:
            self._hop_seg_base = dict(self._hop_wm)
        self._hop_dirty = False
        usage = estimated_completion_usage(
            prompt_est, completion_tokens, reasoning_tokens,
            prompt_source=prompt_source,
            cache_read_projection=cache_projection,
            cache_source=cache_source,
            completion_source=completion_source,
        )
        self._gen_output_est += text_output_est  # the server keeps this output in context for later turns
        # A late frame for the next fold must discard this completed fold's output.
        self._gen_output_fold_base = self._gen_output_est
        return usage

    def _await(
        self,
        messages: list[dict[str, Any]],
        gen: int,
        token: threading.Event,
        *,
        request: dict[str, Any] | None = None,
    ) -> dict:
        step_deadline = self.step_deadline
        while True:
            if token.is_set():
                raise self._fail(gen, "cancelled", CancelledByUser("request cancelled"))
            with self.lock:
                retired = self.gen != gen
                retire_reason = self.retire_reason
            if retired:
                raise ProviderError(f"Antigravity session ended ({retire_reason})")
            self._drain_updates(gen)
            conn = self.conn
            if conn is not None and conn.saw_rate_limit:
                raise self._fail(gen, "rate-limit", RateLimited("Antigravity reported 429 RESOURCE_EXHAUSTED"),
                                 drop_conn=True)
            wait = 0.2
            if self._held_tool_outputs and request is not None:
                # Issue #311: sibling batch ends as soon as post-stub text/thought starts, a post-stub
                # retry trips _held_handoff_cancelling, or the settle timer expires with no new sibling.
                left = (
                    0.0
                    if (self.text or self.reasoning or self._held_handoff_cancelling)
                    else self._held_outputs_due - time.monotonic()
                )
                if left <= 0 and self.events.empty():
                    gen = self._deliver_held_tool_outputs(gen, request, cancel=True)
                    continue
                wait = min(0.2, max(0.001, left))
            try:
                egen, kind, payload = self.events.get(timeout=wait)
            except queue.Empty:
                if time.monotonic() - self.last_activity > step_deadline:
                    raise self._fail(gen, "step-timeout", StepTimeout(
                        f"no Antigravity activity for {step_deadline:.0f}s")) from None
                continue
            if egen != gen:
                if kind == "call":
                    payload.answer("session retired", is_error=True)
                continue
            if token.is_set():
                if kind == "call":
                    payload.answer("session retired", is_error=True)
                raise self._fail(gen, "cancelled", CancelledByUser("request cancelled"))
            with self.lock:
                retired = self.gen != gen
                retire_reason = self.retire_reason
            if retired:
                if kind == "call":
                    payload.answer("session retired", is_error=True)
                raise ProviderError(f"Antigravity session ended ({retire_reason})")
            if kind == "call":
                calls = [payload] if payload.state == "parked" else []
                until = time.monotonic() + self.collect_window
                while (left := until - time.monotonic()) > 0:
                    try:
                        g2, k2, p2 = self.events.get(timeout=left)
                    except queue.Empty:
                        break
                    if g2 == gen and k2 == "call":
                        if p2.state == "parked":
                            calls.append(p2)
                    elif g2 == gen:
                        self.events.put((g2, k2, p2))
                        break
                if not calls:
                    continue
                self._drain_updates(gen)
                if self._held_tool_outputs and request is not None and (
                    self.text or self.reasoning or self._held_handoff_cancelling
                ):
                    # Post-stub chunks landed before we handed out a late call: suppress the call
                    # instead of surfacing it to Hermes and deliver the held outputs immediately.
                    with self.lock:
                        self._held_handoff_cancelling = True
                        self._held_outputs_due = 0.0
                    for c in calls:
                        c.answer(HELD_HANDOFF_BUSY_TEXT, is_error=True)
                    continue
                retired_usage: list[tuple[dict[str, Any], str, str, str, int]] = []
                with self.lock:
                    if self.gen != gen or token.is_set():
                        continue  # retired/cancelled meanwhile: the loop top raises
                    if self._held_tool_outputs:
                        self._held_outputs_due = 0.0  # pause settle timer while Hermes runs sibling call
                    self.handed = calls
                    # Issue #201: tool activity handed off this turn suppresses automatic
                    # in-turn failover for a later vendor-quota refusal (#81-class invariant).
                    self._turn_tool_activity = True
                    self.view = view_after(
                        messages,
                        handed_out=tuple(c.id for c in calls),
                        live=True,
                        prefix_drifted=self.view.prefix_drifted,
                    )
                    turn_usage = self._turn_usage(calls)
                    if self.stateless:
                        retired_usage = self._retire("stateless-handout")  # children continue through replay (component 9)
                    elif self.terminal_tools and all(c.name in self.terminal_tools for c in calls):
                        retired_usage = self._retire("terminal-handout")  # caller ends on this tool (e.g. SubagentHandback)
                self._flush_usage(retired_usage)
                return {"text": "".join(self.text), "reasoning": "".join(self.reasoning), "tool_calls": calls,
                        "finish_reason": "tool_calls", "usage": turn_usage,
                        "usage_observation": self._usage_observation()}
            if kind == "end":
                self._drain_updates(gen)
                if payload.stop_reason == "cancelled":
                    raise self._fail(gen, "prompt-cancelled", CancelledByUser("prompt cancelled"))
                if self._held_tool_outputs and request is not None and payload.stop_reason != "refusal":
                    # Fast-end before settle timer expired: suppress the post-stub reply (charge its
                    # tokens since it stays in native context) and deliver held outputs warmly without cancel.
                    with self.lock:
                        self._gen_output_est += (
                            estimate_tokens("".join(self.text)) + estimate_tokens("".join(self.reasoning))
                        )
                    gen = self._deliver_held_tool_outputs(gen, request, cancel=False)
                    continue
                # Issues #201 / #241: the vendor's quota-exhaustion wall arrives either as
                # stop reason ``refusal`` (legacy wall) or ``end_turn`` (unified-CLI in-band
                # "Individual quota reached." digest) whose leading text is the quota digest.
                # Classify it BEFORE the finish-reason mapping so max_failovers / mux lane
                # failover (or Hermes fallback_providers) engage on RateLimited instead of
                # surfacing the digest as content_filter or a normal assistant reply. Tools
                # already handed off this turn keep the existing shape — no automatic
                # in-turn replay after tool execution — and every other refusal or ordinary
                # end_turn answer stays unchanged.
                if (payload.stop_reason in ("refusal", "end_turn") and not self._turn_tool_activity
                        and vendor_turn_digest("".join(self.text)) == "quota"):
                    raise self._fail(
                        gen, "rate-limit",
                        RateLimited(
                            f"Antigravity provider quota exhaustion reported as a {payload.stop_reason} stop reason"
                        ),
                        drop_conn=True)
                raw_result_usage = (
                    payload.result.get("usage") if isinstance(getattr(payload, "result", None), dict) else None
                )
                with self.lock:
                    if self.gen != gen:
                        continue
                    # Issue #222: keep the raw consumption dict adapter-local (telemetry scope);
                    # only its bounded ratio may reach completion.usage, through the single-owner gate.
                    # Assigned under the lock after the generation check so a retired prompt part can
                    # never overwrite the live segment's inputs; non-dict payloads normalize to None.
                    self._turn_prompt_usage = raw_result_usage if isinstance(raw_result_usage, dict) else None
                    if self._pending_prompts:
                        # The part's reply AND its reasoning stay in the server
                        # context: charge both before the next part's
                        # _start_prompt resets the turn text (same rule as
                        # the nudge path below), so segmented replay cannot
                        # under-estimate session occupancy and delay compaction.
                        self._gen_output_est += (
                            estimate_tokens("".join(self.text)) + estimate_tokens("".join(self.reasoning))
                        )
                        nxt = self._pending_prompts.pop(0)
                        logger.info("acp-mcp: sending next replay part (%d pending)", len(self._pending_prompts))
                        self._start_prompt(gen, nxt)
                        continue
                    reply = "".join(self.text)
                    if not self.nudged and payload.stop_reason == "end_turn" and degenerate(reply):
                        self.nudged = True
                        logger.info("acp-mcp: degenerate final reply (%d chars); asking once more", len(reply))
                        # The degenerate reply AND that attempt's reasoning stay
                        # in the server context: charge both before the nudge's
                        # _start_prompt resets the turn text.
                        self._gen_output_est += (
                            estimate_tokens(reply) + estimate_tokens("".join(self.reasoning))
                        )
                        self._start_prompt(gen, [{"type": "text", "text": NUDGE_TEXT.format(reply=reply.strip())}])
                        continue
                    self.guard, self.guard_refusals, self._detached_guard = set(), 0, set()
                    self._held_tool_outputs = []
                    self._held_call_sigs = set()
                    self._held_outputs_due = 0.0
                    self._held_handoff_cancelling = False
                    self.view = view_after(messages, prefix_drifted=self.view.prefix_drifted)
                    if self.server is not None:
                        self.server.clear_completed()
                    # completion.usage carries the adapter-local estimate
                    # (usage_contract rule 1); the prompt-result breakdown is a
                    # per-turn consumption sum and never enters it. The
                    # breakdown stays visible only in the raw prompt result
                    # (frames) for the live canary's telemetry report.
                    turn_usage = self._turn_usage([])
                    ckpt_to_save: dict[str, Any] | None = None
                    ckpt_ttl = 0.0
                    if self._disk_resume_eligible() and self.session is not None and not self.closed:
                        ckpt_ttl = parked_resume_ttl_seconds(self._env_source)
                        ckpt_to_save = {
                            "session_id": self.session.session_id,
                            "scope": self._resume_scope,
                            "consumed": self.view.consumed,
                            "prefix_fp": self.view.prefix_fp,
                            "prefix_drifted": self.view.prefix_drifted,
                            "durable_prefix_fp": durable_fingerprint_from_seen(
                                self.view.seen,
                                resolve_archives=True,
                                pruned_dir=(
                                    Path(self._env_source["HERMES_HOME"]).expanduser() / "cache" / "pruned"
                                    if self._env_source and str(self._env_source.get("HERMES_HOME") or "").strip()
                                    else None
                                ),
                            ),
                            "prefix_image_hashes": collect_image_hashes_from_seen(self.view.seen)[:256],
                            "tools_fp": hashlib.sha256(self.tools_fp.encode("utf-8")).hexdigest(),
                            "model": self.model,
                            "effective_model": self.session.effective_model,
                            "fence": self.fence,
                            "mcp_server_name": self.server.server_name if self.server is not None else "",
                            "sent_est": self._sent_est,
                            "gen_output_est": self._gen_output_est,
                            "image_count": self.images.total_count,
                            "seen_sys_msgs": sorted(self._seen_sys_msgs)[:256],
                            "updated_at": time.time(),
                        }
                        self._ckpt_persisted = True
                if ckpt_to_save is not None:
                    save_parked_checkpoint(self._resume_store_path, self.key, ckpt_to_save, ttl_seconds=ckpt_ttl)
                return {"text": "".join(self.text), "reasoning": "".join(self.reasoning), "tool_calls": [],
                        "finish_reason": payload.finish_reason, "usage": turn_usage,
                        "usage_observation": self._usage_observation()}
            if kind == "guard-loop":
                self._drain_updates(gen)
                retired_usage = []
                turn_usage = None
                with self.lock:
                    if self.gen == gen:
                        turn_usage = self._turn_usage([])  # before _retire resets the accumulators
                        retired_usage = self._retire("guard-loop")
                    self.view = replace(view_after(messages), retired=True)
                self._flush_usage(retired_usage)
                return {"text": GUARD_LOOP_TEXT, "reasoning": "", "tool_calls": [], "finish_reason": "stop",
                        "usage": turn_usage,
                        "usage_observation": self._usage_observation()}
            if kind == "foreign":
                raise self._fail(gen, "native-tool", ProviderError("agy attempted a native tool; session cancelled"),
                                 drop_conn=True)
            # error — a provider failure the mux (or the official server) reported
            # as a JSON-RPC error, or a dead child with a classified stderr.  A
            # quota/auth class means the mux already quarantined the bound lane,
            # so the warm child must be dropped even when stderr carried no 429
            # line (issue #116): otherwise the next turn stays pinned to the
            # quarantined lane.  A replay-suppressed failure quarantines the lane
            # the same way but must never be replayed.
            failure = _provider_failure_class(payload)
            detail = f"Antigravity ACP request failed: {type(payload).__name__}: {payload}"
            if failure == "model-unsupported":
                raise self._fail(gen, "model-unsupported", ModelUnsupported(detail), drop_conn=True)
            if failure == "quota":
                raise self._fail(gen, "rate-limit", RateLimited(detail), drop_conn=True)
            if failure == "auth":
                raise self._fail(gen, "auth", ProviderError(detail), drop_conn=True)
            if failure == "replay-suppressed":
                raise self._fail(gen, "replay-suppressed", ProviderError(detail), drop_conn=True)
            raise self._fail(gen, "error", ProviderError(detail))


REAPER_INTERVAL_SECONDS = 60.0  # background check cadence for idle warm children (#320)


def _registry_reaper_loop(
    reg_ref: weakref.ReferenceType[Registry],
    stop_event: threading.Event,
    interval: float,
) -> None:
    """Periodic daemon reaper using a weak reference so unclosed registries never leak threads."""
    while not stop_event.wait(interval):
        reg = reg_ref()
        if reg is None:
            return
        try:
            reaped = reg.reap_idle()
            if reaped:
                logger.info("acp-mcp reaper: closed %d idle conversation(s)", reaped)
        except Exception as exc:  # noqa: BLE001 - daemon reaper must never die silently
            logger.warning("acp-mcp reaper error: %s: %s", type(exc).__name__, exc)
        finally:
            del reg


class Registry:
    """Process-global conversations keyed by the Hermes conversation key; idle ones are reaped.

    Every conversation keeps one warm agy child between turns. Without a process-wide bound, every distinct
    Hermes conversation (each cron run, each delegated child, each chat) parked its own child for the whole
    idle TTL, and a busy gateway accumulated them until the cgroup OOM-killed it. Idle conversations are
    therefore reaped after the TTL and, beyond ``max_idle_warm`` children, least-recently-used first. A
    conversation in the middle of a turn (``live``: a step running or tool calls handed to Hermes) is never
    reaped. Reaping happens on the next ``get()``, so it bounds accumulation, not simultaneous activity.
    """

    def __init__(self, spawn: Callable[[str, str], AcpConnection], idle_ttl: float | None = None,
                 max_idle_warm: int | None = None, max_failovers: int | None = None,
                 collect_window: float | None = None,
                 detach_long_calls: bool | None = None,
                 warm_tool_text_prompt: bool | None = None,
                 warm_tool_image_prompt: bool | None = None,
                 env_source: Mapping[str, str] | None = None,
                 resume_store_path: Path | None = None,
                 resume_scope: str = "",
                 reaper_interval: float = REAPER_INTERVAL_SECONDS,
                 standby_warm: bool | None = None,
                 standby_refill_delay: float = STANDBY_REFILL_DELAY_SECONDS):
        self._spawn = spawn
        self._idle_ttl = idle_ttl
        self._max_idle_warm = max_idle_warm
        self._max_failovers = max_failovers
        self._collect_window = collect_window
        self._detach_long_calls = detach_long_calls
        self._warm_tool_text_prompt = warm_tool_text_prompt
        self._warm_tool_image_prompt = warm_tool_image_prompt
        self._env_source = dict(env_source) if env_source is not None else None
        self._resume_store_path = resume_store_path
        self._resume_scope = str(resume_scope or "").strip()
        self._lock = threading.Lock()
        self._conversations: dict[str, Conversation] = {}
        self._standby = _StandbyPool(
            spawn,
            limits_provider=self._limits,
            enabled_override=standby_warm,
            env_source=self._env_source,
            refill_delay=standby_refill_delay,
        )
        self._reaper_interval = max(0.0, float(reaper_interval))
        self._reaper_stop = threading.Event()
        self._reaper_thread: threading.Thread | None = None
        self._reaper_finalizer = weakref.finalize(self, self._reaper_stop.set)

    def _ensure_reaper_locked(self) -> None:
        if self._reaper_interval <= 0.0:
            return
        if self._reaper_thread is not None and self._reaper_thread.is_alive():
            return
        self._reaper_stop.clear()
        t = threading.Thread(
            target=_registry_reaper_loop,
            args=(weakref.ref(self), self._reaper_stop, self._reaper_interval),
            name="acp-idle-reaper",
            daemon=True,
        )
        t.start()
        self._reaper_thread = t

    def _limits(self) -> tuple[float, int]:
        ttl = self._idle_ttl if self._idle_ttl is not None else _plugin_config.resolve_float(
            "idle_ttl_seconds", IDLE_TTL_ENV, IDLE_TTL_SECONDS, minimum=0.0, source_env=self._env_source)
        cap = self._max_idle_warm if self._max_idle_warm is not None else _plugin_config.resolve_int(
            "max_idle_warm", MAX_IDLE_WARM_ENV, MAX_IDLE_WARM, minimum=0, source_env=self._env_source)
        return ttl, max(0, cap)

    def get(self, key: str) -> Conversation:
        if not key:
            return Conversation("", self._spawn, stateless=True,
                                max_failovers=self._max_failovers,
                                collect_window=self._collect_window,
                                detach_long_calls=self._detach_long_calls,
                                warm_tool_text_prompt=self._warm_tool_text_prompt,
                                warm_tool_image_prompt=self._warm_tool_image_prompt)
        now = time.monotonic()
        ttl, cap = self._limits()
        self._standby.reap_expired(now=now)
        with self._lock:
            idle = [k for k, c in self._conversations.items()
                    if k != key and not c.live and not c.closed and now - c.last_used > ttl]
            reaped = [self._conversations.pop(k) for k in idle]
            warm_idle = sorted(
                ((c.last_used, k) for k, c in self._conversations.items()
                 if k != key and not c.live and not c.closed and c.conn is not None),
            )
            # At most ``cap`` idle warm children besides the conversation being served now.
            for _, k in warm_idle[:max(0, len(warm_idle) - cap)]:
                reaped.append(self._conversations.pop(k))
            conv = self._conversations.get(key)
            if conv is not None and conv.closed:
                # A cancelled conversation is terminal: its warm child is already
                # reaped; the next turn gets a fresh one carrying the same fence so
                # the rendered replay prefix stays byte-identical across the stop.
                conv = Conversation(key, self._spawn, fence=conv.fence,
                                  max_failovers=self._max_failovers,
                                  collect_window=self._collect_window,
                                  detach_long_calls=self._detach_long_calls,
                                  warm_tool_text_prompt=self._warm_tool_text_prompt,
                                  warm_tool_image_prompt=self._warm_tool_image_prompt,
                                  env_source=self._env_source,
                                  resume_store_path=self._resume_store_path,
                                  resume_scope=self._resume_scope,
                                  standby=self._standby)
                self._conversations[key] = conv
            elif conv is None:
                conv = self._conversations[key] = Conversation(key, self._spawn,
                                                            max_failovers=self._max_failovers,
                                                            collect_window=self._collect_window,
                                                            detach_long_calls=self._detach_long_calls,
                                                            warm_tool_text_prompt=self._warm_tool_text_prompt,
                                                            warm_tool_image_prompt=self._warm_tool_image_prompt,
                                                            env_source=self._env_source,
                                                            resume_store_path=self._resume_store_path,
                                                            resume_scope=self._resume_scope,
                                                            standby=self._standby)
            elif self._env_source is not None:
                conv._env_source = dict(self._env_source)
            self._ensure_reaper_locked()
        if reaped:
            logger.info("acp-mcp: reaping %d idle warm conversation(s) (ttl=%.0fs, max_idle_warm=%d)",
                        len(reaped), ttl, cap)
        for c in reaped:
            c.close()
        return conv

    def guest(self) -> Conversation:
        with self._lock:
            env_source = dict(self._env_source) if self._env_source is not None else None
        return Conversation(
            "",
            self._spawn,
            stateless=True,
            max_failovers=self._max_failovers,
            collect_window=self._collect_window,
            detach_long_calls=self._detach_long_calls,
            warm_tool_text_prompt=self._warm_tool_text_prompt,
            warm_tool_image_prompt=self._warm_tool_image_prompt,
            env_source=env_source,
        )

    def reap_idle(self, *, exclude_key: str | None = None, now: float | None = None) -> int:
        """Close idle warm conversations whose age exceeds ``idle_ttl_seconds`` without racing live turns."""
        ts = time.monotonic() if now is None else now
        ttl, _cap = self._limits()
        self._standby.reap_expired(now=ts)
        with self._lock:
            idle_keys: list[str] = []
            for k, conv in self._conversations.items():
                if exclude_key is not None and k == exclude_key:
                    continue
                with conv.lock:
                    reapable = (
                        not conv.view.live
                        and not conv.closed
                        and not conv.handed
                        and (ts - conv.last_used) > ttl
                    )
                if reapable:
                    idle_keys.append(k)
            reaped = [self._conversations.pop(k) for k in idle_keys]
        for conv in reaped:
            try:
                conv.close()
            except Exception as exc:  # noqa: BLE001 - keep reaping remaining entries
                logger.warning("acp-mcp reaper close failed: %s: %s", type(exc).__name__, exc)
        return len(reaped)

    def close_all(self) -> None:
        self._reaper_stop.set()
        self._standby.close()
        with self._lock:
            convs, self._conversations = list(self._conversations.values()), {}
            reaper = self._reaper_thread
            self._reaper_thread = None
        if reaper is not None and reaper is not threading.current_thread():
            reaper.join(timeout=1.0)
        for conv in convs:
            conv.close()
