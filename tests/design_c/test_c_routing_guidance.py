"""Routing guidance rides the replay system band on every turn (#217, #244).

Declared sessions get the bridge-only note; zero-tool turns (the nested image-analysis shape)
get the no-tools note instead of silence. Render-level defaults stay byte-identical, and the
fail-closed foreign tripwire keeps firing on an empty declared set: guidance lowers occurrence
of native attempts; it never absorbs frames or relaxes #81."""

from antigravity_acp_mcp.conversation import (
    BRIDGE_TOOL_ROUTING_NOTE,
    NO_TOOLS_ROUTING_NOTE,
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


def test_zero_declared_set_gate_stays_fail_closed():
    """#244 canary shapes replayed against an empty declared set — every decision unchanged."""

    def fresh_gate():
        foreign: list = []
        return PermissionGate("hermes-testsrv", frozenset(), on_foreign_tool_call=foreign.append), foreign

    # P1: bare native in_progress fires immediately; the trailing failed frame is log-only noise
    gate, foreign = fresh_gate()
    gate.observe_update({"sessionUpdate": "tool_call_update", "toolCallId": "p1", "status": "in_progress",
                         "title": 'python3 -c "..."', "rawInput": {"command": "python3 -c"}})
    assert len(foreign) == 1 and foreign[0]["status"] == "in_progress"
    gate.observe_update({"sessionUpdate": "tool_call_update", "toolCallId": "p1", "status": "failed",
                         "title": 'python3 -c "..."'})
    assert len(foreign) == 1  # terminal failed adds no second fire; the turn is already cancelled

    # P2: MCP re-entry attempt on a zero-tool turn, meta-less in_progress fires immediately
    gate, foreign = fresh_gate()
    gate.observe_update({"sessionUpdate": "tool_call", "toolCallId": "p2", "status": "in_progress",
                         "title": "Run mcp_hostbridge_vision_analyze"})
    assert len(foreign) == 1

    # P2b: explicit-but-unverified _meta fails closed (suppression refuses it at :510 contract)
    gate, foreign = fresh_gate()
    gate.observe_update({"sessionUpdate": "tool_call", "toolCallId": "p2b", "status": "in_progress",
                         "title": "Run mcp_hostbridge_vision_analyze",
                         "_meta": {"is_mcp_tool_call": True,
                                   "mcp": {"server": "other-server", "tool": "vision_analyze"}}})
    assert len(foreign) == 1

    # C3: unapproved completed foreign frame stays fatal (#81 invariant preserved)
    gate, foreign = fresh_gate()
    gate.observe_update({"sessionUpdate": "tool_call", "toolCallId": "c3", "status": "completed",
                         "title": "rm -rf /tmp/x"})
    assert len(foreign) == 1


# ---- conversation-level conditionality ----------------------------------------

def _assert_no_tools_note_at_band_head(prompt_text: str) -> None:
    assert BRIDGE_TOOL_ROUTING_NOTE not in prompt_text
    band = prompt_text.find("<SYSTEM_INSTRUCTIONS>")
    head_ok = prompt_text.startswith("<SYSTEM_INSTRUCTIONS>\n" + NO_TOOLS_ROUTING_NOTE) or \
        (band >= 0 and prompt_text[band:].startswith("<SYSTEM_INSTRUCTIONS>\n" + NO_TOOLS_ROUTING_NOTE))
    assert head_ok, "no-tools note must ride at the head of the system band"


def test_zero_tool_turns_carry_no_tools_note(tmp_path):
    """#244: tools=None and tools=[] turns get the no-tools note (bridge note absent)."""
    for label, tools in (("none", None), ("empty", [])):
        sub = tmp_path / label
        sub.mkdir()
        conv, log = make_conv(sub, [[{"text": "done"}]])
        try:
            r = conv.run([SYS, U1], tools, "m")
            assert r["tool_calls"] == [] and r["text"] == "done"
            prompt_text = next(e for e in events(log) if e["ev"] == "prompt")["text"]
            _assert_no_tools_note_at_band_head(prompt_text)
            assert "SYS-MARK" in prompt_text  # the existing system text still rides
        finally:
            conv.close()


def test_zero_tool_nested_image_turn_carries_no_tools_note(tmp_path):
    """#244 production shape: nested image-analysis turn (inline image block, tools=[])."""
    tiny_png = ("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJ"
                "AAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg==")
    conv, log = make_conv(tmp_path, [[{"text": "done"}]])
    try:
        msgs = [{"role": "user", "content": [
            {"type": "text", "text": "read the attached screenshot"},
            {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{tiny_png}"}},
        ]}]
        r = conv.run(msgs, [], "m")
        assert r["tool_calls"] == [] and r["text"] == "done"
        prompt_text = next(e for e in events(log) if e["ev"] == "prompt")["text"]
        _assert_no_tools_note_at_band_head(prompt_text)
    finally:
        conv.close()


def test_guidance_present_when_tools_declared(tmp_path):
    conv, log = make_conv(tmp_path, [[{"text": "done"}]])
    try:
        r = conv.run([SYS, U1], TOOLS, "m")
        assert r["tool_calls"] == [] and r["text"] == "done"
        prompt_text = next(e for e in events(log) if e["ev"] == "prompt")["text"]
        assert BRIDGE_TOOL_ROUTING_NOTE in prompt_text
        assert NO_TOOLS_ROUTING_NOTE not in prompt_text
        assert "SYS-MARK" in prompt_text  # the existing system text still rides
    finally:
        conv.close()
