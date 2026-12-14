"""Issue #219 gate matrix for the gated occupancy anchor (contract units).

Pure single-owner contract functions loaded straight from
``parked/usage_contract.py`` by path — no engine, no wire, no credentials.
Engine-level behaviour (promotion through ``completion.usage``, fallback with
provenance markers, both engines) is pinned in
``tests/design_c/test_c_usage_occupancy.py`` and the S4-shaped e2e replay test;
the single-owner discipline itself stays pinned by
``tests/test_usage_contract_single_owner.py``.

Measured basis (two-turn isolated unit probe on unified-CLI 1.5.29): hop
deltas of ``usage_update.used`` track TOKENS against a constant window
``size``, so a validated reading is single-request context occupancy — the
anchor gate below decides eligibility; nothing here re-tunes an estimator.
"""

from __future__ import annotations

import importlib.util
import math
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CONTRACT_PATH = ROOT / "hermes-plugin" / "antigravity-acp" / "parked" / "usage_contract.py"


def _load_contract():
    spec = importlib.util.spec_from_file_location("_uc219_unit", CONTRACT_PATH)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load contract module from {CONTRACT_PATH}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


UC = _load_contract()

FRAME = "usage_update"  # whole-frame validity requires this exact sessionUpdate tag


def _frame(used, size):
    return {"sessionUpdate": FRAME, "used": used, "size": size}


# ---- occupancy_anchor_tokens: the gate matrix ---------------------------------------------


def test_valid_pair_promotes_int_rounded_used():
    assert UC.occupancy_anchor_tokens(10_896, 32_768) == 10_896
    # boundary shapes that must promote
    assert UC.occupancy_anchor_tokens(0 + 1, 1) == 1          # used == size is inside the window
    assert UC.occupancy_anchor_tokens(45_000, 1_048_576) == 45_000
    assert UC.occupancy_anchor_tokens(1200.4 + 0.2, 10_000.0) == 1201  # float rounding to int


def test_zero_used_never_anchors():
    # the first frame of a session reports used=0 — skipped by the lower bound
    assert UC.occupancy_anchor_tokens(0, 1_048_576) is None


def test_over_window_and_empty_window_rejected():
    assert UC.occupancy_anchor_tokens(1_048_577, 1_048_576) is None
    assert UC.occupancy_anchor_tokens(5, 0) is None   # used > size (and no room above zero)


def test_missing_values_rejected():
    assert UC.occupancy_anchor_tokens(None, 1_048_576) is None
    assert UC.occupancy_anchor_tokens(1200, None) is None
    assert UC.occupancy_anchor_tokens(None, None) is None


def test_non_numeric_shapes_rejected():
    for bad in ("1200", [1200], {"used": 1}):
        assert UC.occupancy_anchor_tokens(bad, 1_048_576) is None
        assert UC.occupancy_anchor_tokens(1200, bad) is None


def test_bool_negative_nan_inf_rejected():
    for bad in (True, False, -1, -0.5, math.nan, math.inf, -math.inf):
        assert UC.occupancy_anchor_tokens(bad, 1_048_576) is None, bad
        assert UC.occupancy_anchor_tokens(1200, bad) is None, bad


# ---- last_valid_occupancy: the last gated frame wins --------------------------------------


def test_last_valid_frame_wins_over_earlier_and_invalid():
    frames = [
        _frame(0, 1_048_576),                 # first-frame zero — skipped
        {"sessionUpdate": "agent_message_chunk", "content": {"type": "text"}},
        _frame(1200, 1_048_576),              # valid anchor candidate
        _frame(9_000_000, 1_048_576),         # over window — leaves the anchor untouched
        "not-a-frame",                        # non-dict — ignored fail-closed
        {"used": 7},                          # partial frame without size — no anchor from it
        _frame(45_000, 1_048_576),            # LAST valid frame wins (multi-hop semantics)
    ]
    assert UC.last_valid_occupancy(frames) == 45_000


def test_invalid_after_valid_keeps_previous_anchor():
    frames = [_frame(45_000, 1_048_576), _frame(-5, 1_048_576)]
    assert UC.last_valid_occupancy(frames) == 45_000


def test_no_valid_frame_returns_none():
    assert UC.last_valid_occupancy([]) is None
    assert UC.last_valid_occupancy(None) is None
    assert UC.last_valid_occupancy([_frame(0, 10), _frame(99, 10)]) is None


# ---- estimated_completion_usage: provenance stamping --------------------------------------


def test_builder_stamps_local_estimate_by_default():
    usage = UC.estimated_completion_usage(1200, 40)
    assert usage.prompt_tokens == 1200
    assert usage.completion_tokens == 40
    assert usage.total_tokens == 1240
    assert usage.estimated is True
    assert usage.prompt_tokens_source == UC.PROMPT_SOURCE_LOCAL_ESTIMATE


def test_builder_stamps_promoted_provenance_and_keeps_the_estimate_stamp():
    usage = UC.estimated_completion_usage(
        45_000, 306, 17_000, prompt_source=UC.PROMPT_SOURCE_USAGE_UPDATE)
    assert usage.prompt_tokens == 45_000
    assert usage.completion_tokens == 306
    assert usage.total_tokens == 45_306
    # the whole-object estimate marker keeps its meaning for canary checks
    assert usage.estimated is True
    assert usage.prompt_tokens_source == UC.PROMPT_SOURCE_USAGE_UPDATE
    # reasoning stays a subset of completion (the builder clamps by design)
    assert usage.completion_tokens_details.reasoning_tokens == 306


def test_marker_constants_are_distinct_strings():
    assert UC.PROMPT_SOURCE_USAGE_UPDATE != UC.PROMPT_SOURCE_LOCAL_ESTIMATE