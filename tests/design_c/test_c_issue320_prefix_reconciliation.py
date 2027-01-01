"""Regression tests for verified Core rewrite prefix reconciliation (#320 Part 3)."""

from __future__ import annotations

import base64
import json
import sys
import time
from pathlib import Path
from typing import Any

from antigravity_acp_mcp.acp_connection import AcpConnection
from antigravity_acp_mcp.conversation import Registry
from antigravity_acp_mcp.matcher import (
    ARCHIVE_POINTER_SEP,
    classify,
    collect_image_hashes_from_seen,
    disk_prefix_matches,
    durable_fingerprint,
    fingerprint,
    view_after,
)
from antigravity_acp_mcp.usage_store import load_parked_checkpoint, save_parked_checkpoint

from ._support import FAKE_AGY, SYS, TOOLS, events


def _img(tag: str, mime: str = "image/png") -> dict[str, Any]:
    b64 = base64.b64encode(f"pixel-payload-{tag}".encode("ascii")).decode("ascii")
    return {"type": "image_url", "image_url": {"url": f"data:{mime};base64,{b64}"}}


def _make_spawn(log: Path, script: list[Any], extra: dict[str, Any] | None = None):
    behaviour: dict[str, Any] = {"script": script, "log": str(log), "session_resume": True}
    if extra:
        behaviour.update(extra)
    behaviour_json = json.dumps(behaviour)

    def spawn(key: str, cwd: str) -> AcpConnection:
        conn = AcpConnection(sys.executable, [FAKE_AGY, behaviour_json], cwd)
        conn.start()
        conn.initialize()
        return conn

    return spawn


def test_pruned_tool_archive_verified_matches_and_fail_closed_on_tamper_missing_or_traversal(tmp_path: Path) -> None:
    pruned_dir = tmp_path / "cache" / "pruned"
    pruned_dir.mkdir(parents=True)
    orig_body = "LINE\n" * 600
    (pruned_dir / "tool_001.txt").write_text(orig_body, encoding="utf-8")
    (pruned_dir / "tampered.txt").write_text(orig_body + "EXTRA", encoding="utf-8")
    # Sibling outside cache/pruned/ to test traversal rejection.
    (tmp_path / "cache" / "escape.txt").write_text(orig_body, encoding="utf-8")

    tc = {"id": "c1", "type": "function", "function": {"name": "fetch", "arguments": '{"k":"big"}'}}
    base = [
        SYS,
        {"role": "user", "content": "read big"},
        {"role": "assistant", "content": "", "tool_calls": [tc]},
        {"role": "tool", "tool_call_id": "c1", "content": orig_body},
    ]
    view = view_after(base)

    def _run_with_stub(stub: str):
        msgs = [
            SYS,
            {"role": "user", "content": "read big"},
            {"role": "assistant", "content": "", "tool_calls": [tc]},
            {"role": "tool", "tool_call_id": "c1", "content": stub},
            {"role": "assistant", "content": "read it"},
            {"role": "user", "content": "next turn"},
        ]
        return classify(msgs, view, TOOLS, pruned_dir=pruned_dir)

    # 1. Exact byte-verified archive matches -> continue
    ok = _run_with_stub(f"[pruned]{ARCHIVE_POINTER_SEP}~/.hermes/cache/pruned/tool_001.txt")
    assert ok.kind == "continue" and ok.pruned_compatible == 1

    # 2. Missing archive file -> fail-closed replay
    missing = _run_with_stub(f"[pruned]{ARCHIVE_POINTER_SEP}~/.hermes/cache/pruned/does_not_exist.txt")
    assert missing.kind == "replay"

    # 3. Mismatched archive bytes -> fail-closed replay
    tampered = _run_with_stub(f"[pruned]{ARCHIVE_POINTER_SEP}~/.hermes/cache/pruned/tampered.txt")
    assert tampered.kind == "replay"

    # 4. Path traversal outside cache/pruned/ -> fail-closed replay
    trav = _run_with_stub(f"[pruned]{ARCHIVE_POINTER_SEP}~/.hermes/cache/pruned/../escape.txt")
    assert trav.kind == "replay"

    # 5. Unverified plain text edit -> fail-closed replay
    edited = _run_with_stub("different text without archive")
    assert edited.kind == "replay"


def test_user_image_aging_and_tool_image_eviction_verified_and_fail_closed_on_swap_or_alter() -> None:
    img_a, img_b, img_c = _img("A"), _img("B"), _img("C")
    tc = {"id": "c1", "type": "function", "function": {"name": "capture", "arguments": "{}"}}
    base = [
        SYS,
        {"role": "user", "content": [{"type": "text", "text": "compare these"}, img_a, img_b]},
        {"role": "assistant", "content": "", "tool_calls": [tc]},
        {"role": "tool", "tool_call_id": "c1", "content": [{"type": "text", "text": "shot"}, img_c]},
    ]
    view = view_after(base)

    # Valid partial aging of user slot 0 (keeps img_b in slot 1) + tool image eviction -> continue
    valid_msgs = [
        SYS,
        {"role": "user", "content": [{"type": "text", "text": "compare these\n[screenshot]"}, img_b]},
        {"role": "assistant", "content": "", "tool_calls": [tc]},
        {"role": "tool", "tool_call_id": "c1", "content": "shot\n[screenshot removed to save context]"},
        {"role": "assistant", "content": "compared"},
        {"role": "user", "content": "follow up"},
    ]
    d_ok = classify(valid_msgs, view, TOOLS)
    assert d_ok.kind == "continue" and d_ok.pruned_compatible == 2

    # Fail-closed: swapped surviving image position (img_a moved into slot 1, slot 0 evicted)
    swapped_pos = [
        SYS,
        {"role": "user", "content": [{"type": "text", "text": "compare these\n[screenshot]"}, img_a]},
        {"role": "assistant", "content": "", "tool_calls": [tc]},
        {"role": "tool", "tool_call_id": "c1", "content": [{"type": "text", "text": "shot"}, img_c]},
        {"role": "assistant", "content": "compared"},
        {"role": "user", "content": "follow up"},
    ]
    assert classify(swapped_pos, view, TOOLS).kind == "replay"

    # Fail-closed: altered image hash in surviving slot
    altered_hash = [
        SYS,
        {"role": "user", "content": [{"type": "text", "text": "compare these\n[screenshot]"}, _img("FORGED")]},
        {"role": "assistant", "content": "", "tool_calls": [tc]},
        {"role": "tool", "tool_call_id": "c1", "content": [{"type": "text", "text": "shot"}, img_c]},
        {"role": "assistant", "content": "compared"},
        {"role": "user", "content": "follow up"},
    ]
    assert classify(altered_hash, view, TOOLS).kind == "replay"

    # Fail-closed: non-image text altered alongside eviction placeholder
    altered_text = [
        SYS,
        {"role": "user", "content": [{"type": "text", "text": "compare these"}, img_a, img_b]},
        {"role": "assistant", "content": "", "tool_calls": [tc]},
        {"role": "tool", "tool_call_id": "c1", "content": "CHANGED_TEXT\n[screenshot removed to save context]"},
        {"role": "assistant", "content": "compared"},
        {"role": "user", "content": "follow up"},
    ]
    assert classify(altered_text, view, TOOLS).kind == "replay"


def test_duplicate_tool_stub_verified_and_fail_closed_when_later_row_missing_or_different() -> None:
    payload = "IDENTICAL_OUTPUT_" + ("D" * 150)
    tc1 = {"id": "c1", "type": "function", "function": {"name": "read", "arguments": '{"p":"a"}'}}
    tc2 = {"id": "c2", "type": "function", "function": {"name": "read", "arguments": '{"p":"a"}'}}
    base = [
        SYS,
        {"role": "user", "content": "read twice"},
        {"role": "assistant", "content": "", "tool_calls": [tc1]},
        {"role": "tool", "tool_call_id": "c1", "content": payload},
        {"role": "assistant", "content": "", "tool_calls": [tc2]},
        {"role": "tool", "tool_call_id": "c2", "content": payload},
    ]
    view = view_after(base)
    asst_done = {"role": "assistant", "content": "done"}

    # Valid duplicate back-reference when exact later tool row matches -> continue
    deduped = [
        *base[:3],
        {"role": "tool", "tool_call_id": "c1", "content": "[Duplicate tool output — same content as a more recent call]"},
        *base[4:],
        asst_done,
        {"role": "user", "content": "next"},
    ]
    d_ok = classify(deduped, view, TOOLS)
    assert d_ok.kind == "continue" and d_ok.pruned_compatible == 1

    # Fail-closed: later tool row has DIFFERENT content
    mismatched_later = [
        *base[:3],
        {"role": "tool", "tool_call_id": "c1", "content": "[Duplicate tool output — same content as a more recent call]"},
        base[4],
        {"role": "tool", "tool_call_id": "c2", "content": payload + "_MUTATED"},
        asst_done,
        {"role": "user", "content": "next"},
    ]
    assert classify(mismatched_later, view, TOOLS).kind == "replay"

    # Fail-closed: no later matching tool row exists at all (stub placed on the LAST call)
    no_later = [
        *base[:5],
        {"role": "tool", "tool_call_id": "c2", "content": "[Duplicate tool output — same content as a more recent call]"},
        asst_done,
        {"role": "user", "content": "next"},
    ]
    assert classify(no_later, view, TOOLS).kind == "replay"


def test_mid_turn_compaction_summary_forces_immediate_replay_instead_of_resume_held() -> None:
    tc = {"id": "c1", "type": "function", "function": {"name": "fetch", "arguments": '{"k":"a"}'}}
    before = [SYS, {"role": "user", "content": "start"}, {"role": "assistant", "content": "", "tool_calls": [tc]}]
    view = view_after(before, handed_out=("c1",), live=True)

    compacted = [
        SYS,
        {"role": "user", "content": "[CONTEXT COMPACTION — REFERENCE ONLY]\nEarlier turns summarized."},
        {"role": "assistant", "content": "", "tool_calls": [tc]},
        {"role": "tool", "tool_call_id": "c1", "content": "fresh result"},
    ]
    d = classify(compacted, view, TOOLS)
    assert d.kind == "replay"
    assert d.reason == "mid-turn context compaction"


def test_disk_prefix_matches_durable_ordered_images_and_backward_compat_checkpoints(tmp_path: Path) -> None:
    pruned_dir = tmp_path / "cache" / "pruned"
    pruned_dir.mkdir(parents=True)
    img_a, img_b, img_c = _img("A"), _img("B"), _img("C")
    long_tool = "ARCHIVE_CONTENT_" + ("X" * 500)
    (pruned_dir / "t1.txt").write_text(long_tool, encoding="utf-8")

    tc = {"id": "c1", "type": "function", "function": {"name": "fetch", "arguments": '{"k":"1"}'}}
    orig = [
        SYS,
        {"role": "user", "content": [{"type": "text", "text": "look"}, img_a, img_b]},
        {"role": "assistant", "content": "", "tool_calls": [tc]},
        {"role": "tool", "tool_call_id": "c1", "content": long_tool},
        {"role": "assistant", "content": "seen"},
    ]
    pfp = fingerprint(orig)
    dfp = durable_fingerprint(orig, resolve_archives=True, pruned_dir=pruned_dir)
    ihashes = collect_image_hashes_from_seen(view_after(orig).seen)
    assert len(ihashes) == 2

    # 1. Verified archive + image aged out -> durable match succeeds
    aged = [
        SYS,
        {"role": "user", "content": [{"type": "text", "text": "look\n[screenshot]"}, img_b]},
        {"role": "assistant", "content": "", "tool_calls": [tc]},
        {"role": "tool", "tool_call_id": "c1", "content": f"[pruned]{ARCHIVE_POINTER_SEP}~/.hermes/cache/pruned/t1.txt"},
        {"role": "assistant", "content": "seen"},
    ]
    assert disk_prefix_matches(
        aged, expected_prefix_fp=pfp, expected_durable_fp=dfp, expected_image_hashes=ihashes, pruned_dir=pruned_dir
    ) == (True, True)

    # 2. Fail-closed: swapped image order [img_b, img_a] rejected even though set of hashes is identical
    swapped = [
        SYS,
        {"role": "user", "content": [{"type": "text", "text": "look"}, img_b, img_a]},
        *orig[2:],
    ]
    assert disk_prefix_matches(
        swapped, expected_prefix_fp=pfp, expected_durable_fp=dfp, expected_image_hashes=ihashes, pruned_dir=pruned_dir
    ) == (False, False)

    # 3. Fail-closed: altered image hash [img_a, img_c] rejected
    altered = [
        SYS,
        {"role": "user", "content": [{"type": "text", "text": "look"}, img_a, img_c]},
        *orig[2:],
    ]
    assert disk_prefix_matches(
        altered, expected_prefix_fp=pfp, expected_durable_fp=dfp, expected_image_hashes=ihashes, pruned_dir=pruned_dir
    ) == (False, False)

    # 4. Backward compatibility: legacy checkpoint on disk without durable_prefix_fp / prefix_image_hashes
    store = tmp_path / "parked_state.json"
    save_parked_checkpoint(
        store,
        "legacy-key",
        {
            "session_id": "sess-legacy",
            "scope": "sc",
            "consumed": len(orig),
            "prefix_fp": pfp,
            "prefix_drifted": False,
            "tools_fp": "a" * 64,
            "model": "fake-model|",
            "effective_model": "fake-model",
            "fence": "TOOL-OUTPUT-12345678",
            "sent_est": 100,
            "gen_output_est": 20,
            "image_count": 2,
            "seen_sys_msgs": [],
            "updated_at": time.time(),
        },
        ttl_seconds=3600.0,
    )
    loaded = load_parked_checkpoint(store, "legacy-key", expected_scope="sc", ttl_seconds=3600.0)
    assert loaded is not None
    assert "durable_prefix_fp" not in loaded
    assert "prefix_image_hashes" not in loaded
    # Exact match still succeeds; drifted prefix fails closed when durable_prefix_fp is absent.
    assert disk_prefix_matches(orig, expected_prefix_fp=loaded["prefix_fp"]) == (True, False)
    assert disk_prefix_matches(aged, expected_prefix_fp=loaded["prefix_fp"]) == (False, False)


def test_disk_resume_end_to_end_survives_user_image_persistence_across_restart(tmp_path: Path) -> None:
    store = tmp_path / "parked_resume.json"
    log1 = tmp_path / "r1.log"
    log2 = tmp_path / "r2.log"
    img_a = _img("restart-A")
    env_src = {"HERMES_HOME": str(tmp_path)}

    reg1 = Registry(
        _make_spawn(log1, [[{"text": "first answer"}]]),
        resume_store_path=store,
        resume_scope="sc-durable",
        env_source=env_src,
        reaper_interval=0.0,
    )
    msgs1: list[dict[str, Any]] = [
        SYS,
        {"role": "user", "content": [{"type": "text", "text": "describe image"}, img_a]},
    ]
    try:
        r1 = reg1.get("conv-img").run(msgs1, TOOLS, "fake-model")
        assert r1["text"] == "first answer"
        sid1 = reg1.get("conv-img").session.session_id
    finally:
        reg1.close_all()

    # After restart, Hermes persisted the historical user image as "[Image attached]" (no base64 bytes).
    msgs2: list[dict[str, Any]] = [
        SYS,
        {"role": "user", "content": "describe image\n[Image attached]"},
        {"role": "assistant", "content": "first answer"},
        {"role": "user", "content": "follow-up after restart"},
    ]
    reg2 = Registry(
        _make_spawn(log2, [[{"text": "resumed cleanly"}]]),
        resume_store_path=store,
        resume_scope="sc-durable",
        env_source=env_src,
        reaper_interval=0.0,
    )
    try:
        r2 = reg2.get("conv-img").run(msgs2, TOOLS, "fake-model")
        assert r2["text"] == "resumed cleanly"
    finally:
        reg2.close_all()

    ev2 = events(log2)
    prompts2 = [e for e in ev2 if e["ev"] == "prompt"]
    assert len(prompts2) == 1 and prompts2[0]["sid"] == sid1
    assert "follow-up after restart" in prompts2[0]["text"]
    assert "<HISTORICAL_CONTEXT>" not in prompts2[0]["text"]
