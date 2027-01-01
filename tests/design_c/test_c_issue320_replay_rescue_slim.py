"""Regression tests for oversized-unit cold-replay rescue & gentle tiered slimming (#320 Part 2)."""

from __future__ import annotations

import base64
from typing import Any

from antigravity_acp_mcp.conversation import (
    MAX_REPLAY_BYTES,
    MAX_REPLAY_SEGMENTS,
    _Images,
    render_delta,
    render_replay_prompts,
)

FENCE = "TOOL-OUTPUT-test320"


def _img(tag: str, mime: str = "image/png") -> dict[str, Any]:
    b64 = base64.b64encode(f"img-bytes-{tag}".encode("ascii")).decode("ascii")
    return {"type": "image_url", "image_url": {"url": f"data:{mime};base64,{b64}"}}


def _text_of(blocks: list[dict[str, Any]]) -> str:
    return "".join(b["text"] for b in blocks if b.get("type") == "text")


def _image_blocks(blocks: list[dict[str, Any]]) -> list[tuple[str, str]]:
    return [(b["mimeType"], b["data"]) for b in blocks if b.get("type") == "image"]


def _strip_part_header(text: str) -> str:
    if text.startswith("<CONTEXT PART "):
        return text.split("Reply with exactly: ACK\n\n", 1)[1]
    return text


def test_oversized_system_band_splits_across_priming_parts_and_keeps_all_history(caplog) -> None:
    """A >180 KB <SYSTEM_INSTRUCTIONS> block must split cleanly instead of evicting history to 0/N."""
    big_sys = "\n".join(f"SYS-LINE-{i:04d}: " + ("S" * 180) for i in range(1_200))
    assert len(big_sys.encode("utf-8")) > MAX_REPLAY_BYTES
    msgs: list[dict[str, Any]] = [
        {"role": "system", "content": big_sys},
        {"role": "user", "content": "EARLY_USER_MARKER: remember alpha-42"},
        {"role": "assistant", "content": "EARLY_ASST_MARKER: noted alpha-42"},
        {"role": "user", "content": "MID_USER_MARKER: also remember beta-99"},
        {"role": "assistant", "content": "MID_ASST_MARKER: noted beta-99"},
        {"role": "user", "content": "ACTIVE_MARKER: list both remembered codes"},
    ]
    with caplog.at_level("INFO", logger="antigravity_acp_mcp.conversation"):
        parts = render_replay_prompts(msgs, fence=FENCE)

    assert 2 <= len(parts) <= MAX_REPLAY_SEGMENTS
    for p in parts:
        assert len(_text_of(p).encode("utf-8")) <= MAX_REPLAY_BYTES

    joined = "".join(_strip_part_header(_text_of(p)) for p in parts)
    assert "SYS-LINE-0000:" in joined and "SYS-LINE-1199:" in joined
    assert "EARLY_USER_MARKER: remember alpha-42" in joined
    assert "EARLY_ASST_MARKER: noted alpha-42" in joined
    assert "MID_USER_MARKER: also remember beta-99" in joined
    assert "MID_ASST_MARKER: noted beta-99" in joined
    assert "ACTIVE_MARKER: list both remembered codes" in _text_of(parts[-1])
    assert "acp-mcp replay rescued:" in caplog.text


def test_oversized_system_band_rescue_preserves_issue305_tool_images_and_numbering() -> None:
    """Oversized system band + historical image + final tool-result image (#305) keep exact numbering & order."""
    big_sys = "\n".join(f"RULE-{i:04d}: " + ("R" * 180) for i in range(1_200))
    hist_img = _img("hist-1", "image/png")
    tool_img_1 = _img("tool-1", "image/webp")
    tool_img_2 = _img("tool-2", "image/jpeg")
    next_img = _img("delta-next", "image/png")

    msgs: list[dict[str, Any]] = [
        {"role": "system", "content": big_sys},
        {"role": "user", "content": [{"type": "text", "text": "older visual"}, hist_img]},
        {"role": "assistant", "content": "noted older visual"},
        {"role": "user", "content": "inspect the two screenshots"},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {"id": "c1", "type": "function", "function": {"name": "capture", "arguments": "{}"}},
            ],
        },
        {
            "role": "tool",
            "tool_call_id": "c1",
            "content": [{"type": "text", "text": "captured two frames"}, tool_img_1, tool_img_2],
        },
    ]
    sink = _Images()
    parts = render_replay_prompts(msgs, sink, fence=FENCE)

    assert len(parts) >= 2
    # Priming parts stay strictly text-only; historical image is registered as [image #1] without attaching.
    assert all(b["type"] == "text" for p in parts[:-1] for b in p)
    assert "[image #1]" in "".join(_text_of(p) for p in parts[:-1])
    # Final part carries both tool images in exact order as #2 and #3.
    final_txt = _text_of(parts[-1])
    assert "[image #2]" in final_txt and "[image #3]" in final_txt
    assert final_txt.index("[image #2]") < final_txt.index("[image #3]")
    assert [m for m, _ in _image_blocks(parts[-1])] == ["image/webp", "image/jpeg"]
    # Subsequent delta continues cleanly at #4.
    delta = render_delta([{"role": "user", "content": [next_img]}], sink)
    assert "[image #4]" in _text_of(delta)
    assert [m for m, _ in _image_blocks(delta)] == ["image/png"]


def test_oversized_final_region_trims_only_final_and_keeps_history_intact() -> None:
    """When history exists and the final region alone exceeds budget, rescue keeps history in priming parts."""
    msgs: list[dict[str, Any]] = [
        {"role": "system", "content": "You are Hermes."},
        {"role": "user", "content": [{"type": "text", "text": "HIST_KEEP: prior turn"}, _img("prefix-1")]},
        {"role": "assistant", "content": "HIST_REPLY: prior answer"},
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "HUGE_FINAL_START " + ("Z" * 240_000)},
                _img("final-1", "image/jpeg"),
            ],
        },
    ]
    sink = _Images()
    parts = render_replay_prompts(msgs, sink, fence=FENCE)

    assert len(parts) >= 2
    priming = "".join(_strip_part_header(_text_of(p)) for p in parts[:-1])
    assert "HIST_KEEP: prior turn" in priming
    assert "HIST_REPLY: prior answer" in priming
    assert "[image #1]" in priming
    assert len(_text_of(parts[-1]).encode("utf-8")) <= MAX_REPLAY_BYTES
    # Final region was trimmed cleanly and prefix image #1 stayed registered so next delta starts >= #2.
    delta = render_delta([{"role": "user", "content": [_img("after-final")]}], sink)
    assert "[image #2]" in _text_of(delta) or "[image #3]" in _text_of(delta)


def test_gentle_tiered_slimming_starts_at_12kb_and_preserves_prose_images_and_recent_msgs(caplog) -> None:
    """Bulky old tool outputs above target slim gently at 12 KB first, keeping prose, images, and recent msgs intact."""
    msgs: list[dict[str, Any]] = [{"role": "system", "content": "SYS_KEEP_VERBATIM"}]
    # 20 old tool rounds with 35 KB outputs (~700 KB total > 550 KB target; at 12 KB each -> ~240 KB fits tier 1!)
    for i in range(20):
        content: Any = f"OLD_TOOL_HEAD_{i} " + ("T" * 35_000) + f" OLD_TOOL_TAIL_{i}"
        if i == 0:
            content = [{"type": "text", "text": content}, _img("old-tool-img", "image/webp")]
        msgs.extend([
            {"role": "user", "content": f"USER_PROSE_{i}: keep this exact sentence"},
            {
                "role": "assistant",
                "content": f"ASST_PROSE_{i}: keep this exact reply",
                "tool_calls": [
                    {"id": f"tc-{i}", "type": "function", "function": {"name": "read_log", "arguments": f'{{"i":{i}}}'}},
                ],
            },
            {"role": "tool", "tool_call_id": f"tc-{i}", "content": content},
        ])
    # Recent protected tool output (inside last 12 messages) must stay 100% verbatim even at 25 KB.
    recent_payload = "RECENT_HEAD " + ("R" * 25_000) + " RECENT_MID_CHECK " + ("R" * 5_000) + " RECENT_TAIL"
    msgs.extend([
        {"role": "user", "content": "check recent"},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [{"id": "tc-recent", "type": "function", "function": {"name": "read_log", "arguments": "{}"}}],
        },
        {"role": "tool", "tool_call_id": "tc-recent", "content": recent_payload},
        {"role": "user", "content": "final question"},
    ])

    with caplog.at_level("INFO", logger="antigravity_acp_mcp.conversation"):
        parts = render_replay_prompts(msgs, fence=FENCE)

    joined = "".join(_strip_part_header(_text_of(p)) for p in parts)
    assert "tier=12000/8000" in caplog.text
    assert "SYS_KEEP_VERBATIM" in joined
    assert "USER_PROSE_0: keep this exact sentence" in joined
    assert "ASST_PROSE_0: keep this exact reply" in joined
    assert "OLD_TOOL_HEAD_0" in joined and "OLD_TOOL_TAIL_0" in joined
    assert "[image #1]" in joined  # inline image block inside slimmed old tool row preserved
    assert "RECENT_MID_CHECK" in joined  # protected newest messages untouched verbatim
    for p in parts:
        assert len(_text_of(p).encode("utf-8")) <= MAX_REPLAY_BYTES
