"""Regression tests for opt-in warm >10 KB MCP tool text delivery (issue #311 Stage 1)."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import pytest

from antigravity_acp_mcp.acp_connection import AcpConnection
from antigravity_acp_mcp.conversation import (
    HELD_HANDOFF_BUSY_TEXT,
    Conversation,
    ProviderError,
)
from antigravity_acp_mcp.usage_contract import (
    CACHE_SOURCE_HOP_DELTA_PROJECTION,
    COMPLETION_SOURCE_HOP_DELTA,
)
from antigravity_acp_mcp.vendor_digest import VENDOR_QUOTA_SIGNATURE

from ._support import FAKE_AGY, SYS, TOOLS, asst, events, tool_rows


def _make_spawn(log: Path, script: list[Any], extra: dict[str, Any] | None = None):
    behaviour: dict[str, Any] = {"script": script, "log": str(log)}
    if extra:
        behaviour.update(extra)
    behaviour_json = json.dumps(behaviour)

    def spawn(key: str, cwd: str) -> AcpConnection:
        conn = AcpConnection(sys.executable, [FAKE_AGY, behaviour_json], cwd)
        conn.start()
        conn.initialize()
        return conn

    return spawn


def _marked_payload(kb: int, marker: str) -> str:
    pad = "x" * ((kb * 1000) // 2)
    return f"HEAD\n{pad}\nMIDDLE_MARKER={marker}\n{pad}\nTAIL"


def test_default_off_sends_long_text_inline_on_resume_held(tmp_path: Path) -> None:
    log = tmp_path / "default_off.log"
    script = [[{"call": {"name": "fetch", "arguments": {"k": "big"}}}, {"text": "inline done"}]]
    conv = Conversation("k-off", _make_spawn(log, script), collect_window=0.0)
    msgs: list[dict[str, Any]] = [SYS, {"role": "user", "content": "read big"}]
    payload = _marked_payload(25, "OFF-M1")
    try:
        r1 = conv.run(msgs, TOOLS, "fake-model")
        msgs += [asst(r1["tool_calls"]), *tool_rows(r1["tool_calls"], [payload])]
        r2 = conv.run(msgs, TOOLS, "fake-model")
        assert r2["text"] == "inline done"
    finally:
        conv.close()
    ev = events(log)
    assert len([e for e in ev if e["ev"] == "prompt"]) == 1
    answers = [e for e in ev if e["ev"] == "answer"]
    assert len(answers) == 1 and "MIDDLE_MARKER=OFF-M1" in answers[0]["text"]


def test_opt_in_short_text_stays_on_fast_resume_held(tmp_path: Path) -> None:
    log = tmp_path / "short_fast.log"
    script = [[{"call": {"name": "fetch", "arguments": {"k": "small"}}}, {"text": "short done"}]]
    conv = Conversation(
        "k-short",
        _make_spawn(log, script),
        collect_window=0.0,
        env_source={"HERMES_ANTIGRAVITY_ACP_MCP_WARM_TOOL_TEXT_PROMPT": "1"},
        tool_text_settle=0.05,
    )
    msgs: list[dict[str, Any]] = [SYS, {"role": "user", "content": "read small"}]
    try:
        r1 = conv.run(msgs, TOOLS, "fake-model")
        msgs += [asst(r1["tool_calls"]), *tool_rows(r1["tool_calls"], ["SMALL-OK"])]
        r2 = conv.run(msgs, TOOLS, "fake-model")
        assert r2["text"] == "short done"
    finally:
        conv.close()
    ev = events(log)
    assert len([e for e in ev if e["ev"] == "prompt"]) == 1
    assert [e["text"] for e in ev if e["ev"] == "answer"] == ["SMALL-OK"]


def test_opt_in_long_text_and_sibling_batch_delivered_warm_on_same_session(tmp_path: Path) -> None:
    log = tmp_path / "siblings.log"
    script = [
        [
            {"call": {"name": "fetch", "arguments": {"k": "a.log"}}},
            {"call": {"name": "fetch", "arguments": {"k": "note"}}},
            {"call": {"name": "fetch", "arguments": {"k": "b.log"}}},
            {"silent": 0.4},
            {"text": "post-stub-should-be-cancelled"},
        ],
        [{"text": "all markers seen"}],
    ]
    conv = Conversation(
        "k-sib",
        _make_spawn(log, script),
        collect_window=0.0,
        warm_tool_text_prompt=True,
        tool_text_settle=0.08,
    )
    msgs: list[dict[str, Any]] = [SYS, {"role": "user", "content": "read a, note, b"}]
    doc_a = _marked_payload(25, "ALPHA-MID")
    doc_b = _marked_payload(30, "BETA-MID")
    executed: list[str] = []
    try:
        for _ in range(5):
            r = conv.run(msgs, TOOLS, "fake-model")
            if not r["tool_calls"]:
                assert r["text"] == "all markers seen"
                break
            sid = conv.session.session_id
            msgs.append(asst(r["tool_calls"]))
            outs = []
            for c in r["tool_calls"]:
                k = c.arguments["k"]
                executed.append(k)
                outs.append(doc_a if k == "a.log" else doc_b if k == "b.log" else "note-ok")
            msgs.extend(tool_rows(r["tool_calls"], outs))
        assert conv.session is not None and conv.session.session_id == sid
    finally:
        conv.close()

    assert executed == ["a.log", "note", "b.log"]
    ev = events(log)
    assert len([e for e in ev if e["ev"] == "new"]) == 1
    answers = [e for e in ev if e["ev"] == "answer"]
    assert "Not attached here: the full text output" in answers[0]["text"]
    assert answers[1]["text"] == "note-ok"
    assert "Not attached here: the full text output" in answers[2]["text"]
    prompts = [e for e in ev if e["ev"] == "prompt"]
    assert len(prompts) == 2
    assert prompts[1]["sid"] == prompts[0]["sid"]
    assert "MIDDLE_MARKER=ALPHA-MID" in prompts[1]["text"]
    assert "MIDDLE_MARKER=BETA-MID" in prompts[1]["text"]
    assert "<HISTORICAL_CONTEXT>" not in prompts[1]["text"]


def test_fast_end_before_settle_suppresses_post_stub_reply_and_delivers_without_cancel(
    tmp_path: Path,
) -> None:
    log = tmp_path / "fast_end.log"
    script = [
        [{"call": {"name": "fetch", "arguments": {"k": "fast"}}}, {"text": "Premature post-stub reply"}],
        [{"text": "real final answer"}],
    ]
    conv = Conversation(
        "k-fast-end",
        _make_spawn(log, script),
        collect_window=0.0,
        warm_tool_text_prompt=True,
        tool_text_settle=1.0,
    )
    msgs: list[dict[str, Any]] = [SYS, {"role": "user", "content": "read fast"}]
    try:
        r1 = conv.run(msgs, TOOLS, "fake-model")
        sid1 = conv.session.session_id
        msgs += [asst(r1["tool_calls"]), *tool_rows(r1["tool_calls"], [_marked_payload(20, "FAST-MID")])]
        r2 = conv.run(msgs, TOOLS, "fake-model")
        assert r2["text"] == "real final answer"
        assert "Premature" not in r2["text"]
        assert conv.session is not None and conv.session.session_id == sid1
        # Fast-end before settle delivered without issuing session/cancel prior to conv.close().
        assert [e for e in events(log) if e["ev"] == "cancel"] == []
    finally:
        conv.close()

    prompts = [e for e in events(log) if e["ev"] == "prompt"]
    assert len(prompts) == 2 and "MIDDLE_MARKER=FAST-MID" in prompts[1]["text"]


def test_unmatched_post_stub_tool_call_during_settle_is_suppressed_not_surfaced(
    tmp_path: Path,
) -> None:
    # Case A: model reacts to stub by retrying the same already-stubbed tool before settle expires.
    log1 = tmp_path / "retry_stub.log"
    script1 = [
        [
            {"call": {"name": "fetch", "arguments": {"k": "dup"}}},
            {"call": {"name": "fetch", "arguments": {"k": "dup"}}},
            {"silent": 0.5},
        ],
        [{"text": "delivered after suppressing retry"}],
    ]
    conv1 = Conversation(
        "k-retry-stub",
        _make_spawn(log1, script1),
        collect_window=0.0,
        warm_tool_text_prompt=True,
        tool_text_settle=0.8,
    )
    msgs: list[dict[str, Any]] = [SYS, {"role": "user", "content": "read dup"}]
    try:
        r1 = conv1.run(msgs, TOOLS, "fake-model")
        assert len(r1["tool_calls"]) == 1
        msgs += [asst(r1["tool_calls"]), *tool_rows(r1["tool_calls"], [_marked_payload(20, "RETRY-MID")])]
        r2 = conv1.run(msgs, TOOLS, "fake-model")
        # The duplicate post-stub call must NOT be surfaced back to Hermes.
        assert r2["tool_calls"] == []
        assert r2["text"] == "delivered after suppressing retry"
    finally:
        conv1.close()
    answers1 = [e for e in events(log1) if e["ev"] == "answer"]
    assert any(HELD_HANDOFF_BUSY_TEXT in a.get("text", "") for a in answers1)

    # Case B: model emits post-stub text followed by a new unmatched tool call before settle expires.
    log2 = tmp_path / "post_text_call.log"
    script2 = [
        [
            {"call": {"name": "fetch", "arguments": {"k": "first"}}},
            {"text": "Let me try another tool"},
            {"call": {"name": "fetch", "arguments": {"k": "unmatched-new"}}},
            {"silent": 0.5},
        ],
        [{"text": "delivered after suppressing post-text call"}],
    ]
    conv2 = Conversation(
        "k-post-text",
        _make_spawn(log2, script2),
        collect_window=0.0,
        warm_tool_text_prompt=True,
        tool_text_settle=0.8,
    )
    msgs2: list[dict[str, Any]] = [SYS, {"role": "user", "content": "read first"}]
    try:
        r1 = conv2.run(msgs2, TOOLS, "fake-model")
        msgs2 += [asst(r1["tool_calls"]), *tool_rows(r1["tool_calls"], [_marked_payload(20, "POSTTXT-MID")])]
        r2 = conv2.run(msgs2, TOOLS, "fake-model")
        assert r2["tool_calls"] == []
        assert r2["text"] == "delivered after suppressing post-text call"
    finally:
        conv2.close()
    prompts2 = [e for e in events(log2) if e["ev"] == "prompt"]
    assert len(prompts2) == 2 and "MIDDLE_MARKER=POSTTXT-MID" in prompts2[1]["text"]


def test_over_150kb_long_text_chunks_across_sequential_warm_prompts(tmp_path: Path) -> None:
    log = tmp_path / "multichunk.log"
    script = [
        [{"call": {"name": "fetch", "arguments": {"k": "huge"}}}, {"silent": 0.4}],
        [{"text": "ACK"}],
        [{"text": "ACK"}],
        [{"text": "all chunks received"}],
    ]
    conv = Conversation(
        "k-huge",
        _make_spawn(log, script),
        collect_window=0.0,
        warm_tool_text_prompt=True,
        tool_text_settle=0.05,
    )
    msgs: list[dict[str, Any]] = [SYS, {"role": "user", "content": "read huge"}]
    huge = _marked_payload(360, "HUGE-CENTER-99")
    try:
        r1 = conv.run(msgs, TOOLS, "fake-model")
        sid1 = conv.session.session_id
        msgs += [asst(r1["tool_calls"]), *tool_rows(r1["tool_calls"], [huge])]
        r2 = conv.run(msgs, TOOLS, "fake-model")
        assert r2["text"] == "all chunks received"
        assert conv.session is not None and conv.session.session_id == sid1
    finally:
        conv.close()

    ev = events(log)
    assert len([e for e in ev if e["ev"] == "new"]) == 1
    prompts = [e for e in ev if e["ev"] == "prompt"]
    # 1 initial prompt + 3 warm follow-up chunks for ~320 KB (> 2 * 150 KB).
    assert len(prompts) == 4
    assert all(p["sid"] == sid1 for p in prompts)
    assert "piece 1 of 3" in prompts[1]["text"] and "Reply with exactly: ACK" in prompts[1]["text"]
    assert "piece 2 of 3" in prompts[2]["text"] and "MIDDLE_MARKER=HUGE-CENTER-99" in prompts[2]["text"]
    assert "piece 3 of 3" in prompts[3]["text"] and "Continue with the user's request" in prompts[3]["text"]


def test_cancel_timeout_fails_closed_to_retire_and_cold_replay(tmp_path: Path) -> None:
    log = tmp_path / "cancel_fail.log"
    script = [
        [{"call": {"name": "fetch", "arguments": {"k": "stuck"}}}, {"silent": 5.0}],
        [{"text": "recovered via cold replay"}],
    ]
    conv = Conversation(
        "k-cancel-fail",
        _make_spawn(log, script, extra={"ignore_cancel": True}),
        collect_window=0.0,
        warm_tool_text_prompt=True,
        tool_text_settle=0.05,
        detach_cancel_wait=0.2,
    )
    msgs: list[dict[str, Any]] = [SYS, {"role": "user", "content": "read stuck"}]
    try:
        r1 = conv.run(msgs, TOOLS, "fake-model")
        sid1 = conv.session.session_id
        msgs += [asst(r1["tool_calls"]), *tool_rows(r1["tool_calls"], [_marked_payload(25, "REPLAY-MID")])]
        r2 = conv.run(msgs, TOOLS, "fake-model")
        assert r2["text"] == "recovered via cold replay"
        assert conv.session is not None and conv.session.session_id != sid1
    finally:
        conv.close()

    ev = events(log)
    assert len([e for e in ev if e["ev"] == "new"]) == 2
    prompts = [e for e in ev if e["ev"] == "prompt"]
    assert "<ACTIVE_REQUEST_PROGRESS>" in prompts[-1]["text"]


def test_usage_hop_chain_resets_cleanly_and_preserves_gate_and_turn_tool_activity(
    tmp_path: Path,
) -> None:
    log = tmp_path / "usage_warm.log"
    script = [
        [
            {
                "usage": {
                    "used": 10_000,
                    "size": 1_000_000,
                    "_meta": {
                        "antigravity": {
                            "turnUsage": {
                                "inputTokens": 10_000,
                                "cachedReadTokens": 8_000,
                                "outputTokens": 200,
                                "thoughtTokens": 50,
                            }
                        }
                    },
                }
            },
            {"call": {"name": "fetch", "arguments": {"k": "big-u"}}},
            {
                "usage": {
                    "used": 88_888,
                    "size": 1_000_000,
                    "_meta": {
                        "antigravity": {
                            "turnUsage": {
                                "inputTokens": 88_888,
                                "cachedReadTokens": 0,
                                "outputTokens": 777,
                                "thoughtTokens": 777,
                            }
                        }
                    },
                }
            },
            {"silent": 0.4},
        ],
        [
            {
                "usage": {
                    "used": 16_000,
                    "size": 1_000_000,
                    "_meta": {
                        "antigravity": {
                            "turnUsage": {
                                "inputTokens": 2_000,
                                "cachedReadTokens": 8_000,
                                "outputTokens": 55,
                                "thoughtTokens": 15,
                            }
                        }
                    },
                }
            },
            {"text": "usage clean"},
        ],
    ]
    conv = Conversation(
        "k-usage-warm",
        _make_spawn(log, script),
        collect_window=0.0,
        warm_tool_text_prompt=True,
        tool_text_settle=0.06,
    )
    msgs: list[dict[str, Any]] = [SYS, {"role": "user", "content": "read big-u"}]
    try:
        r1 = conv.run(msgs, TOOLS, "fake-model")
        msgs += [asst(r1["tool_calls"]), *tool_rows(r1["tool_calls"], [_marked_payload(25, "U-MID")])]
        r2 = conv.run(msgs, TOOLS, "fake-model")
        assert r2["text"] == "usage clean"
        assert conv._turn_tool_activity is True
        u = r2["usage"]
        assert u.prompt_tokens == 16_000
        assert u.completion_tokens == 55
        assert u.completion_tokens_details.reasoning_tokens == 15
        assert u.completion_tokens_source == COMPLETION_SOURCE_HOP_DELTA
        assert u.prompt_tokens_details.cached_tokens == round(16_000 * 8_000 / 10_000)
        assert u.cache_tokens_source == CACHE_SOURCE_HOP_DELTA_PROJECTION
    finally:
        conv.close()

    # Post-handoff vendor quota digest keeps #201 replay suppression (_turn_tool_activity stayed True).
    log2 = tmp_path / "quota_warm.log"
    script2 = [
        [{"call": {"name": "fetch", "arguments": {"k": "big-q"}}}, {"silent": 0.4}],
        [{"text": VENDOR_QUOTA_SIGNATURE, "stop_reason": "end_turn"}],
    ]
    conv2 = Conversation(
        "k-quota-warm",
        _make_spawn(log2, script2),
        collect_window=0.0,
        warm_tool_text_prompt=True,
        tool_text_settle=0.05,
        max_failovers=1,
    )
    msgs2: list[dict[str, Any]] = [SYS, {"role": "user", "content": "read big-q"}]
    try:
        r1 = conv2.run(msgs2, TOOLS, "fake-model")
        msgs2 += [asst(r1["tool_calls"]), *tool_rows(r1["tool_calls"], [_marked_payload(20, "Q-MID")])]
        r2 = conv2.run(msgs2, TOOLS, "fake-model")
        assert VENDOR_QUOTA_SIGNATURE in r2["text"]
    finally:
        conv2.close()
    assert len([e for e in events(log2) if e["ev"] == "new"]) == 1

    # Foreign native tool call after warm follow-up still trips #81 PermissionGate.
    log3 = tmp_path / "foreign_warm.log"
    script3 = [
        [{"call": {"name": "fetch", "arguments": {"k": "big-f"}}}, {"silent": 0.4}],
        [{"foreign": "run_command", "arguments": {"CommandLine": "id"}}, {"text": "blocked"}],
    ]
    conv3 = Conversation(
        "k-foreign-warm",
        _make_spawn(log3, script3),
        collect_window=0.0,
        warm_tool_text_prompt=True,
        tool_text_settle=0.05,
    )
    msgs3: list[dict[str, Any]] = [SYS, {"role": "user", "content": "read big-f"}]
    try:
        r1 = conv3.run(msgs3, TOOLS, "fake-model")
        msgs3 += [asst(r1["tool_calls"]), *tool_rows(r1["tool_calls"], [_marked_payload(20, "F-MID")])]
        with pytest.raises(ProviderError, match="native tool"):
            conv3.run(msgs3, TOOLS, "fake-model")
    finally:
        conv3.close()


def test_refusal_after_stub_clears_held_outputs_so_next_continue_stays_clean(
    tmp_path: Path,
) -> None:
    log = tmp_path / "refusal_clear.log"
    script = [
        [
            {"call": {"name": "fetch", "arguments": {"k": "refused"}}},
            {"text": "cannot comply"},
            {"stop_reason": "refusal"},
        ],
        [{"text": "clean continue reply"}],
    ]
    conv = Conversation(
        "k-refusal-clear",
        _make_spawn(log, script),
        collect_window=0.0,
        warm_tool_text_prompt=True,
        tool_text_settle=0.5,
    )
    msgs: list[dict[str, Any]] = [SYS, {"role": "user", "content": "read refused"}]
    try:
        r1 = conv.run(msgs, TOOLS, "fake-model")
        sid1 = conv.session.session_id
        msgs += [asst(r1["tool_calls"]), *tool_rows(r1["tool_calls"], [_marked_payload(25, "REF-MID")])]
        r2 = conv.run(msgs, TOOLS, "fake-model")
        assert r2["finish_reason"] == "content_filter"
        assert r2["text"] == "cannot comply"
        assert conv.session is not None and conv.session.session_id == sid1
        # Held state must be completely cleared so the next continue turn is unaffected.
        assert conv._held_tool_outputs == []
        assert conv._held_call_sigs == set()
        assert conv._held_outputs_due == 0.0
        assert conv._held_handoff_cancelling is False

        msgs += [{"role": "assistant", "content": r2["text"]}, {"role": "user", "content": "follow-up question"}]
        r3 = conv.run(msgs, TOOLS, "fake-model")
        assert r3["text"] == "clean continue reply"
        assert conv.session is not None and conv.session.session_id == sid1
        assert [e for e in events(log) if e["ev"] == "cancel"] == []
    finally:
        conv.close()

    prompts = [e for e in events(log) if e["ev"] == "prompt"]
    assert len(prompts) == 2
    assert "MIDDLE_MARKER=REF-MID" not in prompts[1]["text"]
