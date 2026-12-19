"""Issue #219 engine behaviour: gated occupancy anchor promotion and fallback.

Parked-MCP lane (``make_conv`` harness drives the real conversation engine).
The Replay engine's identical wiring is pinned by the S4-shaped e2e test in
``tests/test_fake_acp_e2e.py`` plus the single-owner binding/identity scan in
``tests/test_usage_contract_single_owner.py`` — both engines build usage ONLY
through ``parked/usage_contract.py``.

Measured basis: unified-CLI 1.5.29 two-turn isolated unit probe — hop deltas of
``used`` track tokens (single-request context occupancy), so the LAST frame
passing every contract gate promotes to the prompt side with provenance; every
ungated shape falls back to the adapter-local estimate unchanged (#102 cutoff).
"""

from ._support import SYS, TOOLS, asst, make_conv, tool_rows


def _run(tmp_path, steps):
    from antigravity_acp_mcp.client import _completion
    conv, _ = make_conv(tmp_path, [steps])
    try:
        r = conv.run([SYS, {"role": "user", "content": "q"}], TOOLS, "m")
        return _completion(r, "m")
    finally:
        conv.close()


def test_promoted_anchor_is_last_valid_frame_with_provenance(tmp_path):
    """Multi-hop measured semantics (issue #219 step-0 probe): gentle occupancy
    growth, last valid frame wins; the marker distinguishes it from estimates."""
    from antigravity_acp_mcp.usage_contract import PROMPT_SOURCE_USAGE_UPDATE
    c = _run(tmp_path, [
        {"usage": {"used": 0, "size": 1_048_576}},          # first-frame zero — skipped
        {"usage": {"used": 1200, "size": 1_048_576}},
        {"usage": {"used": 45_000, "size": 1_048_576}},     # last valid anchor
        {"text": "hi"},
    ])
    u = c.usage
    assert u is not None
    assert u.prompt_tokens == 45_000
    assert u.prompt_tokens_source == PROMPT_SOURCE_USAGE_UPDATE
    assert u.estimated is True


def test_invalid_after_valid_keeps_the_anchor(tmp_path):
    from antigravity_acp_mcp.usage_contract import PROMPT_SOURCE_USAGE_UPDATE
    c = _run(tmp_path, [
        {"usage": {"used": 45_000, "size": 1_048_576}},
        {"usage": {"used": 9_000_000, "size": 1_048_576}},  # over window — ignored
        {"text": "hi"},
    ])
    u = c.usage
    assert u.prompt_tokens == 45_000
    assert u.prompt_tokens_source == PROMPT_SOURCE_USAGE_UPDATE


def test_zero_only_frames_fall_back_to_local_estimate(tmp_path):
    from antigravity_acp_mcp.usage_contract import PROMPT_SOURCE_LOCAL_ESTIMATE, estimate_tokens
    c = _run(tmp_path, [
        {"usage": {"used": 0, "size": 1_048_576}},
        {"text": "hi"},
    ])
    u = c.usage
    assert u.prompt_tokens_source == PROMPT_SOURCE_LOCAL_ESTIMATE
    assert u.completion_tokens == estimate_tokens("hi")
    assert u.prompt_tokens != 0  # the local estimate prices the sent transcript


def test_over_window_only_frames_fall_back_to_local_estimate(tmp_path):
    from antigravity_acp_mcp.usage_contract import PROMPT_SOURCE_LOCAL_ESTIMATE
    c = _run(tmp_path, [
        {"usage": {"used": 5_000_000, "size": 1_048_576}},
        {"text": "hi"},
    ])
    u = c.usage
    assert u.prompt_tokens_source == PROMPT_SOURCE_LOCAL_ESTIMATE
    assert u.prompt_tokens != 5_000_000


def test_no_frames_falls_back_to_local_estimate(tmp_path):
    from antigravity_acp_mcp.usage_contract import PROMPT_SOURCE_LOCAL_ESTIMATE
    c = _run(tmp_path, [{"text": "hi"}])
    u = c.usage
    assert u.prompt_tokens_source == PROMPT_SOURCE_LOCAL_ESTIMATE
    assert u.estimated is True


def test_prompt_result_breakdown_never_anchors_even_huge(tmp_path):
    """#102 invariant survives the revision: the result breakdown (per-turn
    consumption sum) seeds nothing; without frames the estimate stays local."""
    from antigravity_acp_mcp.usage_contract import PROMPT_SOURCE_LOCAL_ESTIMATE, estimate_tokens
    c = _run(tmp_path, [
        {"result_usage": {"inputTokens": 0, "outputTokens": 306, "thoughtTokens": 17_000,
                          "totalTokens": 878_835, "cachedReadTokens": 861_529}},
        {"text": "hi"},
    ])
    u = c.usage
    assert u.prompt_tokens_source == PROMPT_SOURCE_LOCAL_ESTIMATE
    assert u.completion_tokens == estimate_tokens("hi")
    assert u.prompt_tokens not in {878_835, 861_529, 17_000, 306, 0}


def test_telemetry_channel_keeps_its_own_copy(tmp_path):
    """Promotion does not replace the observation channel: frames stay scoped
    non-billing telemetry exactly as before (#219 adds provenance, removes nothing)."""
    c = _run(tmp_path, [
        {"usage": {"used": 45_000, "size": 1_048_576}},
        {"text": "hi"},
    ])
    obs = c.antigravity_usage_observations
    assert obs["used"] == 45_000 and obs["size"] == 1_048_576
    assert obs["is_billing_usage"] is False
    assert obs["scope"] == "unverified_server_semantics"


def _resume(messages, result, tool_text):
    calls = result["tool_calls"]
    return [*messages, asst(calls), *tool_rows(calls, [tool_text] * len(calls))]


def _run_seeded(conv, messages):
    handle = conv.begin(messages, TOOLS, "fake-model-a")
    conv._sent_est = 547_000
    return conv.finish(handle)


def test_resume_held_rebases_stale_local_estimate(tmp_path):
    from antigravity_acp_mcp.usage_contract import estimate_tokens

    anchor = 72_414
    conv, _ = make_conv(tmp_path, [[
        {"usage": {"used": anchor, "size": 1_048_576}},
        {"text": "a"},
        {"call": {"name": "fetch", "arguments": {}}},
        {"text": "b"},
    ]])
    try:
        messages = [SYS, {"role": "user", "content": "q"}]
        first = _run_seeded(conv, messages)
        assert len(first["tool_calls"]) == 1
        first_output = first["usage"].completion_tokens

        messages = _resume(messages, first, "x")
        second = conv.run(messages, TOOLS, "fake-model-a")
        assert second["usage"].prompt_tokens == anchor + first_output + estimate_tokens("x")
        assert second["usage"].prompt_tokens < 100_000
    finally:
        conv.close()


def test_consecutive_resume_hops_accumulate_each_delta_once(tmp_path):
    from antigravity_acp_mcp.usage_contract import estimate_tokens

    anchor = 72_414
    conv, _ = make_conv(tmp_path, [[
        {"usage": {"used": anchor, "size": 1_048_576}},
        {"text": "a"},
        {"call": {"name": "fetch", "arguments": {}}},
        {"text": "b"},
        {"call": {"name": "fetch", "arguments": {"k": "2"}}},
        {"text": "c"},
    ]])
    try:
        messages = [SYS, {"role": "user", "content": "q"}]
        first = _run_seeded(conv, messages)
        first_output = first["usage"].completion_tokens

        messages = _resume(messages, first, "x")
        second = conv.run(messages, TOOLS, "fake-model-a")
        second_output = second["usage"].completion_tokens
        assert second["usage"].prompt_tokens == anchor + first_output + estimate_tokens("x")

        messages = _resume(messages, second, "y")
        third = conv.run(messages, TOOLS, "fake-model-a")
        assert third["usage"].prompt_tokens == (
            anchor + first_output + estimate_tokens("x") + second_output + estimate_tokens("y")
        )
    finally:
        conv.close()


def test_continue_without_frame_uses_rebased_fallback(tmp_path):
    from antigravity_acp_mcp.usage_contract import estimate_tokens

    anchor = 72_414
    conv, _ = make_conv(tmp_path, [
        [
            {"usage": {"used": anchor, "size": 1_048_576}},
            {"text": "a"},
        ],
        [{"text": "b"}],
    ])
    try:
        messages = [SYS, {"role": "user", "content": "q"}]
        first = _run_seeded(conv, messages)
        first_output = first["usage"].completion_tokens

        messages = [
            *messages,
            {"role": "assistant", "content": first["text"]},
            {"role": "user", "content": "next"},
        ]
        second = conv.run(messages, TOOLS, "fake-model-a")
        assert second["usage"].prompt_tokens == (
            anchor + first_output + estimate_tokens("next")
        )
    finally:
        conv.close()


def test_invalid_and_ungated_frames_do_not_rebase_local_counters(tmp_path):
    from antigravity_acp_mcp.conversation import Conversation

    conv = Conversation("k", lambda *_args: None, cwd=str(tmp_path))
    try:
        frames = [
            {"sessionUpdate": "usage_update", "used": 9_000_000, "size": 1_048_576},
            {"sessionUpdate": "usage_update", "used": 0, "size": 1_048_576},
            {"sessionUpdate": "usage_update", "used": -1, "size": 1_048_576},
        ]
        for frame in frames:
            conv._sent_est = 547_000
            conv._gen_output_est = 17
            conv._occupancy_anchor = None
            conv._observe_usage_frame(frame)
            assert conv._sent_est == 547_000
            assert conv._gen_output_est == 17
            assert conv._occupancy_anchor is None
    finally:
        conv.close()


def test_rounded_zero_anchor_does_not_rebase_local_counters(tmp_path):
    from antigravity_acp_mcp.conversation import Conversation

    conv = Conversation("k", lambda *_args: None, cwd=str(tmp_path))
    try:
        conv._sent_est = 547_000
        conv._gen_output_est = 17
        conv._gen_output_fold_base = 5
        conv._occupancy_anchor = None
        conv._observe_usage_frame({"sessionUpdate": "usage_update", "used": 0.1, "size": 1})
        assert conv._sent_est == 547_000
        assert conv._gen_output_est == 17
        assert conv._gen_output_fold_base == 5
        # The existing #219 gate still returns the rounded value; only fallback
        # rebasing is suppressed for a zero baseline.
        assert conv._occupancy_anchor == 0
    finally:
        conv.close()


def test_late_frame_from_retired_generation_does_not_rebase_new_counters(tmp_path):
    import queue
    import threading

    from antigravity_acp_mcp.conversation import Conversation

    class OldSession:
        def __init__(self):
            self.session_id = "old-session"
            self.updates = queue.Queue()
            self.entered = threading.Event()
            self.release = threading.Event()

        def drain_usage(self, seal=False):
            self.entered.set()
            assert self.release.wait(timeout=5)
            frame = {"sessionUpdate": "usage_update", "used": 77, "size": 1_048_576}
            return 0, [(frame, "old-binding", "fake-model-a", self.session_id, 0)]

    old = OldSession()
    conv = Conversation("k", lambda *_args: None, cwd=str(tmp_path))
    conv.session = old
    conv.gen = 1
    conv._sent_est = 4
    conv._gen_output_est = 0
    conv._occupancy_anchor = None
    conv._flush_usage = lambda entries: None
    worker = threading.Thread(target=conv._drain_updates, args=(1,))
    try:
        worker.start()
        assert old.entered.wait(timeout=5)
        with conv.lock:
            conv.gen = 2
            conv.session = None
            conv._sent_est = 4
            conv._gen_output_est = 0
            conv._occupancy_anchor = None
        old.release.set()
        worker.join(timeout=5)
        assert not worker.is_alive()
        assert conv._sent_est == 4
        assert conv._gen_output_est == 0
        assert conv._occupancy_anchor is None
    finally:
        old.release.set()
        worker.join(timeout=5)
        conv.session = None
        conv.close()


def test_late_text_from_retired_generation_does_not_enter_new_counters(tmp_path):
    import queue
    import threading

    from antigravity_acp_mcp.conversation import Conversation

    class BlockingUpdates:
        def __init__(self):
            self.items = [
                {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "STALE"}},
                {"sessionUpdate": "agent_thought_chunk", "content": {"type": "text", "text": "STALE_THINK"}},
            ]
            self.index = 0
            self.entered = threading.Event()
            self.release = threading.Event()

        def get_nowait(self):
            if self.index >= len(self.items):
                raise queue.Empty
            if self.index == 0:
                self.entered.set()
                assert self.release.wait(timeout=5)
            item = self.items[self.index]
            self.index += 1
            return item

    class OldSession:
        def __init__(self):
            self.session_id = "old-session"
            self.updates = BlockingUpdates()

        def drain_usage(self, seal=False):
            return 0, []

    old = OldSession()
    conv = Conversation("k", lambda *_args: None, cwd=str(tmp_path))
    conv.session = old
    conv.gen = 1
    conv.text = ["keep"]
    conv.reasoning = ["keep-thought"]
    worker = threading.Thread(target=conv._drain_updates, args=(1,))
    try:
        worker.start()
        assert old.updates.entered.wait(timeout=5)
        with conv.lock:
            conv.gen = 2
            conv.session = None
        old.updates.release.set()
        worker.join(timeout=5)
        assert not worker.is_alive()
        assert conv.text == ["keep"]
        assert conv.reasoning == ["keep-thought"]
    finally:
        old.updates.release.set()
        worker.join(timeout=5)
        conv.session = None
        conv.close()


def test_frame_on_resumed_hop_overrides_anchor_without_double_counting(tmp_path):
    from antigravity_acp_mcp.usage_contract import estimate_tokens

    first_anchor = 72_414
    resumed_anchor = 80_000
    conv, _ = make_conv(tmp_path, [[
        {"usage": {"used": first_anchor, "size": 1_048_576}},
        {"text": "a"},
        {"call": {"name": "fetch", "arguments": {}}},
        {"usage": {"used": resumed_anchor, "size": 1_048_576}},
        {"text": "b"},
        {"call": {"name": "fetch", "arguments": {"k": "2"}}},
        {"text": "c"},
    ]])
    try:
        messages = [SYS, {"role": "user", "content": "q"}]
        first = _run_seeded(conv, messages)

        messages = _resume(messages, first, "x")
        second = conv.run(messages, TOOLS, "fake-model-a")
        assert second["usage"].prompt_tokens == resumed_anchor
        second_output = second["usage"].completion_tokens

        messages = _resume(messages, second, "y")
        third = conv.run(messages, TOOLS, "fake-model-a")
        assert third["usage"].prompt_tokens == (
            resumed_anchor + second_output + estimate_tokens("y")
        )
    finally:
        conv.close()


def test_checkpoint_restore_preserves_rebased_fallback(tmp_path):
    from antigravity_acp_mcp.usage_contract import estimate_tokens
    from antigravity_acp_mcp.usage_store import load_parked_checkpoint

    anchor = 72_414
    store = tmp_path / "parked-sessions.json"
    script = [
        [
            {"usage": {"used": anchor, "size": 1_048_576}},
            {"text": "a"},
        ],
        [{"text": "b"}],
    ]
    options = {
        "behaviour_extra": {"session_resume": True},
        "resume_store_path": store,
        "resume_scope": "scope",
    }
    first_conv, _ = make_conv(tmp_path, script, **options)
    try:
        messages = [SYS, {"role": "user", "content": "q"}]
        first = _run_seeded(first_conv, messages)
        first_output = first["usage"].completion_tokens
        checkpoint = load_parked_checkpoint(store, "k1", expected_scope="scope", ttl_seconds=3600)
        assert checkpoint is not None
        assert checkpoint["sent_est"] == anchor
        assert checkpoint["gen_output_est"] == first_output
    finally:
        first_conv.close()

    second_conv, _ = make_conv(tmp_path, script, **options)
    try:
        messages = [
            *messages,
            {"role": "assistant", "content": first["text"]},
            {"role": "user", "content": "next"},
        ]
        second = second_conv.run(messages, TOOLS, "fake-model-a")
        assert second["usage"].prompt_tokens == (
            anchor + first_output + estimate_tokens("next")
        )
    finally:
        second_conv.close()
