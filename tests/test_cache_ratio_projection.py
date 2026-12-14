"""Issue #222 gate matrix for the bounded cache-hit ratio projection (contract units).

Pure single-owner contract functions loaded straight from
``parked/usage_contract.py`` by path — no engine, no wire, no credentials.
Engine-level behaviour (stamping through ``completion.usage`` in both engines) is
pinned in ``tests/design_c/test_cache_ratio_parity.py``, the Replay S4-shaped e2e
in ``tests/test_fake_acp_e2e.py``, and the single-owner discipline itself stays
pinned by ``tests/test_usage_contract_single_owner.py``.

Measured basis: multi-hop turns on unified-CLI 1.5.29 report a per-turn consumption
sum in the ``session/prompt`` result (``inputTokens`` accumulated over internal
hops plus ``cachedReadTokens``). The bounded ratio r = cached/(input+cached) in
(0,1], projected onto the gated occupancy anchor and capped AT it, keeps every Core
cache surface honest: >100% is impossible by construction, and any gate miss leaves
the bucket ABSENT (Core hides absent segments rather than printing misleading zeros).
"""

from __future__ import annotations

import importlib.util
import math
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CONTRACT_PATH = ROOT / "hermes-plugin" / "antigravity-acp" / "parked" / "usage_contract.py"


def _load_contract():
    spec = importlib.util.spec_from_file_location("_uc222_unit", CONTRACT_PATH)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load contract module from {CONTRACT_PATH}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


UC = _load_contract()

# The measured multi-hop sample shape: anchor-scale occupancy vs hop-sum consumption.
ANCHOR = 11_000
INPUT_TOKENS = 21_500
CACHED_READ = 44_500


def test_measured_sample_projects_within_cap():
    projected = UC.cache_ratio_tokens(ANCHOR, INPUT_TOKENS, CACHED_READ)
    assert projected == round(ANCHOR * CACHED_READ / (INPUT_TOKENS + CACHED_READ))
    assert projected <= ANCHOR  # never exceeds the anchor: >100% is impossible


def test_full_cache_hit_caps_at_anchor():
    # S4 adversarial shape: inputTokens=0 with a huge cachedRead -> r == 1.0 exactly.
    assert UC.cache_ratio_tokens(45_000, 0, 861_529) == 45_000


def test_zero_input_projects_when_cached_positive():
    # The contract gate is inputTokens >= 0; only cached_read must be strictly > 0.
    # inputTokens=0 means every counted hop was a cache read: r caps at exactly 1.0,
    # so the projection equals the anchor (capped), never more.
    assert UC.cache_ratio_tokens(1_000, 0, 500) == 1_000


def test_tiny_anchor_rounds_without_exceeding():
    assert UC.cache_ratio_tokens(5, 1, 100) <= 5


MISSING_OR_INVALID = [
    (None, INPUT_TOKENS, CACHED_READ),        # no anchor at all
    (0, INPUT_TOKENS, CACHED_READ),           # zero anchor never projects
    (-5, INPUT_TOKENS, CACHED_READ),          # negative anchor
    (True, 10, 10),                           # bool anchor rejected
    ("11000", 10, 10),                        # non-numeric anchor
    (math.nan, 10, 10),                       # NaN anchor
    (math.inf, 10, 10),                       # infinite anchor
    (ANCHOR, None, CACHED_READ),              # missing consumption inputs
    (ANCHOR, -1, CACHED_READ),                # negative inputTokens
    (ANCHOR, True, CACHED_READ),              # bool inputTokens
    (ANCHOR, "21500", CACHED_READ),           # string inputTokens
    (ANCHOR, math.nan, CACHED_READ),          # NaN inputTokens
    (ANCHOR, INPUT_TOKENS, None),             # missing cachedRead
    (ANCHOR, INPUT_TOKENS, 0),                # zero-read turn: no hit claim to make
    (ANCHOR, INPUT_TOKENS, -30),              # negative cachedRead
    (ANCHOR, INPUT_TOKENS, True),             # bool cachedRead
    (ANCHOR, INPUT_TOKENS, math.nan),         # NaN cachedRead
]


def test_gate_matrix_fails_closed_to_absent():
    for anchor, inp, cached in MISSING_OR_INVALID:
        assert UC.cache_ratio_tokens(anchor, inp, cached) is None


def test_float_inputs_accepted_when_finite_and_nonnegative():
    projected = UC.cache_ratio_tokens(1_000.4, 200.5, 99.5)
    assert projected is not None
    assert projected <= int(1_000.4)


def test_builder_stamps_projection_with_provenance():
    u = UC.estimated_completion_usage(
        ANCHOR, 800, prompt_source=UC.PROMPT_SOURCE_USAGE_UPDATE, cache_read_projection=7_417)
    assert u.prompt_tokens == ANCHOR
    assert u.total_tokens == ANCHOR + 800
    assert u.estimated is True
    assert u.prompt_tokens_details.cached_tokens == 7_417
    assert u.cache_tokens_source == UC.CACHE_SOURCE_RATIO_PROJECTION


def test_builder_keeps_reasoning_and_projection_independent():
    u = UC.estimated_completion_usage(ANCHOR, 800, 300, cache_read_projection=120)
    assert u.completion_tokens_details.reasoning_tokens == 300
    assert u.prompt_tokens_details.cached_tokens == 120


def test_builder_absent_bucket_by_default_and_on_zero():
    for projection in (None, 0):
        u = UC.estimated_completion_usage(800, 40, cache_read_projection=projection)
        assert not hasattr(u, "prompt_tokens_details")
        assert not hasattr(u, "cache_tokens_source")


def test_marker_constant_value():
    assert UC.CACHE_SOURCE_RATIO_PROJECTION == "session_prompt_ratio_projection"