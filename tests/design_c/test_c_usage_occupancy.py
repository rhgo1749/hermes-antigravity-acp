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

from ._support import SYS, TOOLS, make_conv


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