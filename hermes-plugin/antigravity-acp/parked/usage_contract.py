"""Single owner of the ACP usage contract for BOTH engines.

The Replay engine (the parent package's flat modules) and the Parked-MCP
engine (this subpackage) must treat server-reported usage with IDENTICAL
rules.  The contract is:

1. ``completion.usage`` carries ONLY an adapter-local token ESTIMATE built by
   :func:`estimated_completion_usage` — a CJK-aware count of the text this
   adapter actually sent into the native session and received back from it.
   It is labelled an estimate at every surface that consumes it; it is never
   presented as a provider-measured reading.  Hermes Core treats
   ``completion.usage.prompt_tokens`` as the single-request context occupancy
   anchor (agent/usage_anchor.py, agent/turn_context_compaction.py), and the
   adapter is the only party that sees the exact serialized prompt the native
   session holds, so its estimate is the honest anchor — strictly better than
   Core's chars//4 fallback, which under-counts CJK transcripts ~4x.
   Issue #219 revision: measured on unified-CLI 1.5.29 (two-turn isolated unit
   probe), validated ``usage_update.used`` readings are single-request context
   OCCUPANCY at token scale against a constant window ``size`` — so the last
   frame passing :func:`occupancy_anchor_tokens` may serve as the prompt-side
   anchor, stamped with an explicit ``prompt_tokens_source`` provenance field
   while ``estimated=True`` keeps its whole-object meaning.  The local estimate
   remains the default and the fallback whenever frames are absent or invalid.
   The issue #102 invariant survives in full force for SERVER-REPORTED data:
   the ACP ``session/prompt`` result ``usage`` is a per-turn CONSUMPTION sum
   over the server's internal model calls — ``cachedReadTokens`` accumulates
   each internal hop's cached prefix and can exceed the durable transcript by
   an order of magnitude (2026-11-26 samples: 861,529 cache-read against a
   ~57K transcript; 6.03M against ~140K) — and NO server-reported reading may
   ever appear in ``completion.usage``.  Only values derived from text this
   adapter itself observed are eligible.  The single bounded exception is the
   issue #222 cache-hit ratio projection: exactly one DERIVED quantity — the
   turn-level ratio capped at the anchor, stamped on the cache-bucket channel
   only — may ride alongside, gated by :func:`cache_ratio_tokens` with a
   ``cache_tokens_source`` provenance marker; every gate miss leaves the bucket
   ABSENT (Core hides absent segments rather than printing misleading zeros),
   and runtimes without result usage keep today's behaviour byte-for-byte.
2. ``usage_update`` frames are protocol-validated here (whole-frame validity)
   and captured ONLY as explicitly-scoped, ``is_billing_usage: False``
   provider telemetry (observations, turn sums, durable deltas) — plus the one
   gated occupancy anchor of rule 1 (#219), which is provenance-marked; no
   other frame-derived value may enter ``completion.usage``.

Issue #102 also retired the magnitude-gate machinery that the old contract
hung off ``completion.usage`` — the 8x growth gate (#87/#6), the first-turn
plausibility gate (#87), the context-window cap (#99), their per-conversation
baselines and per-model limit tracking, and the consumption-semantics verdict
store they were the sole writers of.  Those gates policed a value that must
now never reach Core at all; keeping them would defend a channel the contract
already pins shut.  Drift history lives in git and docs/acp-usage-telemetry.md;
neither engine may reimplement those decisions locally.

Location note: this lives in ``parked/`` because the design_c test lane
bootstraps this subpackage standalone (as ``antigravity_acp_mcp``) and must
not import from the parent package; the Replay engine imports it as
``.parked.usage_contract``.  It is shared contract, not parked-private
policy.
"""

from __future__ import annotations

import math
from types import SimpleNamespace
from typing import Any


def nonnegative_usage_number(value: Any) -> bool:
    """Validate one numeric field inside an ACP ``usage_update`` frame."""
    if isinstance(value, bool):
        return False
    if isinstance(value, int):
        return value >= 0
    return isinstance(value, float) and math.isfinite(value) and value >= 0


def usage_update_valid(update: Any) -> bool:
    """Whole-frame validity for ``usage_update`` ``used``/``size`` fields.

    A frame carrying any present-but-invalid ``used`` or ``size`` value is
    rejected as a whole so corrupt frames never contribute a sibling field to
    ANY telemetry consumer.  Partial frames carrying only one valid field
    remain valid.
    """
    if (
        not isinstance(update, dict)
        or str(update.get("sessionUpdate") or "").strip() != "usage_update"
    ):
        return False
    present = [field for field in ("used", "size") if field in update]
    return bool(present) and all(
        nonnegative_usage_number(update[field]) for field in present
    )


# Issue #219: provenance markers stamped onto every contract-built completion.usage
# object (additive ``prompt_tokens_source`` field; ``estimated=True`` keeps its
# whole-object meaning so canary marker checks stay intact).
PROMPT_SOURCE_USAGE_UPDATE = "usage_update_occupancy"
PROMPT_SOURCE_LOCAL_ESTIMATE = "local_estimate"

# Issue #222: provenance marker stamped when the bounded cache-hit ratio
# projection fills the cache-bucket channel (additive ``cache_tokens_source``
# field beside ``prompt_tokens_details.cached_tokens``; ``estimated=True`` and
# the prompt-side anchor semantics are unchanged).
CACHE_SOURCE_RATIO_PROJECTION = "session_prompt_ratio_projection"

# Issue #225: provenance marker stamped when the measured per-hop delta chain
# fills the cache-bucket channel (same additive ``cache_tokens_source`` field).
# The marker DISTINGUISHES a measured hop delta from the bounded terminal-ratio
# projection of #222 — both stay capped at the anchor, and every gate miss keeps
# the absent-bucket behaviour exactly as before.
CACHE_SOURCE_HOP_DELTA_PROJECTION = "hop_delta_ratio_projection"

# Issue #225 carry-forward: provenance marker stamped when the LAST MEASURED hop ratio is
# projected across an intermediate fold whose usage_update frame has not landed yet — the
# cumulative turnUsage series simply repeats while the next snapshot is in flight, and a
# zero-delta fold would otherwise drop its cache bucket to absent (the dashboard hit-share
# distortion this fixes).  The carried value is capped at the fold's PROMPT SCALE — the gated
# occupancy anchor when one exists, else the adapter-local estimate for real operational gap
# folds whose frames never landed in the segment — so the inclusive bound stays untouched.
# Every reset path fails closed to absent: a measured true miss, a non-monotonic rebase, or a
# session retire all keep the carried ratio None (as does a standalone runtime without the
# vendor turnUsage meta), blocking this channel 100% wherever no measurement ever landed.
CACHE_SOURCE_HOP_DELTA_CARRY_FORWARD = "hop_delta_ratio_carry_forward"


# Issue #292: provenance markers for completion_tokens (additive
# ``completion_tokens_source`` field beside ``completion_tokens``; mirrors the
# #219 ``prompt_tokens_source`` convention).  Unified CLI 1.6.2 delivers
# cumulative ``outputTokens`` (inclusive of ``thoughtTokens``) inside
# ``usage_update._meta.antigravity.turnUsage`` before each handoff and before
# ``end_turn``, monotonic within a ``session/prompt`` and reset to zero on every
# new ``session/prompt``.  When clean positive per-hop deltas are available,
# ``completion_tokens`` (and ``reasoning_tokens`` when ``thoughtTokens`` is
# clean) ride under ``hop_delta_output``; every miss falls back fail-closed to
# ``local_estimate`` (``estimate_tokens(...)``).
COMPLETION_SOURCE_LOCAL_ESTIMATE = "local_estimate"
COMPLETION_SOURCE_HOP_DELTA = "hop_delta_output"


_TURN_USAGE_FIELDS = ("inputTokens", "cachedReadTokens")
_OPTIONAL_TURN_USAGE_FIELDS = ("outputTokens", "thoughtTokens")


def _turn_usage_field(value: Any) -> int | None:
    """One cumulative per-model-call counter of the vendor-namespaced turnUsage meta."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value >= 0 else None
    if isinstance(value, float) and math.isfinite(value) and value >= 0.0 and value.is_integer():
        return int(value)
    return None


def parse_turn_usage_snapshot(update: Any) -> dict[str, int] | None:
    """Validate one frame's ``_meta.antigravity.turnUsage`` cumulative readings (#225/#292).

    The unified-CLI runtime attaches per-model-call consumption counters to
    ``usage_update`` frames under the vendor-namespaced meta key (measured on
    1.5.29 and re-verified on 1.6.2: monotonic within a ``session/prompt``
    series, reset to zero on each new ``session/prompt``, one snapshot per model
    call right before its handoff, and the last snapshot of a prompt equals
    that prompt's RESULT breakdown).  ``inputTokens`` and ``cachedReadTokens``
    are required (rejects bool/negative/NaN/non-finite/non-integral values);
    ``outputTokens`` and ``thoughtTokens`` (#292) are optional and included
    only when present and valid so a missing or malformed optional counter never
    disrupts the #225 cache chain.  Every other meta key is ignored.
    Fail-closed ``None`` on a non-dict update, any missing link of the meta
    chain, or an invalid required field.
    """
    if not isinstance(update, dict):
        return None
    meta = update.get("_meta")
    agy = meta.get("antigravity") if isinstance(meta, dict) else None
    snap = agy.get("turnUsage") if isinstance(agy, dict) else None
    if not isinstance(snap, dict):
        return None
    out: dict[str, int] = {}
    for field in _TURN_USAGE_FIELDS:
        value = _turn_usage_field(snap.get(field))
        if value is None:
            return None
        out[field] = value
    for field in _OPTIONAL_TURN_USAGE_FIELDS:
        if field in snap:
            value = _turn_usage_field(snap.get(field))
            if value is not None:
                out[field] = value
    return out


def hop_delta_output_tokens(prev_snapshot: Any, cur_snapshot: Any) -> tuple[int, int | None] | None:
    """Per-hop ``(delta_output, delta_thought)`` from ``turnUsage`` snapshots (#292).

    Measured on unified-CLI 1.6.2 (thinking models, multi-hop tool calls):
    ``outputTokens`` is cumulative per ``session/prompt``, includes
    ``thoughtTokens``, arrives before each tool handoff and before ``end_turn``,
    and resets to zero on every new ``session/prompt``.

    ``prev_snapshot`` may be ``None`` (the zero baseline at the start of a
    ``session/prompt``).  When ``prev_snapshot`` is present it must also carry a
    valid ``outputTokens`` baseline — otherwise the delta is undefined and fails
    closed to ``None`` so an earlier unmeasured hop is never dumped onto a later
    fold.  Zero deltas, negative deltas, non-dict inputs, and invalid counters
    also return ``None`` (callers fall back to ``estimate_tokens(...)``).

    ``delta_thought`` is ``int`` in ``[0, delta_output]`` when ``thoughtTokens``
    is cleanly present and non-decreasing on both sides (or ``None`` to signal
    caller fallback to clamped ``reasoning_est``).
    """
    if not isinstance(cur_snapshot, dict):
        return None
    cur_out = _turn_usage_field(cur_snapshot.get("outputTokens"))
    if cur_out is None:
        return None
    if prev_snapshot is None:
        prev_out = 0
        prev_thought: int | None = 0
    else:
        if not isinstance(prev_snapshot, dict):
            return None
        prev_out = _turn_usage_field(prev_snapshot.get("outputTokens"))
        if prev_out is None:
            return None
        prev_thought = (
            _turn_usage_field(prev_snapshot.get("thoughtTokens"))
            if "thoughtTokens" in prev_snapshot
            else None
        )
    delta_out = cur_out - prev_out
    if delta_out <= 0:
        return None
    cur_thought = (
        _turn_usage_field(cur_snapshot.get("thoughtTokens"))
        if "thoughtTokens" in cur_snapshot
        else None
    )
    delta_thought: int | None = None
    if cur_thought is not None and prev_thought is not None:
        raw_thought_delta = cur_thought - prev_thought
        if raw_thought_delta >= 0:
            delta_thought = min(raw_thought_delta, delta_out)
    return delta_out, delta_thought


def hop_delta_ratio_tokens(prompt_anchor: Any, prev_snapshot: Any, cur_snapshot: Any) -> int | None:
    """Bounded cache projection from ONE segment's measured delta chain (#225).

    Each engine fold of a multi-hop turn projects the hop deltas it actually
    consumed instead of sharing a single terminal ratio across N folds (the
    r/N dilution of issue #225):

        Δinput  = cur.inputTokens      - prev.inputTokens
        Δcached = cur.cachedReadTokens - prev.cachedReadTokens
        r = Δcached / (Δinput + Δcached)          in (0, 1]
        projected = min(anchor, round(r * anchor))

    ``prev_snapshot`` may be ``None`` — the zero baseline of a series' first
    measured hop.  Every gate fails closed to ``None`` (the cache bucket stays
    ABSENT, exactly as before):

    - ``prompt_anchor`` must be a positive numeric reading (the gated occupancy
      anchor of rule 1; engines refuse the projection when no anchor exists);
    - both snapshots re-validate through :func:`_turn_usage_field` — a stored or
      forged watermark is never trusted on shape alone;
    - the series must be MONOTONIC: either field decreasing between ``prev`` and
      ``cur`` fails closed (a negative delta never projects);
    - ``Δcached`` must be strictly positive — a cold first hop with zero cache
      reads has no hit claim to make, so its bucket stays absent;
    - the delta denominator must be positive (two identical snapshots carry no
      consumption to project).

    Because ``r <= 1``, the projection can never exceed the anchor: the #219
    prompt-side semantics, the inclusive split and every occupancy/compaction
    reading are untouched.
    """
    if not nonnegative_usage_number(prompt_anchor):
        return None
    anchor = float(prompt_anchor)
    if anchor <= 0.0:
        return None
    prev_in = prev_cac = cur_in = cur_cac = None
    if prev_snapshot is None:
        prev_in = prev_cac = 0
    elif isinstance(prev_snapshot, dict):
        pi = _turn_usage_field(prev_snapshot.get("inputTokens"))
        pc = _turn_usage_field(prev_snapshot.get("cachedReadTokens"))
        if pi is None or pc is None:
            return None
        prev_in, prev_cac = pi, pc
    else:
        return None
    if not isinstance(cur_snapshot, dict):
        return None
    ci = _turn_usage_field(cur_snapshot.get("inputTokens"))
    cc = _turn_usage_field(cur_snapshot.get("cachedReadTokens"))
    if ci is None or cc is None:
        return None
    cur_in, cur_cac = ci, cc
    d_input = cur_in - prev_in
    d_cached = cur_cac - prev_cac
    if d_input < 0 or d_cached < 0:
        return None
    denom = d_input + d_cached
    if denom <= 0 or d_cached <= 0:
        return None
    ratio = d_cached / denom
    projected = min(int(anchor), int(round(ratio * int(anchor))))
    return max(0, projected)


def hop_delta_measured_ratio(prev_snapshot: Any, cur_snapshot: Any) -> float | None:
    """The raw measured hit ratio of ONE segment delta chain — carry-forward owner (#225).

    Same validation and monotonicity gates as :func:`hop_delta_ratio_tokens`, minus the
    anchor (the ratio itself is anchor-free), returning ``Δcached / (Δinput + Δcached)``:

    - ``None`` when nothing was observed: identical snapshots (the next frame has not
      landed yet — exactly the gap this carries across), invalid shapes, or a
      non-monotonic series;
    - ``0.0`` on a measured TRUE MISS (Δinput > 0, Δcached == 0): the engine resets its
      carried ratio rather than projecting a stale shape across a real cache miss;
    - otherwise ``r ∈ (0, 1]``, which the engine may carry forward across intermediate
      folds whose frames have not landed yet — capped at the fold's prompt scale (the gated
      occupancy anchor when one exists, else the adapter-local estimate), so the #219
      prompt-side semantics and every occupancy reading stay put.
    """
    prev_in = prev_cac = cur_in = cur_cac = None
    if prev_snapshot is None:
        prev_in = prev_cac = 0
    elif isinstance(prev_snapshot, dict):
        pi = _turn_usage_field(prev_snapshot.get("inputTokens"))
        pc = _turn_usage_field(prev_snapshot.get("cachedReadTokens"))
        if pi is None or pc is None:
            return None
        prev_in, prev_cac = pi, pc
    else:
        return None
    if not isinstance(cur_snapshot, dict):
        return None
    ci = _turn_usage_field(cur_snapshot.get("inputTokens"))
    cc = _turn_usage_field(cur_snapshot.get("cachedReadTokens"))
    if ci is None or cc is None:
        return None
    cur_in, cur_cac = ci, cc
    d_input = cur_in - prev_in
    d_cached = cur_cac - prev_cac
    if d_input < 0 or d_cached < 0:
        return None
    denom = d_input + d_cached
    if denom <= 0:
        return None
    return d_cached / denom


def occupancy_anchor_tokens(used: Any, size: Any) -> int | None:
    """Validate one usage_update reading as a context-occupancy anchor (#219).

    Every gate fails closed to ``None`` — callers fall back to their local
    estimate exactly as before this revision: both values must pass
    :func:`nonnegative_usage_number` (rejects bool/negative/NaN/non-finite and
    anything non-numeric), and the pair must satisfy ``0 < used <= size``.  A
    valid pair yields ``int(round(used))``; the lower bound also skips a
    session's first frame (``used=0``), and an out-of-window reading can never
    anchor.  Token-scale semantics were unit-determined by measurement on
    unified-CLI 1.5.29 (issue #219 step-0 probe): per-hop deltas track tokens,
    not bytes, against a constant window ``size``.
    """
    if not nonnegative_usage_number(used) or not nonnegative_usage_number(size):
        return None
    used_f = float(used)
    size_f = float(size)
    if used_f <= 0.0 or used_f > size_f:
        return None
    return int(round(used_f))


def last_valid_occupancy(frames: Any) -> int | None:
    """The anchor of the LAST frame in ``frames`` passing both validity gates (#219).

    Convenience for consumers holding raw session updates; every per-frame rule
    lives in :func:`occupancy_anchor_tokens` — this module stays the single owner.
    """
    anchor = None
    for u in frames or ():
        if not usage_update_valid(u):
            continue
        a = occupancy_anchor_tokens(u.get("used"), u.get("size"))
        if a is not None:
            anchor = a
    return anchor


def cache_ratio_tokens(prompt_anchor: Any, input_tokens: Any, cached_read: Any) -> int | None:
    """Gated bounded cache-hit ratio projection onto the occupancy anchor (#222).

    The ``session/prompt`` result usage is a per-turn CONSUMPTION sum over the
    server's internal hops (#102): its raw readings never enter
    ``completion.usage``.  Exactly one DERIVED quantity is admitted, on the
    cache-bucket channel only:

        r = cached / (input + cached)          in (0, 1]
        projected = min(anchor, round(r * anchor))

    Every gate fails closed to ``None`` — the cache bucket stays ABSENT and
    every Core surface hides an absent segment rather than printing a
    misleading zero:

    - ``prompt_anchor`` must be a positive numeric reading (the gated occupancy
      anchor of rule 1; engines refuse the projection when no anchor exists,
      so the local-estimate fallback path never projects);
    - both consumption inputs must pass :func:`nonnegative_usage_number`
      (rejects bool/negative/NaN/non-finite and anything non-numeric);
    - ``cached_read`` must be strictly positive (a zero-read turn has no hit
      claim to make).

    Because ``r <= 1``, the projection can never exceed the anchor, so a >100%
    hit rate is impossible even before consumer-side clamps; the trailing
    ``min()`` caps rounding drift.  The projected value rides beside — never
    inside — the prompt-side anchor: occupancy and compaction see no change.
    """
    if (not nonnegative_usage_number(prompt_anchor)
            or not nonnegative_usage_number(input_tokens)
            or not nonnegative_usage_number(cached_read)):
        return None
    anchor = float(prompt_anchor)
    inp = float(input_tokens)
    cached_f = float(cached_read)
    if anchor <= 0.0 or cached_f <= 0.0:
        return None
    ratio = cached_f / (inp + cached_f)
    projected = min(int(anchor), int(round(ratio * int(anchor))))
    return max(0, projected)


def estimate_tokens(text: str) -> int:
    """Conservative token estimate (CJK ~1 token/char, other ~1 token/3 chars).

    Explicit loop with an early break: this runs on every prompt build in both
    engines' hot paths, and the generator/`any()` form measured ~2.6-2.9x
    slower on long transcripts (external review of PR #89, timeit on 330K
    chars).  Outputs are identical; do not "simplify" back to a comprehension.
    """
    if not text:
        return 0
    cjk = 0
    for ch in text:
        code = ord(ch)
        for lo, hi in _CJK_RANGES:
            if lo <= code <= hi:
                cjk += 1
                break
    return cjk + (len(text) - cjk) // 3 + 1


def transcript_tokens(messages: list[dict[str, Any]]) -> int:
    """Local estimate of the transcript this adapter grew.

    Used for prompt-sizing bookkeeping (``ACPConversationState.native_tokens``
    resume deltas) and as the informational ``local_estimate_tokens`` reading
    in the live canary report — where the canary floor check additionally
    uses it as an INDEPENDENT yardstick: a surfaced estimate below the
    transcript the canary itself observed cannot have priced that transcript.
    (The magnitude gates that consumed it were retired with issue #102.)
    """
    total = 0
    for msg in messages:
        content = msg.get("content")
        if isinstance(content, str):
            total += estimate_tokens(content)
        elif isinstance(content, list):
            for part in content:
                if isinstance(part, dict) and isinstance(part.get("text"), str):
                    total += estimate_tokens(part["text"])
        for call in msg.get("tool_calls") or []:
            fn = call.get("function") if isinstance(call, dict) else None
            if isinstance(fn, dict):
                total += estimate_tokens(str(fn.get("name") or "")) + estimate_tokens(
                    str(fn.get("arguments") or "")
                )
    return total


def estimated_completion_usage(prompt_tokens: int, completion_tokens: int,
                               reasoning_tokens: int = 0, *,
                               prompt_source: str = PROMPT_SOURCE_LOCAL_ESTIMATE,
                               cache_read_projection: int | None = None,
                               cache_source: str = CACHE_SOURCE_RATIO_PROJECTION,
                               completion_source: str = COMPLETION_SOURCE_LOCAL_ESTIMATE) -> SimpleNamespace:
    """Build the one ``completion.usage`` object shape both engines may return.

    Every field is an adapter-local :func:`estimate_tokens` reading over text
    this adapter itself sent or received — never a server-reported value
    (module contract rule 1).  ``prompt_tokens`` is the adapter's estimate of
    the full context the native session holds for this request;
    ``completion_tokens`` is this turn's generated output (its
    ``reasoning_tokens`` subset reported separately, OpenAI shape).  Cache
    buckets stay absent by default: the adapter observes no cache accounting
    of its own, and an absent bucket is honest where a zero would be a claim.
    The single exception is the issue #222 bounded projection — when
    ``cache_read_projection`` (already gated by :func:`cache_ratio_tokens`
    beside the anchor) is positive, it stamps
    ``prompt_tokens_details.cached_tokens`` plus a ``cache_tokens_source``
    provenance marker on the cache-bucket channel ONLY; the prompt side and
    every occupancy/compaction reading are untouched.  ``estimated=True``
    marks the provenance for any consumer that can check it; consumers that
    cannot must treat these rows as estimates, not billing (docs).

    Issue #219 revision (unit-determined by measurement on unified-CLI 1.5.29):
    validated ``usage_update.used`` readings are single-request context
    OCCUPANCY at token scale, so the last frame passing :func:`occupancy_anchor_tokens`
    may serve as the prompt-side anchor — stamped onto the same object with an
    explicit ``prompt_tokens_source`` provenance field while ``estimated=True``
    keeps its whole-object meaning (canary marker checks stay intact).  The local
    estimate remains the default and the fallback; the #102 cutoff below is
    untouched: session/prompt result usage never enters ``completion.usage``.
    """
    prompt = max(0, int(prompt_tokens))
    completion = max(0, int(completion_tokens))
    reasoning = min(max(0, int(reasoning_tokens)), completion)
    usage = SimpleNamespace(
        prompt_tokens=prompt,
        completion_tokens=completion,
        total_tokens=prompt + completion,
        estimated=True,
    )
    usage.prompt_tokens_source = str(prompt_source or PROMPT_SOURCE_LOCAL_ESTIMATE)
    usage.completion_tokens_source = str(completion_source or COMPLETION_SOURCE_LOCAL_ESTIMATE)
    if reasoning:
        usage.completion_tokens_details = SimpleNamespace(reasoning_tokens=reasoning)
    if cache_read_projection is not None and int(cache_read_projection) > 0:
        # Issue #222/#225: the bounded ratio projection rides the cache-bucket channel only;
        # ``cache_source`` distinguishes the measured hop-delta chain (#225) from the
        # terminal-ratio fallback (#222), defaulting to the latter for existing callers.
        usage.prompt_tokens_details = SimpleNamespace(cached_tokens=int(cache_read_projection))
        usage.cache_tokens_source = str(cache_source or CACHE_SOURCE_RATIO_PROJECTION)
    return usage


# Hermes Core's flat per-image price for rough estimates when nothing has been
# learned for the model@host (`agent.compaction.image_token_cost` on current
# main, `agent.image_token_cost` on cores below the compaction move).
_DEFAULT_IMAGE_TOKEN_COST = 1500


def image_estimate_tokens(count: int) -> int:
    """Price image/video blocks for the occupancy estimate.

    Text estimators cannot see image payloads, and Hermes Core treats a valid
    ``prompt_tokens`` anchor as authoritative — bypassing its own rough
    estimate that does price images.  Under-counting images would therefore
    suppress needed compaction and poison Core's image-cost calibration with
    the residual.  Price each block at Core's CURRENT per-image cost (the
    learned value bound for the running turn, else the flat default) so the
    adapter estimate and Core's rough estimate stay mutually consistent.
    """
    if count <= 0:
        return 0
    try:
        try:
            from agent.compaction.image_token_cost import current_image_token_cost
        except ImportError:  # cores below the compaction move (incl. v0.21.6 floor)
            from agent.image_token_cost import current_image_token_cost

        cost = int(current_image_token_cost())
    except Exception:  # noqa: BLE001 - standalone/test contexts have no Core
        cost = _DEFAULT_IMAGE_TOKEN_COST
    return count * max(0, cost)


_CJK_RANGES = (
    (0x1100, 0x11FF), (0x2E80, 0x2FFF), (0x3040, 0x30FF), (0x3130, 0x318F),
    (0x3400, 0x4DBF), (0x4E00, 0x9FFF), (0xAC00, 0xD7AF), (0xF900, 0xFAFF),
    (0xFE30, 0xFE4F), (0xFF00, 0xFFDC), (0x20000, 0x3134F),
)
