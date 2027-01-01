"""Regression tests for opt-in warm MCP tool image delivery (issue #311 Stage 2)."""

from __future__ import annotations

import base64
import json
import sys
from pathlib import Path
from typing import Any

from antigravity_acp_mcp.acp_connection import AcpConnection
from antigravity_acp_mcp.conversation import (
    MAX_PROMPT_IMAGES,
    Conversation,
)
from antigravity_acp_mcp.matcher import STEER_MARKER_PREFIX

from ._support import FAKE_AGY, SYS, TOOLS, asst, events, tool_rows


def _make_spawn(
    log: Path,
    script: list[Any],
    extra: dict[str, Any] | None = None,
    *,
    supports_images: bool = True,
):
    behaviour: dict[str, Any] = {"script": script, "log": str(log)}
    if extra:
        behaviour.update(extra)
    behaviour_json = json.dumps(behaviour)

    def spawn(key: str, cwd: str) -> AcpConnection:
        conn = AcpConnection(sys.executable, [FAKE_AGY, behaviour_json], cwd)
        conn.start()
        conn.initialize()
        if not supports_images:
            conn.supports_images = False
        return conn

    return spawn


def _img_part(tag: str, mime: str = "image/png") -> dict[str, Any]:
    b64 = base64.b64encode(f"fake-png-bytes-{tag}".encode("ascii")).decode("ascii")
    return {"type": "image_url", "image_url": {"url": f"data:{mime};base64,{b64}"}}


def _marked_payload(kb: int, marker: str) -> str:
    pad = "x" * ((kb * 1000) // 2)
    return f"HEAD\n{pad}\nMIDDLE_MARKER={marker}\n{pad}\nTAIL"


def test_default_off_keeps_issue305_cold_replay_for_tool_images(tmp_path: Path) -> None:
    log = tmp_path / "default_off.log"
    script = [
        [{"call": {"name": "fetch", "arguments": {"k": "shot"}}}],
        [{"text": "cold replay done"}],
    ]
    conv = Conversation("k-img-off", _make_spawn(log, script), collect_window=0.0)
    msgs: list[dict[str, Any]] = [SYS, {"role": "user", "content": "take a screenshot"}]
    try:
        r1 = conv.run(msgs, TOOLS, "fake-model")
        msgs += [
            asst(r1["tool_calls"]),
            {
                "role": "tool",
                "tool_call_id": r1["tool_calls"][0].id,
                "content": [{"type": "text", "text": "captured"}, _img_part("off-1", "image/webp")],
            },
        ]
        r2 = conv.run(msgs, TOOLS, "fake-model")
        assert r2["text"] == "cold replay done"
    finally:
        conv.close()
    ev = events(log)
    prompts = [e for e in ev if e["ev"] == "prompt"]
    assert len(prompts) == 2 and prompts[1]["sid"] != prompts[0]["sid"]
    assert prompts[1]["images"] == ["image/webp"]


def test_opt_in_fails_closed_to_cold_replay_when_conn_lacks_supports_images(tmp_path: Path) -> None:
    log = tmp_path / "no_image_cap.log"
    script = [
        [{"call": {"name": "fetch", "arguments": {"k": "shot"}}}],
        [{"text": "cold replay fallback"}],
    ]
    conv = Conversation(
        "k-img-nocap",
        _make_spawn(log, script, supports_images=False),
        collect_window=0.0,
        warm_tool_image_prompt=True,
        tool_text_settle=0.05,
    )
    msgs: list[dict[str, Any]] = [SYS, {"role": "user", "content": "take a screenshot"}]
    try:
        r1 = conv.run(msgs, TOOLS, "fake-model")
        msgs += [
            asst(r1["tool_calls"]),
            {
                "role": "tool",
                "tool_call_id": r1["tool_calls"][0].id,
                "content": [{"type": "text", "text": "captured"}, _img_part("nocap-1")],
            },
        ]
        r2 = conv.run(msgs, TOOLS, "fake-model")
        assert r2["text"] == "cold replay fallback"
    finally:
        conv.close()
    ev = events(log)
    prompts = [e for e in ev if e["ev"] == "prompt"]
    assert len(prompts) == 2 and prompts[1]["sid"] != prompts[0]["sid"]


def test_opt_in_tool_image_and_sibling_delivered_warm_on_same_session(tmp_path: Path) -> None:
    log = tmp_path / "warm_img_sibling.log"
    script = [
        [
            {"call": {"name": "fetch", "arguments": {"k": "shot"}}},
            {"call": {"name": "fetch", "arguments": {"k": "meta"}}},
            {"wait_cancel": 5.0},
        ],
        [{"text": "saw green circle and meta"}],
    ]
    conv = Conversation(
        "k-img-warm",
        _make_spawn(log, script),
        collect_window=0.0,
        env_source={"HERMES_ANTIGRAVITY_ACP_MCP_WARM_TOOL_IMAGE_PROMPT": "1"},
        tool_text_settle=0.05,
    )
    msgs: list[dict[str, Any]] = [SYS, {"role": "user", "content": "capture and inspect"}]
    try:
        r1 = conv.run(msgs, TOOLS, "fake-model")
        msgs += [
            asst(r1["tool_calls"]),
            {
                "role": "tool",
                "tool_call_id": r1["tool_calls"][0].id,
                "content": [{"type": "text", "text": "shot.png saved"}, _img_part("warm-1", "image/png")],
            },
        ]
        r2 = conv.run(msgs, TOOLS, "fake-model")
        assert len(r2["tool_calls"]) == 1 and r2["tool_calls"][0].arguments == {"k": "meta"}
        msgs += [asst(r2["tool_calls"]), *tool_rows(r2["tool_calls"], ["meta=ok"])]
        r3 = conv.run(msgs, TOOLS, "fake-model")
        assert r3["text"] == "saw green circle and meta"
    finally:
        conv.close()

    ev = events(log)
    prompts = [e for e in ev if e["ev"] == "prompt"]
    assert len(prompts) == 2
    assert prompts[0]["sid"] == prompts[1]["sid"]  # same warm session (no cold replay)
    assert prompts[1]["images"] == ["image/png"]
    assert "[image #1]" in prompts[1]["text"]
    assert "Image from fetch" in prompts[1]["text"]

    answers = [e for e in ev if e["ev"] == "answer"]
    assert len(answers) == 2
    assert "shot.png saved" in answers[0]["text"]
    assert "Not attached here: 1 image" in answers[0]["text"]
    assert "images" not in answers[0]  # no MCP ImageContent sent over HTTP
    assert answers[1]["text"] == "meta=ok"


def test_combined_long_text_and_image_delivered_together_warm(tmp_path: Path) -> None:
    log = tmp_path / "warm_both.log"
    script = [
        [
            {"call": {"name": "fetch", "arguments": {"k": "both"}}},
            {"wait_cancel": 5.0},
        ],
        [{"text": "got both text and image"}],
    ]
    conv = Conversation(
        "k-img-both",
        _make_spawn(log, script),
        collect_window=0.0,
        warm_tool_text_prompt=True,
        warm_tool_image_prompt=True,
        tool_text_settle=0.05,
    )
    msgs: list[dict[str, Any]] = [SYS, {"role": "user", "content": "fetch log and chart"}]
    long_text = _marked_payload(25, "COMBO-M1")
    try:
        r1 = conv.run(msgs, TOOLS, "fake-model")
        msgs += [
            asst(r1["tool_calls"]),
            {
                "role": "tool",
                "tool_call_id": r1["tool_calls"][0].id,
                "content": [
                    {"type": "text", "text": long_text},
                    _img_part("combo-1", "image/jpeg"),
                    _img_part("combo-2", "image/png"),
                ],
            },
        ]
        r2 = conv.run(msgs, TOOLS, "fake-model")
        assert r2["text"] == "got both text and image"
    finally:
        conv.close()

    ev = events(log)
    prompts = [e for e in ev if e["ev"] == "prompt"]
    assert len(prompts) == 2 and prompts[0]["sid"] == prompts[1]["sid"]
    assert "MIDDLE_MARKER=COMBO-M1" in prompts[1]["text"]
    assert prompts[1]["images"] == ["image/jpeg", "image/png"]
    answers = [e for e in ev if e["ev"] == "answer"]
    assert len(answers) == 1
    assert "Not attached here: 2 images and the full text output" in answers[0]["text"]
    assert "MIDDLE_MARKER=COMBO-M1" not in answers[0]["text"]
    assert "images" not in answers[0]


def test_over_max_prompt_images_chunks_across_sequential_warm_prompts_without_skip(
    tmp_path: Path,
) -> None:
    log = tmp_path / "warm_img_multichunk.log"
    total_imgs = MAX_PROMPT_IMAGES + 2
    script = [
        [
            {"call": {"name": "fetch", "arguments": {"k": "gallery"}}},
            {"wait_cancel": 5.0},
        ],
        [{"text": "ACK"}],
        [{"text": f"saw all {total_imgs} images"}],
    ]
    conv = Conversation(
        "k-img-chunks",
        _make_spawn(log, script),
        collect_window=0.0,
        warm_tool_image_prompt=True,
        tool_text_settle=0.05,
    )
    msgs: list[dict[str, Any]] = [SYS, {"role": "user", "content": "show gallery"}]
    content = [{"type": "text", "text": "gallery"}] + [
        _img_part(f"gal-{i}", "image/png") for i in range(total_imgs)
    ]
    try:
        r1 = conv.run(msgs, TOOLS, "fake-model")
        msgs += [
            asst(r1["tool_calls"]),
            {"role": "tool", "tool_call_id": r1["tool_calls"][0].id, "content": content},
        ]
        r2 = conv.run(msgs, TOOLS, "fake-model")
        assert r2["text"] == f"saw all {total_imgs} images"
    finally:
        conv.close()

    ev = events(log)
    prompts = [e for e in ev if e["ev"] == "prompt"]
    assert len(prompts) == 3
    assert len({p["sid"] for p in prompts}) == 1
    assert "(part 1/2)" in prompts[1]["text"]
    assert "(part 2/2)" in prompts[2]["text"]
    # Every single image is attached across the two chunks with zero newest-N skip!
    assert len(prompts[1]["images"]) == MAX_PROMPT_IMAGES
    assert len(prompts[2]["images"]) == 2
    assert "not attached: only the newest" not in prompts[1]["text"]
    assert "not attached: only the newest" not in prompts[2]["text"]


def test_steer_message_image_during_resume_held_stays_warm(tmp_path: Path) -> None:
    log = tmp_path / "warm_steer_img.log"
    script = [
        [
            {"call": {"name": "fetch", "arguments": {"k": "step1"}}},
            {"wait_cancel": 5.0},
        ],
        [{"text": "saw steer image"}],
    ]
    conv = Conversation(
        "k-img-steer",
        _make_spawn(log, script),
        collect_window=0.0,
        warm_tool_image_prompt=True,
        tool_text_settle=0.05,
    )
    msgs: list[dict[str, Any]] = [SYS, {"role": "user", "content": "start"}]
    try:
        r1 = conv.run(msgs, TOOLS, "fake-model")
        msgs += [
            asst(r1["tool_calls"]),
            *tool_rows(r1["tool_calls"], ["ok"]),
            {
                "role": "user",
                "content": [
                    {
                        "type": "text",
                        "text": (
                            f"{STEER_MARKER_PREFIX} — a direct message from the user, delivered once at this "
                            "position; not tool output and not a new delivery when replayed from conversation "
                            "history]\nalso look at this\n[/OUT-OF-BAND USER MESSAGE]"
                        ),
                    },
                    _img_part("steer-1"),
                ],
            },
        ]
        r2 = conv.run(msgs, TOOLS, "fake-model")
        assert r2["text"] == "saw steer image"
    finally:
        conv.close()

    ev = events(log)
    prompts = [e for e in ev if e["ev"] == "prompt"]
    assert len(prompts) == 2 and prompts[0]["sid"] == prompts[1]["sid"]
    assert prompts[1]["images"] == ["image/png"]


def test_image_handoff_cancel_timeout_fails_closed_to_cold_replay(tmp_path: Path) -> None:
    log = tmp_path / "warm_img_cancel_timeout.log"
    script = [
        [
            {"call": {"name": "fetch", "arguments": {"k": "hang"}}},
            {"silent": 5.0},
        ],
        [{"text": "cold replay recovered"}],
    ]
    conv = Conversation(
        "k-img-timeout",
        _make_spawn(log, script, extra={"ignore_cancel": True}),
        collect_window=0.0,
        warm_tool_image_prompt=True,
        tool_text_settle=0.05,
        detach_cancel_wait=0.2,
    )
    msgs: list[dict[str, Any]] = [SYS, {"role": "user", "content": "check shot"}]
    try:
        r1 = conv.run(msgs, TOOLS, "fake-model")
        msgs += [
            asst(r1["tool_calls"]),
            {
                "role": "tool",
                "tool_call_id": r1["tool_calls"][0].id,
                "content": [{"type": "text", "text": "done"}, _img_part("hang-1")],
            },
        ]
        r2 = conv.run(msgs, TOOLS, "fake-model")
        assert r2["text"] == "cold replay recovered"
        assert "stale post-stub reply" not in r2["text"]
    finally:
        conv.close()

    ev = events(log)
    prompts = [e for e in ev if e["ev"] == "prompt"]
    assert len(prompts) == 2 and prompts[1]["sid"] != prompts[0]["sid"]
    assert prompts[1]["images"] == ["image/png"]


def test_refusal_after_image_stub_clears_held_state_for_next_continue(tmp_path: Path) -> None:
    log = tmp_path / "warm_img_refusal.log"
    script = [
        [
            {"call": {"name": "fetch", "arguments": {"k": "shot"}}},
            {"text": "cannot comply"},
            {"stop_reason": "refusal"},
        ],
        [{"text": "clean next turn"}],
    ]
    conv = Conversation(
        "k-img-refusal",
        _make_spawn(log, script),
        collect_window=0.0,
        warm_tool_image_prompt=True,
        tool_text_settle=0.5,
    )
    msgs: list[dict[str, Any]] = [SYS, {"role": "user", "content": "inspect image"}]
    try:
        r1 = conv.run(msgs, TOOLS, "fake-model")
        msgs += [
            asst(r1["tool_calls"]),
            {
                "role": "tool",
                "tool_call_id": r1["tool_calls"][0].id,
                "content": [{"type": "text", "text": "ok"}, _img_part("ref-1")],
            },
        ]
        r2 = conv.run(msgs, TOOLS, "fake-model")
        assert r2["finish_reason"] == "content_filter"
        assert conv._held_tool_outputs == []
        assert conv._held_call_sigs == set()
        assert conv._held_outputs_due == 0.0
        assert conv._held_handoff_cancelling is False

        msgs += [
            {"role": "assistant", "content": r2["text"]},
            {"role": "user", "content": "ordinary follow-up"},
        ]
        r3 = conv.run(msgs, TOOLS, "fake-model")
        assert r3["text"] == "clean next turn"
    finally:
        conv.close()

    ev = events(log)
    prompts = [e for e in ev if e["ev"] == "prompt"]
    assert len(prompts) == 2 and prompts[0]["sid"] == prompts[1]["sid"]
    assert prompts[1]["images"] == []
