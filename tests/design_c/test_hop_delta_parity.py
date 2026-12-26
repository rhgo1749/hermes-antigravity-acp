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


# ---- issue #225 carry-forward: folds whose usage_update frame has not landed yet ------------
#
# The distortion this fixes: an intermediate fold seeing ``cur == prev`` (Δinput == 0 and
# Δcached == 0 — the next cumulative snapshot is merely in flight) dropped its cache bucket
# to absent while the occupancy anchor kept riding, dragging the dashboard hit share down
# (~92% → ~38% shape). The engine now carries the last MEASURED ratio forward across such
# folds under ``hop_delta_ratio_carry_forward``; every reset path (true miss, non-monotonic
# rebase, retire) fails closed to absent. Fold-level witnesses below drive the real engine
# object through the same contract gates — deterministic against the prompt-segment anchor
# scoping (:1750/:2362 clears are pre-existing #219 semantics and stay untouched).

CF_SA = {"inputTokens": 2_000, "cachedReadTokens": 18_000}   # Δ(zero→SA): ρ = 0.9
CF_SB = {"inputTokens": 3_000, "cachedReadTokens": 27_000}   # Δ(SA→SB) = (1_000, 9_000): ρ = 0.9


def _observe_frame(conv, used: int, snap: dict) -> None:
    conv._observe_usage_frame({"sessionUpdate": "usage_update", "used": used, "size": 1_048_576,
                               "_meta": {"antigravity": {"turnUsage": dict(snap)}}})


def _fold(conv):
    with conv.lock:
        return conv._turn_usage([])


def _bucket(u):
    details = getattr(u, "prompt_tokens_details", None)
    return getattr(details, "cached_tokens", None) if details is not None else None


def test_carry_forward_spans_the_frame_gap_and_keeps_the_hit_share(tmp_path):
    """One measured frame → two consecutive folds whose frames have not landed yet → the next
    frame resumes measurement. Both gap folds carry ρ = 0.9 instead of dropping to absent, and
    the aggregate hit share stays at the ρ/(1+ρ) saturation the measured chain established —
    N-independent, exactly the property the dashboard distortion broke."""
    from antigravity_acp_mcp.usage_contract import (
        CACHE_SOURCE_HOP_DELTA_CARRY_FORWARD, CACHE_SOURCE_HOP_DELTA_PROJECTION,
        PROMPT_SOURCE_USAGE_UPDATE)
    conv, _ = make_conv(tmp_path, [[{"text": "ok"}]])
    try:
        _observe_frame(conv, 12_000, CF_SA)
        u1 = _fold(conv)                                   # measured first hop
        assert _bucket(u1) == min(12_000, round(0.9 * 12_000))
        assert u1.cache_tokens_source == CACHE_SOURCE_HOP_DELTA_PROJECTION
        buckets = [_bucket(u1)]
        prompts = [u1.prompt_tokens]
        # Two consecutive folds with NO new frame landed: carry-forward covers both.
        for _ in range(2):
            gap = _fold(conv)
            assert gap.prompt_tokens == 12_000             # the anchor rides through untouched
            assert gap.prompt_tokens_source == PROMPT_SOURCE_USAGE_UPDATE
            assert _bucket(gap) == min(12_000, round(0.9 * 12_000))
            assert gap.cache_tokens_source == CACHE_SOURCE_HOP_DELTA_CARRY_FORWARD
            assert _bucket(gap) <= gap.prompt_tokens       # inclusive bound (#102 invariant)
            buckets.append(_bucket(gap))
            prompts.append(gap.prompt_tokens)
        # The next frame lands: measurement resumes with its own delta and anchor.
        _observe_frame(conv, 13_500, CF_SB)
        u4 = _fold(conv)
        assert u4.prompt_tokens == 13_500
        assert _bucket(u4) == min(13_500, round(0.9 * 13_500))
        assert u4.cache_tokens_source == CACHE_SOURCE_HOP_DELTA_PROJECTION
        buckets.append(_bucket(u4))
        prompts.append(u4.prompt_tokens)
        # Per-fold hit shape preserved at ρ = 0.9 (rounding tolerance only).
        for b, a in zip(buckets, prompts, strict=True):
            assert abs(b / a - 0.9) < 0.01
        # Aggregate: Σcached/Σinclusive saturates at ρ/(1+ρ) ≈ 0.4737 — the fold count no
        # longer moves it (the pre-fix shape silently dropped every gap fold's numerator).
        share = sum(buckets) / sum(p + b for p, b in zip(prompts, buckets, strict=True))
        assert abs(share - 0.9 / 1.9) < 0.005
    finally:
        conv.close()


def test_frameless_gap_fold_carries_onto_the_local_estimate(tmp_path):
    """The operational shape behind the dashboard distortion: a resumed segment where NO
    usage_update frame lands at all. The segment boundary cleared the occupancy anchor, so
    the fold rides the adapter-local estimate — carry-forward still fires off the session-
    scoped measured ratio (min()-capped, beside the prompt side), covering exactly the gap
    folds whose frames never arrived while consumption kept flowing."""
    from antigravity_acp_mcp.client import _completion
    from antigravity_acp_mcp.usage_contract import (
        CACHE_SOURCE_HOP_DELTA_CARRY_FORWARD, CACHE_SOURCE_HOP_DELTA_PROJECTION,
        PROMPT_SOURCE_LOCAL_ESTIMATE)
    script = [
        [_hop_step(12_000, CF_SA), {"call": {"name": "fetch", "arguments": {"k": "a"}}}],
        [{"text": "gap fold with no frame in flight"}],
    ]
    conv, _ = make_conv(tmp_path, script)
    try:
        msgs = [SYS, {"role": "user", "content": "q"}]
        r1 = conv.run(msgs, TOOLS, "m")
        u1 = _completion(r1, "m").usage
        # Segment 1 measured its own hop off the frame and booked ρ = 0.9.
        assert u1.prompt_tokens == 12_000
        assert u1.cache_tokens_source == CACHE_SOURCE_HOP_DELTA_PROJECTION
        msgs += [asst(r1["tool_calls"]), *tool_rows(r1["tool_calls"], ["A"])]
        r2 = conv.run(msgs, TOOLS, "m")   # prompt 2: NO frame lands at all
        u2 = _completion(r2, "m").usage
        assert u2.prompt_tokens_source == PROMPT_SOURCE_LOCAL_ESTIMATE  # anchor cleared
        assert u2.prompt_tokens > 0
        bucket = _bucket(u2)
        assert bucket is not None                              # the gap fold carries forward
        assert bucket <= u2.prompt_tokens                      # inclusive bound (#102 invariant)
        assert bucket == min(u2.prompt_tokens, round(0.9 * u2.prompt_tokens))
        assert u2.cache_tokens_source == CACHE_SOURCE_HOP_DELTA_CARRY_FORWARD
    finally:
        conv.close()


def test_carry_forward_true_miss_resets_the_ratio(tmp_path):
    """A new frame with Δinput > 0 and Δcached == 0 is a MEASURED cache miss: the fold projects
    nothing, resets the carried ratio inside itself, and every later gap fold stays absent —
    no stale shape may project across a real miss."""
    conv, _ = make_conv(tmp_path, [[{"text": "ok"}]])
    try:
        _observe_frame(conv, 12_000, CF_SA)
        assert _bucket(_fold(conv)) == min(12_000, round(0.9 * 12_000))   # measured; ratio booked
        miss = {"inputTokens": 3_000, "cachedReadTokens": 18_000}         # Δ = (1_000, 0)
        _observe_frame(conv, 12_500, miss)
        u = _fold(conv)
        assert not hasattr(u, "prompt_tokens_details")     # the measured miss projects nothing
        with conv.lock:
            assert conv._last_hop_ratio is None            # reset landed inside the fold
        gap = _fold(conv)
        assert not hasattr(gap, "prompt_tokens_details")   # carry-forward suppressed after reset
        assert gap.prompt_tokens == 12_500                 # anchor invariant untouched (#102)
    finally:
        conv.close()


def test_carry_forward_cold_start_and_retire_stay_absent(tmp_path):
    """Cold start (no measured ratio yet — a zero-read first hop books nothing) and session
    retire both suppress the carry-forward: the bucket stays absent until a fresh measurement
    lands in the new series."""
    from antigravity_acp_mcp.usage_contract import CACHE_SOURCE_HOP_DELTA_PROJECTION
    conv, _ = make_conv(tmp_path, [[{"text": "ok"}]])
    try:
        cold = {"inputTokens": 10_000, "cachedReadTokens": 0}   # Δ(zero→cold): zero reads
        _observe_frame(conv, 12_000, cold)
        u1 = _fold(conv)
        assert not hasattr(u1, "prompt_tokens_details")         # cold first hop: absent
        with conv.lock:
            assert conv._last_hop_ratio is None                 # nothing booked to carry
        gap = _fold(conv)
        assert not hasattr(gap, "prompt_tokens_details")        # carry-forward suppressed (cold)
        # A measured frame lands afterwards: measurement works from the cold baseline.
        hot = {"inputTokens": 11_500, "cachedReadTokens": 9_500}   # Δ = (1_500, 9_500)
        _observe_frame(conv, 13_000, hot)
        u2 = _fold(conv)
        rho = 9_500 / (1_500 + 9_500)
        assert _bucket(u2) == min(13_000, round(rho * 13_000))
        assert u2.cache_tokens_source == CACHE_SOURCE_HOP_DELTA_PROJECTION
        # Retire: the carried ratio belongs to the retired series — reset with the identity.
        with conv.lock:
            conv._retire("probe-retire")
            assert conv._last_hop_ratio is None
            assert conv._hop_wm is None and conv._hop_seg_base is None
    finally:
        conv.close()


def test_carry_forward_non_monotonic_rebase_suppresses_then_recovers(tmp_path):
    """A non-monotonic observation rebases the chain, resets the carried ratio and marks the
    segment dirty — gap folds around the rebase stay absent; the next monotonic frame measures
    again from the rebased baseline."""
    from antigravity_acp_mcp.usage_contract import CACHE_SOURCE_HOP_DELTA_PROJECTION
    conv, _ = make_conv(tmp_path, [[{"text": "ok"}]])
    try:
        _observe_frame(conv, 12_000, CF_SA)
        assert _bucket(_fold(conv)) == min(12_000, round(0.9 * 12_000))   # measured; ratio booked
        back = {"inputTokens": 1_500, "cachedReadTokens": 18_000}         # input decreased
        _observe_frame(conv, 12_000, back)
        with conv.lock:
            assert conv._hop_dirty and conv._last_hop_ratio is None       # rebase resets both
        gap = _fold(conv)
        assert not hasattr(gap, "prompt_tokens_details")                  # dirty segment: absent
        recovered = {"inputTokens": 3_000, "cachedReadTokens": 27_000}    # Δ from the rebase
        _observe_frame(conv, 14_000, recovered)
        u = _fold(conv)
        rho = (27_000 - 18_000) / ((3_000 - 1_500) + (27_000 - 18_000))   # 9_000/10_500
        assert u.prompt_tokens == 14_000
        assert _bucket(u) == min(14_000, round(rho * 14_000))
        assert u.cache_tokens_source == CACHE_SOURCE_HOP_DELTA_PROJECTION
    finally:
        conv.close()


# ---- issue #293: per-session/prompt reset on continue / switch (not resume_held) -----------


def test_continue_resets_hop_watermark_across_user_turns(tmp_path):
    """Two consecutive ``continue`` user turns on one warm session: Turn 1 accumulates
    multiple hops up to ``cachedReadTokens = 1_000_000``, and Turn 2 restarts
    ``turnUsage`` from zero at a smaller snapshot (``257_266``). Turn 2's first hop
    must measure cleanly as ``hop_delta_ratio_projection`` (not ``_hop_dirty``), and
    its following ``resume_held`` hop must keep accumulating from that new baseline."""
    from antigravity_acp_mcp.client import _completion
    from antigravity_acp_mcp.usage_contract import CACHE_SOURCE_HOP_DELTA_PROJECTION
    from ._support import events

    t1_s1 = {"inputTokens": 25_000, "cachedReadTokens": 450_000}
    t1_s2 = {"inputTokens": 30_000, "cachedReadTokens": 1_000_000}
    t2_s1 = {"inputTokens": 2_641, "cachedReadTokens": 257_266}
    t2_s2 = {"inputTokens": 5_500, "cachedReadTokens": 520_000}
    script = [
        [
            _hop_step(250_000, t1_s1), {"call": {"name": "fetch", "arguments": {"k": "t1"}}},
            _hop_step(260_000, t1_s2), {"text": "turn 1 done"},
        ],
        [
            _hop_step(265_000, t2_s1), {"call": {"name": "fetch", "arguments": {"k": "t2"}}},
            _hop_step(270_000, t2_s2), {"text": "turn 2 done"},
        ],
    ]
    conv, log = make_conv(tmp_path, script)
    try:
        msgs = [SYS, {"role": "user", "content": "first"}]
        r1a = conv.run(msgs, TOOLS, "m")
        u1a = _completion(r1a, "m").usage
        assert u1a.cache_tokens_source == CACHE_SOURCE_HOP_DELTA_PROJECTION
        msgs += [asst(r1a["tool_calls"]), *tool_rows(r1a["tool_calls"], ["R1"])]
        r1b = conv.run(msgs, TOOLS, "m")
        u1b = _completion(r1b, "m").usage
        r1b_ratio = (1_000_000 - 450_000) / ((30_000 - 25_000) + (1_000_000 - 450_000))
        assert u1b.prompt_tokens == 260_000
        assert _bucket(u1b) == min(260_000, round(r1b_ratio * 260_000))
        assert u1b.cache_tokens_source == CACHE_SOURCE_HOP_DELTA_PROJECTION

        # Turn 2 starts a new session/prompt on the SAME warm native session (continue).
        msgs += [{"role": "assistant", "content": r1b["text"]},
                 {"role": "user", "content": "second"}]
        r2a = conv.run(msgs, TOOLS, "m")
        u2a = _completion(r2a, "m").usage
        r2a_ratio = 257_266 / (2_641 + 257_266)
        assert u2a.prompt_tokens == 265_000
        assert _bucket(u2a) == min(265_000, round(r2a_ratio * 265_000))
        assert u2a.cache_tokens_source == CACHE_SOURCE_HOP_DELTA_PROJECTION
        with conv.lock:
            assert not conv._hop_dirty
            assert conv._last_hop_ratio is not None
            assert abs(conv._last_hop_ratio - r2a_ratio) < 1e-12

        # resume_held inside Turn 2 must NOT reset the watermark: delta is t2_s2 - t2_s1.
        msgs += [asst(r2a["tool_calls"]), *tool_rows(r2a["tool_calls"], ["R2"])]
        r2b = conv.run(msgs, TOOLS, "m")
        u2b = _completion(r2b, "m").usage
        r2b_ratio = (520_000 - 257_266) / ((5_500 - 2_641) + (520_000 - 257_266))
        assert u2b.prompt_tokens == 270_000
        assert _bucket(u2b) == min(270_000, round(r2b_ratio * 270_000))
        assert u2b.cache_tokens_source == CACHE_SOURCE_HOP_DELTA_PROJECTION

        ev = events(log)
        assert len([e for e in ev if e["ev"] == "new"]) == 1
        prompt_evs = [e for e in ev if e["ev"] == "prompt"]
        assert len(prompt_evs) == 2
        assert prompt_evs[0]["sid"] == prompt_evs[1]["sid"]
    finally:
        conv.close()


def test_intra_prompt_non_monotonic_still_fails_closed_after_continue(tmp_path):
    """After a clean ``continue`` restart, a genuine non-monotonic decrease WITHIN the
    same ``session/prompt`` must still fail closed (``_hop_dirty = True``,
    ``_last_hop_ratio = None``, absent cache bucket)."""
    from antigravity_acp_mcp.client import _completion
    from antigravity_acp_mcp.usage_contract import CACHE_SOURCE_HOP_DELTA_PROJECTION

    t1_end = {"inputTokens": 30_000, "cachedReadTokens": 1_000_000}
    t2_s1 = {"inputTokens": 2_641, "cachedReadTokens": 257_266}
    t2_bad = {"inputTokens": 2_000, "cachedReadTokens": 257_266}   # input decreased in-prompt
    script = [
        [_hop_step(260_000, t1_end), {"text": "turn 1 done"}],
        [
            _hop_step(265_000, t2_s1), {"call": {"name": "fetch", "arguments": {"k": "a"}}},
            _hop_step(268_000, t2_bad), {"text": "turn 2 done"},
        ],
    ]
    conv, _ = make_conv(tmp_path, script)
    try:
        msgs = [SYS, {"role": "user", "content": "first"}]
        r1 = conv.run(msgs, TOOLS, "m")
        msgs += [{"role": "assistant", "content": r1["text"]},
                 {"role": "user", "content": "second"}]
        r2a = conv.run(msgs, TOOLS, "m")
        u2a = _completion(r2a, "m").usage
        assert u2a.cache_tokens_source == CACHE_SOURCE_HOP_DELTA_PROJECTION
        msgs += [asst(r2a["tool_calls"]), *tool_rows(r2a["tool_calls"], ["A"])]
        r2b = conv.run(msgs, TOOLS, "m")
        u2b = _completion(r2b, "m").usage
        assert not hasattr(u2b, "prompt_tokens_details")
        with conv.lock:
            assert conv._last_hop_ratio is None

        # Directly verify _observe_usage_frame marks _hop_dirty = True and clears _last_hop_ratio.
        _observe_frame(conv, 269_000, {"inputTokens": 3_000, "cachedReadTokens": 300_000})
        assert _bucket(_fold(conv)) is not None
        _observe_frame(conv, 269_500, {"inputTokens": 2_500, "cachedReadTokens": 300_000})
        with conv.lock:
            assert conv._hop_dirty is True
            assert conv._last_hop_ratio is None
    finally:
        conv.close()


def test_switch_resets_last_hop_ratio_and_watermark(tmp_path):
    """An in-place model ``switch`` starts a new ``session/prompt`` via ``_start_prompt()``
    and clears ``_last_hop_ratio`` as well as the watermark, so a zero-counter frame on the
    new model cannot carry forward the previous model's cache ratio."""
    from antigravity_acp_mcp.client import _completion
    from antigravity_acp_mcp.usage_contract import CACHE_SOURCE_HOP_DELTA_PROJECTION
    from ._support import events

    models = [{"modelId": "fake-model-a-medium"}, {"modelId": "fake-model-a-high"}]
    script = [
        [_hop_step(20_000, CF_SA), {"text": "one"}],
        [_hop_step(20_000, {"inputTokens": 0, "cachedReadTokens": 0}), {"text": "two"}],
    ]
    conv, log = make_conv(
        tmp_path, script,
        behaviour_extra={"available_models": models, "config_options": []},
    )
    try:
        msgs = [SYS, {"role": "user", "content": "q1"}]
        r1 = conv.run(msgs, TOOLS, "fake-model-a-medium", thinking="medium")
        u1 = _completion(r1, "fake-model-a-medium").usage
        assert u1.cache_tokens_source == CACHE_SOURCE_HOP_DELTA_PROJECTION
        with conv.lock:
            assert conv._last_hop_ratio is not None

        msgs += [{"role": "assistant", "content": r1["text"]},
                 {"role": "user", "content": "q2"}]
        r2 = conv.run(msgs, TOOLS, "fake-model-a-high", thinking="medium")
        u2 = _completion(r2, "fake-model-a-high").usage
        assert not hasattr(u2, "prompt_tokens_details")
        with conv.lock:
            assert conv._last_hop_ratio is None

        ev = events(log)
        assert len({e["sid"] for e in ev if e["ev"] == "prompt"}) == 1
        assert [e.get("modelId") for e in ev if e["ev"] == "set_model"] == [
            "fake-model-a-medium", "fake-model-a-high",
        ]
    finally:
        conv.close()


# ---- issue #292: per-hop outputTokens / thoughtTokens delta on thinking models ------------


def test_output_and_thought_hop_deltas_accumulate_and_reset_on_continue(tmp_path):
    """Unified-CLI 1.6.2 wire shape: cumulative ``outputTokens`` (inclusive of
    ``thoughtTokens``) arrives before each tool handoff and before ``end_turn``,
    monotonic within a ``session/prompt``, and restarts at zero on ``continue``.
    Prompt occupancy (``prompt_tokens``), ``estimated=True``, and cache projection
    stay untouched; ``completion_tokens`` / ``reasoning_tokens`` report per-hop deltas."""
    from antigravity_acp_mcp.client import _completion
    from antigravity_acp_mcp.usage_contract import (
        CACHE_SOURCE_HOP_DELTA_PROJECTION,
        COMPLETION_SOURCE_HOP_DELTA,
        PROMPT_SOURCE_USAGE_UPDATE,
    )

    t1_s1 = {"inputTokens": 12_042, "cachedReadTokens": 0, "outputTokens": 293, "thoughtTokens": 232}
    t1_s2 = {"inputTokens": 14_692, "cachedReadTokens": 9_769, "outputTokens": 364, "thoughtTokens": 256}
    t1_s3 = {"inputTokens": 16_841, "cachedReadTokens": 20_139, "outputTokens": 452, "thoughtTokens": 297}
    t2_s1 = {"inputTokens": 2_349, "cachedReadTokens": 10_587, "outputTokens": 95, "thoughtTokens": 48}
    t2_s2 = {"inputTokens": 4_523, "cachedReadTokens": 21_474, "outputTokens": 174, "thoughtTokens": 81}
    script = [
        [
            _hop_step(12_335, t1_s1), {"call": {"name": "fetch", "arguments": {"k": "a"}}},
            _hop_step(12_490, t1_s2), {"call": {"name": "fetch", "arguments": {"k": "b"}}},
            _hop_step(12_607, t1_s3), {"text": "turn 1 done"},
        ],
        [
            _hop_step(13_031, t2_s1), {"call": {"name": "fetch", "arguments": {"k": "c"}}},
            _hop_step(13_140, t2_s2), {"text": "turn 2 done"},
        ],
    ]
    conv, _ = make_conv(tmp_path, script)
    try:
        msgs = [SYS, {"role": "user", "content": "q1"}]
        r1a = conv.run(msgs, TOOLS, "m")
        u1a = _completion(r1a, "m").usage
        assert u1a.prompt_tokens == 12_335
        assert u1a.prompt_tokens_source == PROMPT_SOURCE_USAGE_UPDATE
        assert u1a.completion_tokens == 293
        assert u1a.completion_tokens_details.reasoning_tokens == 232
        assert u1a.completion_tokens_source == COMPLETION_SOURCE_HOP_DELTA
        assert u1a.total_tokens == 12_335 + 293
        assert u1a.estimated is True

        msgs += [asst(r1a["tool_calls"]), *tool_rows(r1a["tool_calls"], ["A"])]
        r1b = conv.run(msgs, TOOLS, "m")
        u1b = _completion(r1b, "m").usage
        assert u1b.prompt_tokens == 12_490
        assert u1b.completion_tokens == 364 - 293
        assert u1b.completion_tokens_details.reasoning_tokens == 256 - 232
        assert u1b.completion_tokens_source == COMPLETION_SOURCE_HOP_DELTA
        assert u1b.cache_tokens_source == CACHE_SOURCE_HOP_DELTA_PROJECTION

        msgs += [asst(r1b["tool_calls"]), *tool_rows(r1b["tool_calls"], ["B"])]
        r1c = conv.run(msgs, TOOLS, "m")
        u1c = _completion(r1c, "m").usage
        assert u1c.completion_tokens == 452 - 364
        assert u1c.completion_tokens_details.reasoning_tokens == 297 - 256
        assert u1c.completion_tokens_source == COMPLETION_SOURCE_HOP_DELTA

        # Turn 2 (`continue`): turnUsage restarts at zero (smaller outputTokens 95 < 452)
        msgs += [{"role": "assistant", "content": r1c["text"]},
                 {"role": "user", "content": "q2"}]
        r2a = conv.run(msgs, TOOLS, "m")
        u2a = _completion(r2a, "m").usage
        assert u2a.prompt_tokens == 13_031
        assert u2a.completion_tokens == 95
        assert u2a.completion_tokens_details.reasoning_tokens == 48
        assert u2a.completion_tokens_source == COMPLETION_SOURCE_HOP_DELTA

        msgs += [asst(r2a["tool_calls"]), *tool_rows(r2a["tool_calls"], ["C"])]
        r2b = conv.run(msgs, TOOLS, "m")
        u2b = _completion(r2b, "m").usage
        assert u2b.prompt_tokens == 13_140
        assert u2b.completion_tokens == 174 - 95
        assert u2b.completion_tokens_details.reasoning_tokens == 81 - 48
        assert u2b.completion_tokens_source == COMPLETION_SOURCE_HOP_DELTA
    finally:
        conv.close()


def test_output_delta_falls_back_on_non_monotonic_zero_delta_and_missing(tmp_path):
    """Same-prompt non-monotonic ``outputTokens`` decrease marks ``_hop_dirty`` and
    falls back to ``local_estimate``; zero delta (no new snapshot) and frames lacking
    ``outputTokens`` also fall back fail-closed to ``estimate_tokens(...)``."""
    from antigravity_acp_mcp.client import _completion
    from antigravity_acp_mcp.usage_contract import (
        COMPLETION_SOURCE_HOP_DELTA,
        COMPLETION_SOURCE_LOCAL_ESTIMATE,
        estimate_tokens,
    )

    s1 = {"inputTokens": 10_000, "cachedReadTokens": 0, "outputTokens": 200, "thoughtTokens": 150}
    s_bad = {"inputTokens": 12_000, "cachedReadTokens": 8_000, "outputTokens": 180, "thoughtTokens": 100}
    s_same = {"inputTokens": 12_000, "cachedReadTokens": 8_000, "outputTokens": 180, "thoughtTokens": 100}
    s_no_out = {"inputTokens": 13_000, "cachedReadTokens": 10_000}
    script = [
        [
            _hop_step(12_000, s1), {"call": {"name": "fetch", "arguments": {"k": "a"}}},
            _hop_step(12_500, s_bad), {"call": {"name": "fetch", "arguments": {"k": "b"}}},
            _hop_step(12_600, s_same), {"call": {"name": "fetch", "arguments": {"k": "c"}}},
            _hop_step(12_700, s_no_out), {"text": "fallback ok"},
        ],
    ]
    conv, _ = make_conv(tmp_path, script)
    try:
        msgs = [SYS, {"role": "user", "content": "q"}]
        r1 = conv.run(msgs, TOOLS, "m")
        u1 = _completion(r1, "m").usage
        assert u1.completion_tokens == 200
        assert u1.completion_tokens_source == COMPLETION_SOURCE_HOP_DELTA

        # Non-monotonic outputTokens decrease inside the same prompt -> fail closed
        msgs += [asst(r1["tool_calls"]), *tool_rows(r1["tool_calls"], ["A"])]
        r2 = conv.run(msgs, TOOLS, "m")
        u2 = _completion(r2, "m").usage
        assert u2.completion_tokens_source == COMPLETION_SOURCE_LOCAL_ESTIMATE
        assert not hasattr(u2, "prompt_tokens_details")

        # Zero delta (repeated snapshot) -> fail closed to local estimate
        msgs += [asst(r2["tool_calls"]), *tool_rows(r2["tool_calls"], ["B"])]
        r3 = conv.run(msgs, TOOLS, "m")
        u3 = _completion(r3, "m").usage
        assert u3.completion_tokens_source == COMPLETION_SOURCE_LOCAL_ESTIMATE

        # Frame lacking outputTokens -> fail closed to exact text estimate
        msgs += [asst(r3["tool_calls"]), *tool_rows(r3["tool_calls"], ["C"])]
        r4 = conv.run(msgs, TOOLS, "m")
        u4 = _completion(r4, "m").usage
        assert u4.completion_tokens_source == COMPLETION_SOURCE_LOCAL_ESTIMATE
        assert u4.completion_tokens == estimate_tokens("fallback ok")
    finally:
        conv.close()