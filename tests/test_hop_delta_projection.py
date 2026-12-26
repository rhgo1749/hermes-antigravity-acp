"""Issue #225 unit contract: measured per-hop delta projection gates (Parked-MCP lane).

Loader pattern mirrors tests/test_cache_ratio_projection.py — the single owner is loaded
by path so these tests pin parked/usage_contract.py itself, never an import copy. All
counter values are synthetic fixture numbers shaped like the measured wire evidence
(per-hop deltas of ~2.5k input and ~8-9k cache reads); none is a production reading.
"""

from __future__ import annotations

import importlib.util
import math
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CONTRACT_PATH = ROOT / "hermes-plugin" / "antigravity-acp" / "parked" / "usage_contract.py"


def _load_contract():
    spec = importlib.util.spec_from_file_location("_uc225_unit", CONTRACT_PATH)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load contract module from {CONTRACT_PATH}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


UC = _load_contract()

ANCHOR = 11_000
S1 = {"inputTokens": 10_000, "cachedReadTokens": 0}
S2 = {"inputTokens": 12_500, "cachedReadTokens": 8_000}
S3 = {"inputTokens": 15_000, "cachedReadTokens": 16_500}


def _meta(snap):
    return {"sessionUpdate": "usage_update", "_meta": {"antigravity": {"turnUsage": dict(snap)}}}


# ---- parser gates ---------------------------------------------------------------------------------------------

def test_parser_extracts_the_two_projection_fields():
    assert UC.parse_turn_usage_snapshot(_meta(S2)) == dict(S2)
    # Issue #292: optional outputTokens / thoughtTokens pass through when valid,
    # while totalTokens and other unknown vendor keys remain ignored.
    wide = {"inputTokens": 5, "cachedReadTokens": 7, "outputTokens": 99, "thoughtTokens": 40, "totalTokens": 104}
    assert UC.parse_turn_usage_snapshot(_meta(wide)) == {
        "inputTokens": 5,
        "cachedReadTokens": 7,
        "outputTokens": 99,
        "thoughtTokens": 40,
    }
    # Invalid optional outputTokens/thoughtTokens are omitted without failing the #225 cache chain.
    bad_opt = {"inputTokens": 5, "cachedReadTokens": 7, "outputTokens": -3, "thoughtTokens": True}
    assert UC.parse_turn_usage_snapshot(_meta(bad_opt)) == {"inputTokens": 5, "cachedReadTokens": 7}


def test_hop_delta_output_tokens_gates():
    assert UC.COMPLETION_SOURCE_LOCAL_ESTIMATE == "local_estimate"
    assert UC.COMPLETION_SOURCE_HOP_DELTA == "hop_delta_output"
    # First hop (prev=None): zero baseline, thoughtTokens subset of outputTokens
    assert UC.hop_delta_output_tokens(None, {"outputTokens": 293, "thoughtTokens": 232}) == (293, 232)
    # Subsequent hop: monotonic deltas
    assert UC.hop_delta_output_tokens(
        {"outputTokens": 293, "thoughtTokens": 232},
        {"outputTokens": 364, "thoughtTokens": 256},
    ) == (71, 24)
    # Zero delta thoughtTokens stays 0 (not None)
    assert UC.hop_delta_output_tokens(
        {"outputTokens": 100, "thoughtTokens": 50},
        {"outputTokens": 120, "thoughtTokens": 50},
    ) == (20, 0)
    # Missing thoughtTokens returns None for the reasoning sub-field only
    assert UC.hop_delta_output_tokens(None, {"outputTokens": 120}) == (120, None)
    assert UC.hop_delta_output_tokens(
        {"outputTokens": 100}, {"outputTokens": 120, "thoughtTokens": 10}
    ) == (20, None)
    # thoughtTokens delta exceeding outputTokens delta is clamped to delta_output
    assert UC.hop_delta_output_tokens(None, {"outputTokens": 50, "thoughtTokens": 80}) == (50, 50)
    # Non-monotonic thoughtTokens decrease falls back to None on reasoning sub-field only
    assert UC.hop_delta_output_tokens(
        {"outputTokens": 100, "thoughtTokens": 60},
        {"outputTokens": 140, "thoughtTokens": 55},
    ) == (40, None)
    # Zero delta, decrease, missing baseline outputTokens, or invalid shapes fail closed to None
    assert UC.hop_delta_output_tokens(
        {"outputTokens": 100, "thoughtTokens": 50},
        {"outputTokens": 100, "thoughtTokens": 50},
    ) is None
    assert UC.hop_delta_output_tokens(
        {"outputTokens": 100, "thoughtTokens": 50},
        {"outputTokens": 90, "thoughtTokens": 40},
    ) is None
    assert UC.hop_delta_output_tokens(
        {"inputTokens": 10, "cachedReadTokens": 0},
        {"inputTokens": 20, "cachedReadTokens": 5, "outputTokens": 99},
    ) is None
    assert UC.hop_delta_output_tokens(None, {"outputTokens": 0}) is None
    assert UC.hop_delta_output_tokens(None, {"inputTokens": 10, "cachedReadTokens": 5}) is None
    assert UC.hop_delta_output_tokens(None, "bad") is None
    assert UC.hop_delta_output_tokens(7, {"outputTokens": 50}) is None
    # Builder stamps completion_tokens_source
    u_local = UC.estimated_completion_usage(1000, 50, 10)
    assert u_local.completion_tokens_source == UC.COMPLETION_SOURCE_LOCAL_ESTIMATE
    u_hop = UC.estimated_completion_usage(1000, 293, 232, completion_source=UC.COMPLETION_SOURCE_HOP_DELTA)
    assert u_hop.completion_tokens_source == UC.COMPLETION_SOURCE_HOP_DELTA
    assert u_hop.completion_tokens == 293
    assert u_hop.completion_tokens_details.reasoning_tokens == 232
    assert u_hop.total_tokens == 1293
    assert u_hop.estimated is True


def test_parser_fails_closed_on_missing_chain_links():
    for update in (None, [], "x", {}, {"_meta": {}}, {"_meta": {"antigravity": {}}},
                   {"_meta": {"antigravity": {"turnUsage": []}}},
                   {"sessionUpdate": "usage_update"}):
        assert UC.parse_turn_usage_snapshot(update) is None, update


def test_parser_rejects_invalid_counters():
    bad = [True, False, -1, -8000, math.nan, math.inf, 8000.5, "8000", None, [], {}]
    for value in bad:
        snap = {"inputTokens": value, "cachedReadTokens": 8000}
        assert UC.parse_turn_usage_snapshot(_meta(snap)) is None, value
        snap2 = {"inputTokens": 12_500, "cachedReadTokens": value}
        assert UC.parse_turn_usage_snapshot(_meta(snap2)) is None, value


def test_parser_rejects_missing_field_and_accepts_integral_floats():
    assert UC.parse_turn_usage_snapshot(_meta({"inputTokens": 5})) is None
    assert UC.parse_turn_usage_snapshot(_meta({"cachedReadTokens": 7})) is None
    got = UC.parse_turn_usage_snapshot(_meta({"inputTokens": 12_500.0, "cachedReadTokens": 8_000.0}))
    assert got == {"inputTokens": 12_500, "cachedReadTokens": 8_000}


# ---- delta projection gates ------------------------------------------------------------------------------------

def test_monotonic_delta_projects_the_measured_ratio():
    expected = min(ANCHOR, round((8_000 / (2_500 + 8_000)) * ANCHOR))
    got = UC.hop_delta_ratio_tokens(ANCHOR, S1, S2)
    assert got == expected
    assert 0 < got <= ANCHOR


def test_cold_first_hop_with_zero_reads_stays_absent():
    # Δcached == 0 (the measured cold first hop): no hit claim to make.
    assert UC.hop_delta_ratio_tokens(ANCHOR, None, S1) is None
    # Two identical snapshots: no consumption to project.
    assert UC.hop_delta_ratio_tokens(ANCHOR, S2, dict(S2)) is None


def test_prev_none_reads_as_the_zero_baseline():
    expected = min(ANCHOR, round((8_000 / (12_500 + 8_000)) * ANCHOR))
    assert UC.hop_delta_ratio_tokens(ANCHOR, None, S2) == expected


def test_non_monotonic_series_fails_closed():
    back = {"inputTokens": 9_000, "cachedReadTokens": 16_500}   # input decreased
    low = {"inputTokens": 15_000, "cachedReadTokens": 4_000}    # cachedReadTokens decreased
    assert UC.hop_delta_ratio_tokens(ANCHOR, S3, back) is None
    assert UC.hop_delta_ratio_tokens(ANCHOR, S2, low) is None


def test_anchor_gates_fail_closed():
    for anchor in (None, 0, -5, "x", True, math.nan):
        assert UC.hop_delta_ratio_tokens(anchor, S1, S2) is None, anchor


def test_snapshots_are_revalidated_not_trusted_by_shape():
    forged = {"inputTokens": "x", "cachedReadTokens": 8_000}
    assert UC.hop_delta_ratio_tokens(ANCHOR, forged, S2) is None
    assert UC.hop_delta_ratio_tokens(ANCHOR, S1, [12_500, 8_000]) is None
    assert UC.hop_delta_ratio_tokens(ANCHOR, 7, S2) is None
    assert UC.hop_delta_ratio_tokens(ANCHOR, {"inputTokens": True, "cachedReadTokens": 1}, S2) is None


def test_full_hit_caps_at_the_anchor():
    hot = {"inputTokens": 0, "cachedReadTokens": 9_000}
    assert UC.hop_delta_ratio_tokens(ANCHOR, None, hot) == ANCHOR
    tiny = UC.hop_delta_ratio_tokens(3, S1, S2)
    assert tiny is not None and tiny <= 3


# ---- carry-forward ratio gates (#225 intermediate folds whose frames have not landed) ------

def test_measured_ratio_returns_the_raw_segment_ratio():
    # Δ = S2 − S1 = (2_500, 8_000): the raw hit shape of ONE measured hop.
    assert UC.hop_delta_measured_ratio(S1, S2) == 8_000 / (2_500 + 8_000)
    # Zero baseline: the whole snapshot is the first hop's delta.
    assert abs(UC.hop_delta_measured_ratio(None, S2) - 8_000 / (12_500 + 8_000)) < 1e-12


def test_measured_ratio_identical_snapshots_observe_nothing():
    # The carry-forward gap itself: no new frame landed → nothing to bookkeep.
    assert UC.hop_delta_measured_ratio(S2, dict(S2)) is None
    zero = {"inputTokens": 0, "cachedReadTokens": 0}
    assert UC.hop_delta_measured_ratio(zero, dict(zero)) is None


def test_measured_ratio_true_miss_returns_zero_not_none():
    # Δinput > 0 with Δcached == 0: a MEASURED miss — the engine resets its carried ratio
    # instead of projecting a stale shape across it (0.0 is distinct from the None gate).
    assert UC.hop_delta_measured_ratio(S1, {"inputTokens": 13_000, "cachedReadTokens": 0}) == 0.0


def test_measured_ratio_full_hit_reaches_one():
    hot = {"inputTokens": 0, "cachedReadTokens": 9_000}
    assert UC.hop_delta_measured_ratio(None, hot) == 1.0


def test_measured_ratio_gates_mirror_the_projection():
    back = {"inputTokens": 9_000, "cachedReadTokens": 16_500}   # input decreased vs S3
    assert UC.hop_delta_measured_ratio(S3, back) is None       # non-monotonic fails closed
    forged_prev = {"inputTokens": "x", "cachedReadTokens": 8_000}
    assert UC.hop_delta_measured_ratio(forged_prev, S2) is None
    assert UC.hop_delta_measured_ratio(S1, [12_500, 8_000]) is None   # non-dict cur
    assert UC.hop_delta_measured_ratio(7, S2) is None                  # non-dict prev
    assert UC.hop_delta_measured_ratio({"inputTokens": True, "cachedReadTokens": 1}, S2) is None


# ---- provenance marker + builder --------------------------------------------------------------------------------

def test_hop_marker_constant_is_distinct():
    assert UC.CACHE_SOURCE_HOP_DELTA_PROJECTION == "hop_delta_ratio_projection"
    assert UC.CACHE_SOURCE_HOP_DELTA_CARRY_FORWARD == "hop_delta_ratio_carry_forward"
    assert UC.CACHE_SOURCE_HOP_DELTA_PROJECTION != UC.CACHE_SOURCE_RATIO_PROJECTION
    # The carry-forward marker distinguishes a carried gap fold from BOTH projections.
    assert UC.CACHE_SOURCE_HOP_DELTA_CARRY_FORWARD != UC.CACHE_SOURCE_HOP_DELTA_PROJECTION
    assert UC.CACHE_SOURCE_HOP_DELTA_CARRY_FORWARD != UC.CACHE_SOURCE_RATIO_PROJECTION


def test_builder_stamps_the_carry_forward_source():
    usage = UC.estimated_completion_usage(1_000, 50, cache_read_projection=900,
                                          cache_source=UC.CACHE_SOURCE_HOP_DELTA_CARRY_FORWARD)
    assert usage.prompt_tokens_details.cached_tokens == 900
    assert usage.cache_tokens_source == UC.CACHE_SOURCE_HOP_DELTA_CARRY_FORWARD


def test_builder_stamps_the_requested_cache_source():
    usage = UC.estimated_completion_usage(1_000, 50, cache_read_projection=400,
                                          cache_source=UC.CACHE_SOURCE_HOP_DELTA_PROJECTION)
    assert usage.prompt_tokens_details.cached_tokens == 400
    assert usage.cache_tokens_source == UC.CACHE_SOURCE_HOP_DELTA_PROJECTION


def test_builder_default_and_absent_behaviour_unchanged():
    default = UC.estimated_completion_usage(1_000, 50, cache_read_projection=400)
    assert default.cache_tokens_source == UC.CACHE_SOURCE_RATIO_PROJECTION  # #222 regression pin
    for projection in (None, 0):
        plain = UC.estimated_completion_usage(1_000, 50, cache_read_projection=projection)
        assert not hasattr(plain, "prompt_tokens_details")
        assert not hasattr(plain, "cache_tokens_source")


def test_measured_sixty_fold_simulated_dilution_is_resolved():
    """The #225 arithmetic pin: N folds each projecting their own measured delta keep the
    session hit share at the per-hop ratio shape INDEPENDENT OF N — while the pre-#225
    shape (one terminal projection over N anchor folds) collapses toward r/N.

    Denominator honesty: Core's inclusive reading sums prompt anchors plus cache buckets,
    so a fold carrying bucket c = ρ·a against anchor a saturates the share at ρ/(1+ρ) —
    the property that matters is that N no longer moves it (60 folds ≈ 30 folds), where
    the old shape lost ~N-fold. Pure owner-function arithmetic; synthetic values only."""
    n_folds = (30, 60)
    anchor = 141_000
    hop_in, hop_cached = 2_100, 8_900

    def sim(n):
        per = UC.hop_delta_ratio_tokens(anchor, None,
                                        {"inputTokens": hop_in, "cachedReadTokens": hop_cached})
        assert per is not None and 0 < per <= anchor
        cached_total, inclusive_total = n * per, n * (anchor + per)
        return cached_total / inclusive_total, per / anchor

    share_60, rho = sim(n_folds[1])
    share_30, _ = sim(n_folds[0])
    # N-independence: the fold count no longer dilutes the share (rounding tolerance only).
    assert abs(share_60 - share_30) < 0.02
    # Saturation at the measured ratio shape ρ/(1+ρ), not at r/N.
    assert abs(share_60 - rho / (1 + rho)) < 0.01
    # The pre-#225 regime: ONE terminal bucket over n anchor folds collapses toward r/n.
    terminal_only = UC.cache_ratio_tokens(anchor, n_folds[1] * hop_in, n_folds[1] * hop_cached)
    assert terminal_only is not None
    share_old = terminal_only / (n_folds[1] * anchor + terminal_only)
    assert share_old < 0.02                 # the measured dilution regime (~r/N ≈ 1-2%)
    assert share_60 > 20 * share_old        # ~33x recovery at 60 folds