"""Issue #222 engine behaviour: bounded cache-hit ratio projection (Parked-MCP lane).

The Replay engine's identical wiring is pinned by the S4-shaped e2e test in
``tests/test_fake_acp_e2e.py`` plus the single-owner binding/identity scan in
``tests/test_usage_contract_single_owner.py`` — both engines build usage ONLY
through ``parked/usage_contract.py``, and every gate decision lives there.

Harness basis: fake_agy injects ``result_usage`` steps into the session/prompt
RESULT (not a frame) and ``usage`` steps as usage_update frames, mirroring the
measured multi-hop shape — hop-sum consumption in the result alongside gated
occupancy frames during the turn.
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


MEASURED_INPUTS = {"inputTokens": 21_500, "cachedReadTokens": 44_500}


def test_anchor_plus_result_usage_projects_bounded_ratio(tmp_path):
    from antigravity_acp_mcp.usage_contract import (
        CACHE_SOURCE_RATIO_PROJECTION, PROMPT_SOURCE_USAGE_UPDATE)
    c = _run(tmp_path, [
        {"usage": {"used": 11_000, "size": 1_048_576}},   # gated anchor frame (#219)
        {"result_usage": dict(MEASURED_INPUTS)},           # hop-sum consumption result
        {"text": "hi"},
    ])
    u = c.usage
    assert u is not None
    # The prompt side is untouched by the projection (#102 invariant survives).
    assert u.prompt_tokens == 11_000
    assert u.prompt_tokens_source == PROMPT_SOURCE_USAGE_UPDATE
    assert u.estimated is True
    expected = round(11_000 * MEASURED_INPUTS["cachedReadTokens"]
                     / (MEASURED_INPUTS["inputTokens"] + MEASURED_INPUTS["cachedReadTokens"]))
    assert u.prompt_tokens_details.cached_tokens == expected
    assert u.cache_tokens_source == CACHE_SOURCE_RATIO_PROJECTION
    # Raw consumption sums never surface: the projected value is bounded by the anchor.
    assert u.prompt_tokens_details.cached_tokens <= 11_000


def test_s4_adversarial_shape_caps_at_one_hundred_percent(tmp_path):
    from antigravity_acp_mcp.usage_contract import CACHE_SOURCE_RATIO_PROJECTION
    c = _run(tmp_path, [
        {"usage": {"used": 45_000, "size": 1_048_576}},
        {"result_usage": {"inputTokens": 0, "outputTokens": 306, "thoughtTokens": 17_000,
                          "totalTokens": 878_835, "cachedReadTokens": 861_529}},
        {"text": "hi"},
    ])
    u = c.usage
    assert u.prompt_tokens == 45_000
    # r == 1.0 exactly -> projection caps AT the anchor; hop-sum values stay out.
    assert u.prompt_tokens_details.cached_tokens == 45_000
    assert u.cache_tokens_source == CACHE_SOURCE_RATIO_PROJECTION


def test_result_usage_without_anchor_never_projects(tmp_path):
    """No gated occupancy anchor -> the local-estimate fallback path stays clean:
    cache bucket absent even when result usage carries a positive cachedRead."""
    c = _run(tmp_path, [
        {"result_usage": dict(MEASURED_INPUTS)},
        {"text": "hi"},
    ])
    u = c.usage
    assert not hasattr(u, "prompt_tokens_details")
    assert not hasattr(u, "cache_tokens_source")


def test_gate_misses_leave_the_bucket_absent(tmp_path):
    cases = [
        {"inputTokens": 21_500, "cachedReadTokens": 0},       # zero-read turn
        {"inputTokens": -1, "cachedReadTokens": 44_500},      # negative input
        {"inputTokens": True, "cachedReadTokens": 44_500},    # bool input
        {"cachedReadTokens": 44_500},                         # missing input field
        {"inputTokens": 21_500},                              # missing cached field
    ]
    for result_usage in cases:
        c = _run(tmp_path, [
            {"usage": {"used": 11_000, "size": 1_048_576}},
            {"result_usage": result_usage},
            {"text": "hi"},
        ])
        u = c.usage
        assert not hasattr(u, "prompt_tokens_details"), f"leaked for {result_usage}"
        assert not hasattr(u, "cache_tokens_source"), f"marker leaked for {result_usage}"


def test_no_result_usage_keeps_today_shape(tmp_path):
    """1.5.2-standalone regression pin: servers without result usage keep the
    absent-bucket shape byte-for-byte (anchor promotion of #219 unchanged)."""
    from antigravity_acp_mcp.usage_contract import PROMPT_SOURCE_USAGE_UPDATE
    c = _run(tmp_path, [
        {"usage": {"used": 11_000, "size": 1_048_576}},
        {"text": "hi"},
    ])
    u = c.usage
    assert u.prompt_tokens == 11_000
    assert u.prompt_tokens_source == PROMPT_SOURCE_USAGE_UPDATE
    assert not hasattr(u, "prompt_tokens_details")