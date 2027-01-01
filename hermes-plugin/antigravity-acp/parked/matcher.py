"""Turn matcher for the suspended-prompt design (PlanC component 5) and the replay-guard seed (component 6).

Pure functions over Hermes's OpenAI-shaped message lists; no I/O. The facade owns state and acts on the
decision. Decisions:

- ``resume_held``: the tail is exactly the tool rows for the call ids already handed to Hermes (H) → answer the
  parked MCP calls with these contents and keep reading the same ACP prompt.
- ``continue``: the session is idle and not retired, the projected prefix matches what it has seen, and the delta
  starts a new user turn → send only the delta as a new ``session/prompt``.
- ``supersede``: a new user turn while a prompt is live (in flight or parked) → cancel it, then ``replay``.
- ``guest``: a positively recognised side request (``/btw`` fork) while a prompt is live → own stateless session.
- ``replay``: everything else (first request, retry of the same create, dropped call, steer after a tool row,
  compression rewrite, detached tool result after a cancel) → fresh session, full text replay. Always safe.

The prefix is compared on a projection that ignores assistant text (Hermes may transform the reply it stores) but
keeps assistant tool-call ids, user/system text and tool rows.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

BTW_FORK_MARKER = "The user asked a quick SIDE question with /btw"
STEER_MARKER_PREFIX = "[OUT-OF-BAND USER MESSAGE"

ARCHIVE_POINTER_SEP = " — full result: "
_ARCHIVE_POINTER_RE = re.compile(r" — full result: (\S*cache/pruned/([A-Za-z0-9_.-]+))")
_ARCHIVE_NAME_RE = re.compile(r"^[A-Za-z0-9_.-]+$")
_PRUNED_STUB_MAX_CHARS = 2_000
_MAX_ARCHIVE_READ_SLACK_BYTES = 8_192
_MAX_IMAGE_ARCHIVE_BYTES = 16 * 1024 * 1024
_DURABLE_IMAGE_MARKERS = (
    "[screenshot]",
    "[screenshot detail=low]",
    "[screenshot detail=high]",
    "[screenshot detail=auto]",
    "[Image attached]",
    "[image attached]",
    "[Image]",
)
_IMAGE_EVICT_PLACEHOLDERS = (
    "[screenshot removed to save context]",
    "[image removed to save context]",
    "[Image removed to save context]",
    "[Attached image — stripped after compression]",
    *_DURABLE_IMAGE_MARKERS,
)
_DUPLICATE_TOOL_STUB = "[Duplicate tool output — same content as a more recent call]"
_DUPLICATE_TOOL_MIN_CHARS = 100
_COMPACTION_SUMMARY_PREFIXES = (
    "[CONTEXT COMPACTION — REFERENCE ONLY]",
    "[CONTEXT SUMMARY]:",
)
_MERGED_COMPACTION_DELIMITER = "[END OF PRIOR CONTEXT — COMPACTION SUMMARY BELOW]"


def _is_compaction_summary_proj(proj: tuple) -> bool:
    """True when a projected user/system row carries a Hermes context-compaction summary."""
    if not proj or proj[0] not in ("user", "system"):
        return False
    text = str(proj[-1] or "").lstrip()
    if not text:
        return False
    return text.startswith(_COMPACTION_SUMMARY_PREFIXES) or _MERGED_COMPACTION_DELIMITER in text


def _has_new_compaction_summary(prefix_msgs: list[dict[str, Any]], seen: tuple) -> bool:
    """True when prefix_msgs contains a Hermes compaction summary that was absent or changed in seen."""
    new_summaries = {p for m in prefix_msgs if _is_compaction_summary_proj(p := project(m))}
    if not new_summaries:
        return False
    old_summaries = {p for p in seen if _is_compaction_summary_proj(p)}
    return new_summaries != old_summaries


@dataclass(frozen=True)
class TurnView:
    """What the conversation's ACP session has already consumed."""

    consumed: int = 0  # number of Hermes messages represented in the session, incl. the pending assistant slot
    prefix_fp: str = ""  # fingerprint of project(messages[:consumed])
    seen: tuple = ()  # project(messages[:consumed]) for diagnostics only (explain_mismatch); never logged raw
    handed_out: tuple[str, ...] = ()  # H: call ids returned to Hermes as tool_calls, not yet answered
    live: bool = False  # a prompt is in flight or parked
    retired: bool = False  # the session was cancelled and must never be prompted again
    prefix_drifted: bool = False  # the native session missed a rewritten history prefix; replay before continue


@dataclass
class Decision:
    kind: str
    delta: list[dict[str, Any]] = field(default_factory=list)
    tool_results: dict[str, Any] = field(default_factory=dict)  # call id -> raw tool content (resume_held)
    steer_messages: list[dict[str, Any]] = field(default_factory=list)  # out-of-band /steer user rows after tool rows
    prefix_drifted: bool = False  # resume_held observed a rewritten prefix; replay at the next safe boundary
    pruned_compatible: int = 0  # count of verified pruned/evicted/deduped prefix rows matched without replay
    reason: str = ""  # optional diagnostic reason attached to a decision (e.g. mid-turn compaction)


IMAGE_PART_TYPES = ("image", "image_url", "input_image")
_DATA_URL = re.compile(r"^data:([\w.+-]+/[\w.+-]+)(?:;[^,;]+)*;base64,(.*)$", re.DOTALL)


def _image(part: dict[str, Any]) -> tuple[str, str] | None:
    """(mimeType, base64 data) of an inline image part; None for remote URLs and non-images."""
    if part.get("type") == "image" and part.get("data"):
        return str(part.get("mimeType") or part.get("mime_type") or "image/png"), str(part["data"])
    url = part.get("image_url")
    url = url.get("url") if isinstance(url, dict) else url
    m = _DATA_URL.match(str(url or ""))
    return (m.group(1), m.group(2)) if m else None


def images(content: Any) -> list[tuple[str, str]]:
    """Inline images of a message's content, in order."""
    if not isinstance(content, list):
        return []
    return [img for p in content if isinstance(p, dict) and p.get("type") in IMAGE_PART_TYPES
            and (img := _image(p))]


AUDIO_PART_TYPE = "input_audio"


def _audio(part: dict[str, Any]) -> tuple[str, str] | None:
    """(format token, base64 data) of an inline ``input_audio`` part; None when either field is missing or empty.

    Accepts the canonical core shape ``{"type": "input_audio", "input_audio": {"data", "format"}}`` and a flat
    ``{"type": "input_audio", "data", "format"}`` variant. Payload validation lives on the wiring side; projection
    only needs stable identity, so any non-empty string pair counts here."""
    if part.get("type") != AUDIO_PART_TYPE:
        return None
    payload = part.get("input_audio")
    if isinstance(payload, dict):
        data, fmt = payload.get("data"), payload.get("format")
    else:
        data, fmt = part.get("data"), part.get("format")
    if not isinstance(data, str) or not data.strip():
        return None
    return str(fmt or "").strip().lower(), data.strip()


def audios(content: Any) -> list[tuple[str, str]]:
    """Inline audio parts of a message's content as (format token, base64), in order."""
    if not isinstance(content, list):
        return []
    return [a for p in content if isinstance(p, dict) and (a := _audio(p))]


def _text(content: Any) -> str:
    """Text of a message's content; each image part becomes an ``[image]`` placeholder at its position."""
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for part in content:
            if isinstance(part, dict):
                if part.get("type") in IMAGE_PART_TYPES:
                    parts.append("[image]")
                elif part.get("type") == AUDIO_PART_TYPE:
                    parts.append("[audio]")
                else:
                    parts.append(str(part.get("text") or part.get("type") or ""))
            else:
                parts.append(str(part))
        return "\n".join(parts)
    return str(content)


def _image_ids(content: Any) -> tuple[str, ...]:
    return tuple(hashlib.sha256(data.encode()).hexdigest()[:16] for _, data in images(content))


def _audio_ids(content: Any) -> tuple[str, ...]:
    return tuple(hashlib.sha256(data.encode()).hexdigest()[:16] for _, data in audios(content))


def _tool_call_ids(message: dict[str, Any]) -> tuple[str, ...]:
    return tuple(
        str(tc.get("id") or "") for tc in (message.get("tool_calls") or []) if isinstance(tc, dict)
    )


def project(message: dict[str, Any]) -> tuple:
    role = str(message.get("role") or "")
    if role == "assistant":
        return ("assistant", tuple(sorted(_tool_call_ids(message))))
    content = message.get("content")
    if role == "tool":
        return ("tool", str(message.get("tool_call_id") or ""), _image_ids(content), _audio_ids(content),
                _text(content))
    return (role, _image_ids(content), _audio_ids(content), _text(content))


def fingerprint(messages: list[dict[str, Any]]) -> str:
    blob = json.dumps([project(m) for m in messages if isinstance(m, dict)], ensure_ascii=False)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def view_after(messages: list[dict[str, Any]], *, handed_out: tuple[str, ...] = (), live: bool = False,
               prefix_drifted: bool = False) -> TurnView:
    """The view once a prompt step ends: Hermes will append one assistant message (text, or tool_calls = H)."""
    pending = {"role": "assistant", "tool_calls": [{"id": i} for i in handed_out]}
    seen = [*[m for m in messages if isinstance(m, dict)], pending]
    return TurnView(consumed=len(seen), prefix_fp=fingerprint(seen), handed_out=handed_out, live=live,
                    seen=tuple(project(m) for m in seen), prefix_drifted=prefix_drifted)


def is_guest_shape(messages: list[dict[str, Any]], tools: list[Any] | None) -> bool:
    """Positive match only: the ``/btw`` fork (tools denied, last user row starts with the fork prompt)."""
    if tools:
        return False
    users = [m for m in messages if isinstance(m, dict) and m.get("role") == "user"]
    return bool(users) and _text(users[-1].get("content")).lstrip().startswith(BTW_FORK_MARKER)


_EXPANDABLE_BATCH_TOOL = "tool_call"


def _call_name(tc: dict[str, Any]) -> str:
    fn = tc.get("function")
    return str(fn.get("name") or "") if isinstance(fn, dict) else ""


def _group_expanded_tool_calls(tool_calls: list[dict[str, Any]], held: set[str]) -> dict[str, list[str]] | None:
    """Group Hermes-expanded ``tool_call`` siblings under their immediately preceding held ``tool_call`` parent.

    Hermes's ``expand_local_tool_batches()`` splits a multi-entry ``tool_call(calls=[e0, e1, ...])`` into
    ``[parent_id (calls=[e0]), synth_1 (calls=[e1]), ...]`` before persisting/executing, so the assistant message
    carries extra synthetic ``tool_call`` ids right after the parent id. Returns ``None`` for any other shape so
    unrelated edits still fall back to ``replay``.
    """
    groups: dict[str, list[str]] = {}
    active_batch_parent: str | None = None
    for tc in tool_calls:
        cid = str(tc.get("id") or "")
        if not cid:
            return None
        name = _call_name(tc)
        if cid in held:
            groups[cid] = [cid]
            active_batch_parent = cid if name == _EXPANDABLE_BATCH_TOOL else None
        elif name == _EXPANDABLE_BATCH_TOOL and active_batch_parent is not None:
            groups[active_batch_parent].append(cid)
        else:
            return None
    return groups if set(groups) == held else None


def _combine_expanded_tool_results(contents: list[Any]) -> Any:
    """Re-combine ordered tool outputs from a Hermes-expanded ``tool_call`` batch into one parked MCP answer."""
    if len(contents) == 1:
        return contents[0]
    if any(images(c) for c in contents):
        parts: list[dict[str, Any]] = []
        for idx, c in enumerate(contents, start=1):
            parts.append({"type": "text", "text": f"[call {idx} result]\n"})
            if isinstance(c, list):
                for part in c:
                    parts.append(part if isinstance(part, dict) else {"type": "text", "text": str(part)})
            else:
                parts.append({"type": "text", "text": _text(c)})
        return parts
    parsed: list[Any] = []
    for c in contents:
        txt = _text(c)
        try:
            parsed.append(json.loads(txt) if txt.strip() else txt)
        except ValueError:
            parsed.append(txt)
    return json.dumps({"results": parsed}, ensure_ascii=False)


def _is_steer_user_message(message: dict[str, Any]) -> bool:
    """True for Hermes out-of-band /steer user messages injected right after tool results."""
    return (
        message.get("role") == "user"
        and _text(message.get("content")).lstrip().startswith(STEER_MARKER_PREFIX)
    )


def _default_pruned_dir() -> Path:
    env_home = os.environ.get("HERMES_HOME", "").strip()
    if env_home:
        return Path(env_home).expanduser() / "cache" / "pruned"
    try:
        from hermes_constants import get_hermes_home
        return Path(get_hermes_home()) / "cache" / "pruned"
    except Exception:
        return Path.home() / ".hermes" / "cache" / "pruned"


def _has_archive_pointer(text: str) -> bool:
    return (
        len(text) < _PRUNED_STUB_MAX_CHARS
        and ARCHIVE_POINTER_SEP in text
        and _ARCHIVE_POINTER_RE.search(text) is not None
    )


def _archive_matches_original(
    old_text: str,
    old_imgs: tuple[str, ...],
    new_text: str,
    new_imgs: tuple[str, ...] = (),
    pruned_dir: Path | None = None,
) -> bool:
    """Verify a shortened tool stub against its byte-exact archived original under cache/pruned/."""
    images_stripped = bool(old_imgs) and not new_imgs
    if not images_stripped and new_imgs != old_imgs:
        return False
    if len(new_text) >= _PRUNED_STUB_MAX_CHARS:
        return False
    if not images_stripped and len(new_text) >= len(old_text):
        return False
    if ARCHIVE_POINTER_SEP not in new_text or _has_archive_pointer(old_text):
        return False
    match = _ARCHIVE_POINTER_RE.search(new_text)
    if match is None:
        return False
    name = match.group(2)
    if not _ARCHIVE_NAME_RE.fullmatch(name) or name in (".", ".."):
        return False
    try:
        root = (pruned_dir if pruned_dir is not None else _default_pruned_dir()).resolve()
        candidate = (root / name).resolve()
        if candidate.parent != root or not candidate.is_file():
            return False
        old_bytes = len(old_text.encode("utf-8"))
        max_size = (
            _MAX_IMAGE_ARCHIVE_BYTES
            if images_stripped
            else max(old_bytes * 2 + _MAX_ARCHIVE_READ_SLACK_BYTES, 65_536)
        )
        if candidate.stat().st_size > max_size:
            return False
        archived = candidate.read_text("utf-8")
    except (OSError, ValueError, RuntimeError, UnicodeDecodeError):
        return False
    if not old_imgs and archived == old_text:
        return True
    if images_stripped and _is_outbound_image_eviction(old_text, old_imgs, archived, ()):
        return True
    if archived.startswith(("[", "{")):
        try:
            parsed = json.loads(archived)
        except ValueError:
            return False
        if isinstance(parsed, dict) and parsed.get("_multimodal") and isinstance(parsed.get("content"), list):
            parsed = parsed["content"]
        if isinstance(parsed, list) and _text(parsed) == old_text and _image_ids(parsed) == old_imgs:
            return True
    return False


def _load_verified_archive_text(stub_text: str, pruned_dir: Path | None = None) -> str | None:
    """Resolve a Hermes cache/pruned stub back to its archived text projection, or None if invalid/missing."""
    if not _has_archive_pointer(stub_text):
        return None
    match = _ARCHIVE_POINTER_RE.search(stub_text)
    if match is None:
        return None
    name = match.group(2)
    if not _ARCHIVE_NAME_RE.fullmatch(name) or name in (".", ".."):
        return None
    try:
        root = (pruned_dir if pruned_dir is not None else _default_pruned_dir()).resolve()
        candidate = (root / name).resolve()
        if candidate.parent != root or not candidate.is_file():
            return None
        if candidate.stat().st_size > _MAX_IMAGE_ARCHIVE_BYTES:
            return None
        archived = candidate.read_text("utf-8")
    except (OSError, ValueError, RuntimeError, UnicodeDecodeError):
        return None
    if archived.startswith(("[", "{")):
        try:
            parsed = json.loads(archived)
        except ValueError:
            return archived
        if isinstance(parsed, dict) and parsed.get("_multimodal") and isinstance(parsed.get("content"), list):
            return _text(parsed["content"])
        if isinstance(parsed, list) and all(isinstance(p, dict) and "type" in p for p in parsed):
            return _text(parsed)
    return archived


def _normalize_image_lines(text: str, placeholders: tuple[str, ...]) -> str:
    if "[image]" not in text and not any(p in text for p in placeholders):
        return text
    return "\n".join(
        "[screenshot]" if (ln == "[image]" or ln in placeholders) else ln
        for ln in text.split("\n")
    )


def _durable_project_tuple(
    proj: tuple,
    *,
    resolve_archives: bool = False,
    pruned_dir: Path | None = None,
) -> tuple:
    role = proj[0]
    if role == "assistant":
        return proj
    if role == "tool":
        _, call_id, imgs, audios, text = proj
        if resolve_archives and not imgs and _has_archive_pointer(text):
            archived_text = _load_verified_archive_text(text, pruned_dir=pruned_dir)
            if archived_text is not None:
                text = archived_text
        return ("tool", call_id, (), audios, _normalize_image_lines(text, _IMAGE_EVICT_PLACEHOLDERS))
    if role == "user":
        _, imgs, audios, text = proj
        return ("user", (), audios, _normalize_image_lines(text, _DURABLE_IMAGE_MARKERS))
    return proj


def durable_fingerprint_from_seen(
    seen: tuple | list[tuple],
    *,
    resolve_archives: bool = True,
    pruned_dir: Path | None = None,
) -> str:
    """Zero-plaintext durable SHA-256 over projected messages (tolerating DB image persistence & verified archives)."""
    norm = [
        _durable_project_tuple(p, resolve_archives=resolve_archives, pruned_dir=pruned_dir)
        for p in seen
    ]
    blob = json.dumps(norm, ensure_ascii=False)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def collect_image_hashes_from_seen(seen: tuple | list[tuple]) -> list[str]:
    """Ordered 16-char image content hashes in projected prefix (zero plaintext; preserves relative positions)."""
    found: list[str] = []
    for p in seen:
        if not p:
            continue
        if p[0] == "tool" and len(p) >= 3:
            found.extend(p[2])
        elif p[0] != "assistant" and len(p) >= 2:
            found.extend(p[1])
    return found


def _is_ordered_subsequence(sub: list[str], full: tuple[str, ...] | list[str]) -> bool:
    it = iter(full)
    return all(any(item == cand for cand in it) for item in sub)


def durable_fingerprint(
    messages: list[dict[str, Any]],
    *,
    resolve_archives: bool = True,
    pruned_dir: Path | None = None,
) -> str:
    seen = [project(m) for m in messages if isinstance(m, dict)]
    return durable_fingerprint_from_seen(seen, resolve_archives=resolve_archives, pruned_dir=pruned_dir)


def disk_prefix_matches(
    prefix_messages: list[dict[str, Any]],
    *,
    expected_prefix_fp: str,
    expected_durable_fp: str = "",
    expected_image_hashes: tuple[str, ...] | list[str] = (),
    pruned_dir: Path | None = None,
) -> tuple[bool, bool]:
    """Verify a disk_resume prefix against saved hashes. Returns ``(matched, used_durable)``."""
    if fingerprint(prefix_messages) == expected_prefix_fp:
        return True, False
    if not expected_durable_fp:
        return False, False
    incoming_seen = [project(m) for m in prefix_messages if isinstance(m, dict)]
    incoming_imgs = collect_image_hashes_from_seen(incoming_seen)
    if incoming_imgs and not _is_ordered_subsequence(incoming_imgs, expected_image_hashes):
        return False, False
    if durable_fingerprint_from_seen(incoming_seen, resolve_archives=True, pruned_dir=pruned_dir) == expected_durable_fp:
        return True, True
    return False, False


def _is_outbound_image_eviction(
    old_text: str,
    old_imgs: tuple[str, ...],
    new_text: str,
    new_imgs: tuple[str, ...],
) -> bool:
    """True iff *new* is Hermes's exact in-place image-part eviction of *old* (non-image text byte-identical)."""
    if not old_imgs or new_imgs:
        return False
    old_lines = old_text.split("\n")
    new_lines = new_text.split("\n")
    if len(old_lines) != len(new_lines):
        return False
    replaced = 0
    for ol, nl in zip(old_lines, new_lines):
        if ol == nl:
            continue
        if ol == "[image]" and nl in _IMAGE_EVICT_PLACEHOLDERS:
            replaced += 1
        else:
            return False
    return replaced == len(old_imgs)


def _is_user_durable_image_aging(
    old_text: str,
    old_imgs: tuple[str, ...],
    new_text: str,
    new_imgs: tuple[str, ...],
) -> bool:
    """True iff *new* is Hermes's exact DB-persisted/window-aged projection of a user image row."""
    if not old_imgs or len(new_imgs) >= len(old_imgs):
        return False
    old_lines = old_text.split("\n")
    new_lines = new_text.split("\n")
    if len(old_lines) != len(new_lines):
        return False
    if new_imgs:
        if old_lines.count("[image]") != len(old_imgs):
            return False
        kept_imgs: list[str] = []
        img_idx = 0
        replaced = 0
        for ol, nl in zip(old_lines, new_lines):
            if ol == "[image]":
                if nl == "[image]":
                    kept_imgs.append(old_imgs[img_idx])
                elif nl in _DURABLE_IMAGE_MARKERS:
                    replaced += 1
                else:
                    return False
                img_idx += 1
            elif ol != nl:
                return False
        return replaced >= 1 and tuple(kept_imgs) == new_imgs and replaced + len(new_imgs) == len(old_imgs)
    replaced = 0
    for ol, nl in zip(old_lines, new_lines):
        if ol == nl:
            continue
        if ol == "[image]" and nl in _DURABLE_IMAGE_MARKERS:
            replaced += 1
        else:
            return False
    return replaced == len(old_imgs)


def _is_verified_tool_dedupe(
    idx: int,
    old_text: str,
    old_imgs: tuple[str, ...],
    new_text: str,
    new_imgs: tuple[str, ...],
    prefix_msgs: list[dict[str, Any]],
) -> bool:
    """True iff *new* is Hermes's exact duplicate-tool back-reference with a matching later tool row in prefix."""
    if old_imgs or new_imgs:
        return False
    if new_text != _DUPLICATE_TOOL_STUB or len(old_text) < _DUPLICATE_TOOL_MIN_CHARS:
        return False
    for later in prefix_msgs[idx + 1:]:
        if later.get("role") == "tool" and _text(later.get("content")) == old_text:
            return True
    return False


def _prefix_compatible_with_pruned_stubs(
    prefix_msgs: list[dict[str, Any]],
    seen: tuple,
    pruned_dir: Path | None = None,
) -> int:
    """Return >0 iff every difference in prefix_msgs vs seen is a verified Hermes prefix rewrite."""
    if not seen or len(prefix_msgs) != len(seen):
        return 0
    reconciled = 0
    for idx, (msg, old) in enumerate(zip(prefix_msgs, seen)):
        new = project(msg)
        if new == old:
            continue
        if old[0] == "user" and new[0] == "user":
            if new[2] == old[2] and _is_user_durable_image_aging(old[3], old[1], new[3], new[1]):
                reconciled += 1
                continue
            return 0
        if old[0] != "tool" or new[0] != "tool":
            return 0
        if new[1] != old[1] or new[3] != old[3]:
            return 0
        if new[2] != old[2] and not (bool(old[2]) and not new[2]):
            return 0
        if not (
            _archive_matches_original(old[4], old[2], new[4], new[2], pruned_dir=pruned_dir)
            or _is_outbound_image_eviction(old[4], old[2], new[4], new[2])
            or _is_verified_tool_dedupe(idx, old[4], old[2], new[4], new[2], prefix_msgs)
        ):
            return 0
        reconciled += 1
    return reconciled


def classify(
    messages: list[dict[str, Any]],
    view: TurnView | None,
    tools: list[Any] | None = None,
    *,
    pruned_dir: Path | None = None,
    replay_on_compact: bool = True,
) -> Decision:
    msgs = [m for m in messages if isinstance(m, dict)]
    if view is None or view.consumed == 0:
        return Decision("replay")
    if view.live and is_guest_shape(msgs, tools):
        return Decision("guest")
    if view.handed_out:
        held = set(view.handed_out)
        last_call = max((i for i, m in enumerate(msgs) if m.get("role") == "assistant" and m.get("tool_calls")),
                        default=-1)
        if last_call >= 0:
            tool_calls = [tc for tc in (msgs[last_call].get("tool_calls") or []) if isinstance(tc, dict)]
            call_ids = [str(tc.get("id") or "") for tc in tool_calls]
            tail = msgs[last_call + 1:]
            tool_tail = [m for m in tail if m.get("role") == "tool"]
            non_tool_tail = [m for m in tail if m.get("role") != "tool"]
            all_tool_prefix = tail[:len(tool_tail)] == tool_tail
            tail_ids = [str(m.get("tool_call_id") or "") for m in tool_tail]
            matched_results: dict[str, Any] | None = None
            is_expanded = False
            if (set(call_ids) == held and tool_tail and all_tool_prefix
                    and len(tail_ids) == len(set(tail_ids)) and set(tail_ids) == held):
                matched_results = {str(m["tool_call_id"]): m.get("content") for m in tool_tail}
            elif (len(call_ids) > len(held) and len(call_ids) == len(set(call_ids))
                    and held.issubset(set(call_ids))
                    and tool_tail and all_tool_prefix
                    and len(tail_ids) == len(set(tail_ids)) and set(tail_ids) == set(call_ids)):
                groups = _group_expanded_tool_calls(tool_calls, held)
                if groups is not None:
                    by_id = {str(m["tool_call_id"]): m.get("content") for m in tool_tail}
                    matched_results = {
                        parent_id: _combine_expanded_tool_results([by_id[cid] for cid in cids])
                        for parent_id, cids in groups.items()
                    }
                    is_expanded = True
            if matched_results is not None:
                pruned_count = 0
                if is_expanded:
                    prefix_ok = (
                        last_call == view.consumed - 1
                        and len(view.seen) >= view.consumed
                        and [project(m) for m in msgs[:last_call]] == list(view.seen[:last_call])
                    )
                    if not prefix_ok and last_call == view.consumed - 1 and len(view.seen) >= view.consumed:
                        pruned_count = _prefix_compatible_with_pruned_stubs(
                            msgs[:last_call], view.seen[:last_call], pruned_dir=pruned_dir
                        )
                        if pruned_count:
                            prefix_ok = True
                else:
                    prefix_ok = len(msgs) > view.consumed and fingerprint(msgs[:view.consumed]) == view.prefix_fp
                    if not prefix_ok and len(msgs) > view.consumed:
                        pruned_count = _prefix_compatible_with_pruned_stubs(
                            msgs[:view.consumed], view.seen, pruned_dir=pruned_dir
                        )
                        if pruned_count:
                            prefix_ok = True
                if (
                    not prefix_ok
                    and replay_on_compact
                    and _has_new_compaction_summary(msgs[:last_call], view.seen)
                ):
                    # Hermes compacted history mid-turn and evaluates compaction effectiveness on the
                    # very next prompt_tokens reading. Replay immediately onto a fresh light session
                    # instead of reporting the old uncompacted session size via resume_held.
                    return Decision("replay", reason="mid-turn context compaction")
                if not non_tool_tail:
                    return Decision(
                        "resume_held",
                        tool_results=matched_results,
                        prefix_drifted=view.prefix_drifted or not prefix_ok,
                        pruned_compatible=pruned_count,
                    )
                if all(_is_steer_user_message(m) for m in non_tool_tail) and (prefix_ok or view.prefix_drifted):
                    return Decision(
                        "resume_held",
                        tool_results=matched_results,
                        steer_messages=non_tool_tail,
                        prefix_drifted=view.prefix_drifted or not prefix_ok,
                        pruned_compatible=pruned_count,
                    )
    if len(msgs) <= view.consumed:
        return Decision("replay", prefix_drifted=view.prefix_drifted)
    pruned_count = 0
    if fingerprint(msgs[:view.consumed]) != view.prefix_fp:
        pruned_count = _prefix_compatible_with_pruned_stubs(
            msgs[:view.consumed], view.seen, pruned_dir=pruned_dir
        )
        if not pruned_count:
            return Decision("replay", prefix_drifted=view.prefix_drifted)
    delta = msgs[view.consumed:]
    if not any(m.get("role") == "user" for m in delta):
        return Decision("replay", delta=delta, prefix_drifted=view.prefix_drifted)  # e.g. detached tool rows after a cancel, or a dropped call
    if view.live:
        return Decision("supersede", delta=delta, pruned_compatible=pruned_count)
    if view.retired or view.handed_out or view.prefix_drifted:
        return Decision("replay", delta=delta, prefix_drifted=view.prefix_drifted)
    return Decision("continue", delta=delta, pruned_compatible=pruned_count)


def explain_mismatch(messages: list[dict[str, Any]], seen: list[tuple]) -> str:
    """Why the prefix no longer matches: position, role and which part differs. Never returns content."""
    msgs = [m for m in messages if isinstance(m, dict)]
    for i, old in enumerate(seen):
        if i >= len(msgs):
            return f"history shorter than seen ({len(msgs)} < {len(seen)})"
        new = project(msgs[i])
        if new != old:
            if new[0] != old[0]:
                return f"index {i}: role {old[0]} -> {new[0]}"
            if new[0] == "assistant":
                return f"index {i}: assistant tool-call ids differ ({len(old[1])} -> {len(new[1])} calls)"
            if new[0] == "tool" and new[1] != old[1]:
                return f"index {i}: tool_call_id differs"
            if new[-3] != old[-3]:
                return f"index {i}: {new[0]} images differ ({len(old[-3])} -> {len(new[-3])})"
            if new[-2] != old[-2]:
                return f"index {i}: {new[0]} audios differ ({len(old[-2])} -> {len(new[-2])})"
            old_t, new_t = old[-1], new[-1]
            common = next((k for k in range(min(len(old_t), len(new_t))) if old_t[k] != new_t[k]),
                          min(len(old_t), len(new_t)))
            return (f"index {i}: {new[0]} text differs (len {len(old_t)} -> {len(new_t)}, "
                    f"first difference at char {common})")
    return "prefix matches"


def canonical_args(arguments: Any) -> str:
    if isinstance(arguments, str):
        try:
            arguments = json.loads(arguments or "{}")
        except ValueError:
            return arguments.strip()
    return json.dumps(arguments if arguments is not None else {}, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=False)


def trailing_tool_round(messages: list[dict[str, Any]]) -> set[tuple[str, str]]:
    """Replay-guard seed: (name, canonical args) of the last assistant tool round that has tool rows after it."""
    msgs = [m for m in messages if isinstance(m, dict)]
    for i in range(len(msgs) - 1, -1, -1):
        m = msgs[i]
        if m.get("role") == "assistant" and m.get("tool_calls"):
            answered = {str(t.get("tool_call_id") or "") for t in msgs[i + 1:] if t.get("role") == "tool"}
            seed = set()
            for tc in m["tool_calls"]:
                if isinstance(tc, dict) and str(tc.get("id") or "") in answered:
                    fn = tc.get("function") or {}
                    seed.add((str(fn.get("name") or ""), canonical_args(fn.get("arguments"))))
            return seed
        if m.get("role") == "user":
            return set()
    return set()
