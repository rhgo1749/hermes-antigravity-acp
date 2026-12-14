"""Issue #225 engine behaviour: measured per-hop delta projection (Parked-MCP lane).

The dilution this fixes is session-level: Core folds EVERY segment of a multi-hop turn
individually, while the pre-#225 wiring projected the terminal ratio exactly once — so
N handoffs diluted the hit share to r/N. Each fold now prefers its own measured deltas
between consecutive ``_meta.antigravity.turnUsage`` snapshots (one per model call, right
before its handoff — the preserved hop-probe evidence) and falls back to the bounded
#222 terminal ratio on any gate miss.

Harness basis: fake_agy injects usage_update frames carrying a vendor-namespaced ``_meta``
turnUsage snapshot plus gated occupancy readings; multi-hop turns drive through the same
one-prompt-then-resume shape as test_c_usage_semantics.py's two-hop test. Synthetic counter
values only — shaped like the measured wire evidence, never production readings.
"""

from ._support import SYS, TOOLS, asst, make_conv, tool_rows


def _hop_step(used: int, snap: dict) -> dict:
    return {"usage": {"used": used, "size": 1_048_576,
                      "_meta": {"antigravity": {"turnUsage": dict(snap)}}}}


S1 = {"inputTokens": 10_000, "cachedReadTokens": 0}      # cold first hop: zero cache reads
S2 = {"inputTokens": 12_500, "cachedReadTokens": 8_000}  # Δ = (2_500, 8_000)
S3 = {"inputTokens": 15_000, "cachedReadTokens": 16_500}  # Δ = (2_500, 8_500)


def _run_two_hop(tmp_path, steps):
    from antigravity_acp_mcp.client import _completion
    conv, _ = make_conv(tmp_path, [steps])
    try:
        msgs = [SYS, {"role": "user", "content": "q"}]
        r1 = conv.run(msgs, TOOLS, "m")
        u1 = _completion(r1, "m").usage
        msgs += [asst(r1["tool_calls"]), *tool_rows(r1["tool_calls"], ["A"])]
        r2 = conv.run(msgs, TOOLS, "m")
        u2 = _completion(r2, "m").usage
        return u1, u2, r2, conv, msgs
    except Exception:
        conv.close()
        raise


def test_measured_hop_chain_projects_every_segment(tmp_path):
    from antigravity_acp_mcp.usage_contract import (
        CACHE_SOURCE_HOP_DELTA_PROJECTION, PROMPT_SOURCE_USAGE_UPDATE)
    steps = [
        _hop_step(11_000, S1), {"call": {"name": "fetch", "arguments": {"k": "a"}}},
        _hop_step(13_000, S2), {"call": {"name": "fetch", "arguments": {"k": "b"}}},
        _hop_step(15_000, S3), {"text": "done"},
    ]
    u1, u2, r2, conv, msgs = _run_two_hop(tmp_path, steps)
    try:
        # Segment 1 (cold first hop): gated anchor rides through untouched, the zero-read
        # delta projects nothing — the bucket stays absent exactly as before #225.
        assert u1.prompt_tokens == 11_000
        assert u1.prompt_tokens_source == PROMPT_SOURCE_USAGE_UPDATE
        assert not hasattr(u1, "prompt_tokens_details")
        # Segment 2: its OWN measured delta projects the bucket under the hop marker.
        ratio = 8_000 / (2_500 + 8_000)
        expected = min(13_000, round(ratio * 13_000))
        assert u2.prompt_tokens == 13_000
        assert u2.prompt_tokens_details.cached_tokens == expected
        assert u2.cache_tokens_source == CACHE_SOURCE_HOP_DELTA_PROJECTION
        # Inclusive split invariant: the bucket rides beside, never past, the anchor.
        assert u2.prompt_tokens_details.cached_tokens <= u2.prompt_tokens
    finally:
        conv.close()


def test_terminal_segment_prefers_hop_delta_over_result_ratio(tmp_path):
    from antigravity_acp_mcp.usage_contract import CACHE_SOURCE_HOP_DELTA_PROJECTION
    steps = [
        _hop_step(11_000, S1), {"call": {"name": "fetch", "arguments": {"k": "a"}}},
        _hop_step(15_000, S3),
        # A turn-level result breakdown that would project a DIFFERENT ratio: the measured
        # per-hop delta of this segment wins; the raw sums never surface.
        {"result_usage": {"inputTokens": 90_000, "cachedReadTokens": 10_000}},
        {"text": "done"},
    ]
    conv, _ = make_conv(tmp_path, [steps])
    try:
        msgs = [SYS, {"role": "user", "content": "q"}]
        r1 = conv.run(msgs, TOOLS, "m")
        msgs += [asst(r1["tool_calls"]), *tool_rows(r1["tool_calls"], ["A"])]
        r2 = conv.run(msgs, TOOLS, "m")
        from antigravity_acp_mcp.client import _completion
        u = _completion(r2, "m").usage
        # Segment 1 folded at handoff 'a' with Δ=S1 (zero reads → absent), advancing the
        # baseline to S1; this segment's own delta is therefore S3 − S1 = (5_000, 16_500).
        delta_ratio = 16_500 / (5_000 + 16_500)
        expected = min(15_000, round(delta_ratio * 15_000))
        assert u.prompt_tokens_details.cached_tokens == expected
        assert u.cache_tokens_source == CACHE_SOURCE_HOP_DELTA_PROJECTION
    finally:
        conv.close()


def test_non_monotonic_observation_hides_the_bucket_then_recovers(tmp_path):
    from antigravity_acp_mcp.usage_contract import CACHE_SOURCE_HOP_DELTA_PROJECTION
    bad = {"inputTokens": 9_500, "cachedReadTokens": 8_000}   # input decreased vs S1
    recovered = {"inputTokens": 12_000, "cachedReadTokens": 16_500}
    steps = [
        _hop_step(11_000, S1), {"call": {"name": "fetch", "arguments": {"k": "a"}}},
        _hop_step(13_000, bad), {"call": {"name": "fetch", "arguments": {"k": "b"}}},
        _hop_step(14_000, recovered), {"text": "done"},
    ]
    conv, _ = make_conv(tmp_path, [steps])
    try:
        msgs = [SYS, {"role": "user", "content": "q"}]
        r1 = conv.run(msgs, TOOLS, "m")
        u1 = None
        from antigravity_acp_mcp.client import _completion
        u1 = _completion(r1, "m").usage
        assert not hasattr(u1, "prompt_tokens_details")   # cold first hop stays absent
        msgs += [asst(r1["tool_calls"]), *tool_rows(r1["tool_calls"], ["A"])]
        r2 = conv.run(msgs, TOOLS, "m")
        u2 = _completion(r2, "m").usage
        # The offending observation rebased the chain: this segment fails closed.
        assert not hasattr(u2, "prompt_tokens_details")
        msgs += [asst(r2["tool_calls"]), *tool_rows(r2["tool_calls"], ["B"])]
        r3 = conv.run(msgs, TOOLS, "m")
        u3 = _completion(r3, "m").usage
        # Recovery: deltas measured from the rebased baseline project again.
        delta_ratio = 8_500 / (2_500 + 8_500)   # recovered - bad
        expected = min(14_000, round(delta_ratio * 14_000))
        assert u3.prompt_tokens_details.cached_tokens == expected
        assert u3.cache_tokens_source == CACHE_SOURCE_HOP_DELTA_PROJECTION
    finally:
        conv.close()


def test_meta_absent_keeps_the_terminal_projection_no_regression(tmp_path):
    """Bare frames (no turnUsage meta) anywhere: the bounded #222 terminal ratio and its
    marker stay exactly as they were — the Replay-shaped path is untouched by #225."""
    from antigravity_acp_mcp.usage_contract import CACHE_SOURCE_RATIO_PROJECTION
    steps = [
        {"usage": {"used": 11_000, "size": 1_048_576}},
        {"result_usage": {"inputTokens": 21_500, "cachedReadTokens": 44_500}},
        {"text": "hi"},
    ]
    from antigravity_acp_mcp.client import _completion
    conv, _ = make_conv(tmp_path, [steps])
    try:
        r = conv.run([SYS, {"role": "user", "content": "q"}], TOOLS, "m")
        u = _completion(r, "m").usage
        assert u.prompt_tokens == 11_000
        expected = round(11_000 * 44_500 / (21_500 + 44_500))
        assert u.prompt_tokens_details.cached_tokens == expected
        assert u.cache_tokens_source == CACHE_SOURCE_RATIO_PROJECTION
    finally:
        conv.close()