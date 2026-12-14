"""Bridge-only routing guidance rides the replay system band when tools are declared (#217).

Pure-text turns keep byte-identical prompts, and the fail-closed foreign tripwire keeps firing:
the guidance lowers occurrence of native attempts; it never absorbs frames or relaxes #81."""

from antigravity_acp_mcp.conversation import (
    BRIDGE_TOOL_ROUTING_NOTE,
    render_replay,
    render_replay_prompts,
)
from antigravity_acp_mcp.permission import PermissionGate

from ._support import SYS, TOOLS, events, make_conv

FENCE = "TOOL-OUTPUT-guid001"
U1 = {"role": "user", "content": "check a and b"}


def text_of(part):
    return "".join(b["text"] for b in part if b["type"] == "text")


# ---- render-level contract ----------------------------------------------------

def test_note_rides_at_head_of_system_band():
    blocks = render_replay([SYS, U1], fence=FENCE, routing_note=BRIDGE_TOOL_ROUTING_NOTE)
    text = text_of(blocks)
    assert BRIDGE_TOOL_ROUTING_NOTE in text
    band_start = text.index("<SYSTEM_INSTRUCTIONS>")
    assert text.startswith("<SYSTEM_INSTRUCTIONS>\n" + BRIDGE_TOOL_ROUTING_NOTE) or \
        text[band_start:].startswith("<SYSTEM_INSTRUCTIONS>\n" + BRIDGE_TOOL_ROUTING_NOTE)


def test_no_note_by_default_and_existing_band_shape_unchanged():
    text = text_of(render_replay([SYS, U1], fence=FENCE))
    assert BRIDGE_TOOL_ROUTING_NOTE not in text
    # the historical band shape (system message text directly inside) is untouched
    assert "<SYSTEM_INSTRUCTIONS>\nYou are Hermes. SYS-MARK" in text


def test_prompts_pass_note_through_single_part():
    prompts = render_replay_prompts([SYS, U1], fence=FENCE, routing_note=BRIDGE_TOOL_ROUTING_NOTE)
    assert len(prompts) == 1
    assert BRIDGE_TOOL_ROUTING_NOTE in text_of(prompts[0])
    plain = render_replay_prompts([SYS, U1], fence=FENCE)
    assert BRIDGE_TOOL_ROUTING_NOTE not in text_of(plain[0])


def test_successive_replays_stay_byte_identical_with_note():
    msgs = [SYS, U1]
    a = text_of(render_replay(msgs, fence=FENCE, routing_note=BRIDGE_TOOL_ROUTING_NOTE))
    b = text_of(render_replay(msgs, fence=FENCE, routing_note=BRIDGE_TOOL_ROUTING_NOTE))
    assert a == b


def test_segmented_path_carries_note_once():
    msgs = [SYS]
    for i in range(6):
        msgs.append({"role": "user", "content": f"round {i}: " + "界" * 9000})
        msgs.append({"role": "assistant", "content": "a" * 27000})
    msgs.append({"role": "user", "content": "give the final answer"})
    parts = render_replay_prompts(msgs, fence=FENCE, routing_note=BRIDGE_TOOL_ROUTING_NOTE)
    assert len(parts) > 1  # segmentation engaged (same scale as the segmented-replay suite)
    joined = "\n".join(text_of(p) for p in parts)
    assert joined.count(BRIDGE_TOOL_ROUTING_NOTE) == 1


# ---- fail-closed gate stays a backstop ----------------------------------------

def test_foreign_tripwire_still_fires():
    foreign: list = []
    gate = PermissionGate("hermes-testsrv", frozenset({"fetch"}), on_foreign_tool_call=foreign.append)
    gate.observe_update({"sessionUpdate": "tool_call", "kind": "execute", "status": "completed",
                         "title": "echo native-attempt", "toolCallId": "c1"})
    assert len(foreign) == 1  # guidance never absorbs frames: the #81 invariant is untouched


# ---- conversation-level conditionality ----------------------------------------

def test_guidance_present_when_tools_declared(tmp_path):
    conv, log = make_conv(tmp_path, [[{"text": "done"}]])
    try:
        r = conv.run([SYS, U1], TOOLS, "m")
        assert r["tool_calls"] == [] and r["text"] == "done"
        prompt_text = next(e for e in events(log) if e["ev"] == "prompt")["text"]
        assert BRIDGE_TOOL_ROUTING_NOTE in prompt_text
        assert "SYS-MARK" in prompt_text  # the existing system text still rides
    finally:
        conv.close()


def test_guidance_absent_for_pure_text_turn(tmp_path):
    conv, log = make_conv(tmp_path, [[{"text": "done"}]])
    try:
        r = conv.run([SYS, U1], None, "m")
        assert r["tool_calls"] == [] and r["text"] == "done"
        prompt_text = next(e for e in events(log) if e["ev"] == "prompt")["text"]
        assert BRIDGE_TOOL_ROUTING_NOTE not in prompt_text
        assert "SYS-MARK" in prompt_text
    finally:
        conv.close()
