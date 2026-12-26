# Truthful ACP usage telemetry contract

## The contract (issue #102, revised by the estimated-usage channel, revised again for the gated occupancy anchor, and once more for the bounded cache-hit ratio projection)

`completion.usage` carries the adapter-local token estimate in both engines
(Replay and Parked-MCP): a CJK-aware count of the text this adapter itself
pushed into, and received back from, the native session — built by the single
owner `parked/usage_contract.py::estimated_completion_usage`. Since issue
#219 the prompt side may instead be the **gated occupancy anchor**: the last
`usage_update` frame passing every contract gate (`usage_update_valid`, both
values present, `0 < used <= size`) is measured single-request context
occupancy at token scale — unit-determined by a two-turn isolated probe on
unified-CLI 1.5.29 (per-hop deltas track tokens, not bytes, against a constant
window `size`). Promoted anchors are stamped with an explicit
`prompt_tokens_source` provenance field (`usage_update_occupancy` vs the fallback's `local_estimate`) while
`estimated=True` keeps its whole-object meaning. Measured caveat carried from
the probe: the runtime counts its own request framing into `used`, so an
anchor may exceed the adapter-visible transcript estimate — it is the total
request context as the runtime counts it, never a billing figure. **No
server-reported `session/prompt` result reading ever enters the channel** —
that cutoff is unchanged from #102. Hermes Core treats
`completion.usage.prompt_tokens` as the authoritative single-request context
occupancy: `normalize_usage` reconstructs
`prompt_tokens = input + cache_read + cache_write`, the value seeds the usage
anchor (`agent/usage_anchor.py`), and the anchored figure is never deferred by
the preflight-compaction gate (`agent/turn_context.py::_preflight_request_tokens`).
The ACP `session/prompt` result `usage` is a per-turn **consumption sum** over
the server's internal model calls — `cachedReadTokens` accumulates each hop's
cached prefix — and is never a verified single-request occupancy reading. No
field on the current ACP surface is one, so none may seed the channel.

Issue #222 adds the single bounded exception, on the CACHE-BUCKET channel only: when a
gated anchor exists and the turn's result usage carries `inputTokens >= 0` with
`cachedReadTokens > 0`, the projection `r = cached / (input + cached)` in (0,1] stamps
`prompt_tokens_details.cached_tokens = min(anchor, round(r * anchor))` beside the
anchor, provenance-marked `cache_tokens_source`. The raw consumption sums still never
enter; the prompt side is untouched (#102 invariant survives); occupancy and compaction
see no change. Any gate miss — including runtimes whose result usage lacks these fields
(the 1.5.2 standalone) — leaves the bucket ABSENT, and every Core cache surface hides an
absent segment rather than printing a misleading zero. Because r ≤ 1 the projection can
never exceed the anchor, so a >100% hit rate is impossible before consumer-side clamps.

Issue #225 evolves that single exception from one terminal ratio into a measured per-hop
chain: the runtime's `usage_update` frames may carry `_meta.antigravity.turnUsage` —
cumulative per-model-call counters, monotonic within a `session/prompt` (user turn)
series and equal to the prompt's RESULT breakdown at its last snapshot. Each fold then
projects its own
consumed deltas (Δcached/(Δinput+Δcached), same cap and marker channel, stamped
`hop_delta_ratio_projection`) instead of sharing one terminal ratio across N folds — the
r/N session dilution measured after #223 ends. An intermediate fold whose next frame has not
landed yet (the cumulative series simply repeats — Δinput == 0 and Δcached == 0) now carries
the last MEASURED ratio forward under `hop_delta_ratio_carry_forward` instead of dropping its
bucket to absent while consumption keeps flowing; the carried value is capped at the fold's
prompt scale — the gated occupancy anchor when one exists, else the adapter-local estimate for
the real operational gap folds whose frames never landed in the segment (segment boundaries
clear the anchor). A measured true miss (Δinput > 0, Δcached == 0), a non-monotonic rebase or
a retire resets the carried ratio fail-closed. Every other gate miss
(non-monotonic rebase, cold zero-read hop, absent meta) falls back to the bounded #222 terminal
projection or stays absent, so no shape regresses and the Replay lane is untouched.

The estimate is honest about what it is: an adapter-observed lower bound at
transcript scale, deliberately missing the cache buckets by default (absence is honest;
a zero would be a claim), with only the #222 bounded ratio projection able to fill them
beside a gated anchor. Because the adapter pushes the priced transcript
itself, its estimate anchors Core at the scale of the text actually sent —
never at the server's inflated hop-sum. The same reading flows through Core's
sanctioned accounting path (`record_response_usage` → session usage rows), so
downstream token statistics see ACP turns as ordinary measured rows instead of
a usage-less blind spot.

Provenance is machine-checkable, not just asserted: the builder stamps
`estimated=True` on the object it returns, and the live canary fails any judged
turn whose surfaced usage lacks the marker (`usage_provenance_unmarked`) — a
transformed or halved server sum can pass value-equality checks but never the
marker. The prompt side is one occupancy ledger shared with the rotation
checkpoint: a resumed turn charges the prior registry occupancy plus the
continuation delta exactly once, a fresh replay (including one whose later
correction attempt resumes) anchors on the full replay text, image blocks are
priced at Core's live per-image cost (`agent.image_token_cost`, not base64
text length) because a valid anchor makes Core skip its own image-aware rough
estimate, and the registry retains the FULL generated output (text, reasoning,
tool names and arguments), not just the surfaced answer. Two deliberate
divergences: the rotation checkpoint saturates at the native token limit while
the surfaced estimate does not (above the cap saturation forces the next
rotation and the anchor keeps the honest scale), and video blocks ride the
flat per-image price as a documented approximation.

Known interaction (accepted limitation): Core's `normalize_usage` reads only
the numeric buckets, so the `estimated` marker does NOT survive into Core's
accounting — `calibrate_from_usage` and the usage anchor see the estimate as
if it were a measured reading. Pricing images at the table's current value
makes the calibration residual usually self-confirming, but the adapter's
rendered transcript and Core's text-only delta are computed differently, so
plausible estimator noise can persist into the EMA (key-scoped to the
adapter's `(model, base_url)`). Closing this properly needs an upstream Core
contract: preserve estimate provenance through `normalize_usage` and skip
image-cost calibration for estimated rows while still anchoring context
occupancy. Until then this is an accepted limitation, not a claim of exactness
— and the alternative (no usage at all) is the #102 blind spot this revision
closes.

The rule is semantic, not numeric: no magnitude gate can make a consumption sum
safe as an occupancy anchor, and the result breakdown needs none — it never
enters the channel at all. The gated anchor of issue #219 is the one exception
by measurement, not by gate-counting: its validity rules (`usage_update_valid`,
`nonnegative_usage_number`, `0 < used <= size`) are hardcoded in
`parked/usage_contract.py::occupancy_anchor_tokens`, and both engines consume
them through that single owner (`parked/conversation.py::_turn_usage`,
`client.py` completion assembly). There is no eligibility flag, no
configuration, and no compatibility layer. A future ACP surface exposing a
different verified occupancy source is likewise a design change to
`parked/usage_contract.py` first — never a local engine fork.

### Revision history

- **issue #102 (v0.9.2):** pinned `completion.usage=None` to close the
  contamination channel (see the S1–S4 samples below). Side effect: Core took
  its usage-less path for every ACP turn — no usage anchor, no per-model usage
  rows, and downstream reports (e.g. `hermes-kanban-capacity`) had to read the
  adapter's own durable store to see ACP usage at all.
- **estimated-usage channel (v0.13 revision):** the channel carries the
  adapter-local estimate instead of `None`. Contamination stays structurally
  impossible (the builder cannot see server readings), compaction anchors stay
  at transcript scale, and plugin-to-plugin coupling disappears: usage reaches
  consumers exclusively through Core's accounting path.
- **issue #219 (gated occupancy anchor):** measured on unified-CLI 1.5.29 by a
  two-turn isolated unit probe — hop deltas of `usage_update.used` track
  TOKENS (~500-scale) against a constant window `size`, not bytes, and behave
  as single-request context occupancy (gentle growth, no per-hop multiplication).
  The last frame passing every contract gate may now serve as the prompt-side
  anchor of `completion.usage`, stamped with `prompt_tokens_source` provenance;
  absent/invalid frames fall back to the local estimate exactly as before.
  The #102 cutoff is untouched: the `session/prompt` result breakdown (per-turn
  consumption sum) still never enters the channel in any form.
- **issue #222 (bounded cache-hit ratio projection):** Core's three cache surfaces all
  read normalized buckets and hide absent ones; the measured multi-hop split (occupancy
  anchor ≈11k vs hop-sum consumption inputTokens ≈21.5k + cachedReadTokens ≈44.5k)
  motivated exactly one gated derived quantity: r = cached/(input+cached) projected onto
  the anchor, capped at it, stamped on the cache-bucket channel with a provenance marker.
  A read-only seam probe against installed Core normalization confirmed inclusive
  handling without double-count (the canonical prompt property stays exactly at the
  anchor; buckets sum back to it). Every gate miss keeps today's absent-bucket behaviour.
- **issue #225 (measured per-hop delta projection):** the preserved hop-probe evidence on
  unified-CLI 1.5.29 showed `usage_update` frames carrying `_meta.antigravity.turnUsage` —
  cumulative per-model-call counters, monotonic within a `session/prompt` (user turn) series, one snapshot
  right before each handoff, and the last prompt's final snapshot equal to its RESULT
  breakdown. Each fold now projects ITS OWN consumed deltas (Δcached/(Δinput+Δcached) onto
  the anchor, capped, stamped `hop_delta_ratio_projection`) instead of sharing one terminal
  ratio across N folds — ending the r/N session dilution measured after #223. Folds whose
  frames have not landed yet carry the last measured ratio forward (`hop_delta_ratio_carry_forward`,
  capped at the fold's prompt scale — anchor or local estimate — same inclusive bound) instead
  of dropping to absent while the next snapshot is merely in flight; the real operational gap
  folds arrive with no frame at all (segment boundaries clear the anchor), which is the
  dashboard hit-share distortion fix. A true miss, a rebase or a retire resets it fail-closed.
  Non-monotonic
  observations rebase the chain fail-closed (that segment's bucket stays absent); a cold
  first hop with zero cache reads projects nothing; meta absence anywhere falls back to the
  bounded #222 terminal projection unchanged, so the Replay lane and the 1.5.2 standalone
  keep exactly their previous behaviour. The chain resets on each new `session/prompt` in
  `_start_prompt()` (issue #293 — including `continue` and in-place model `switch`, also
  clearing the carried ratio) and on `_retire()` — handoff resumes (`resume_held`) continue
  the same in-flight prompt and keep measuring across hops (the dilution fix depends on it).
- **issue #292 (per-hop output/thought delta on thinking models):** live wire captures on
  unified-CLI 1.6.2 (thinking models, multi-hop tool calls across two consecutive
  `session/prompt` turns) confirmed `_meta.antigravity.turnUsage` carries cumulative
  `outputTokens` and `thoughtTokens` (with `outputTokens` inclusive of `thoughtTokens`),
  monotonic within a `session/prompt`, resetting to zero on each new `session/prompt`
  (`continue`), arriving 0.6–3.3 ms before each tool handoff and before `end_turn`, and
  matching `prompt_result.usage` at the terminal snapshot. Because streamed
  `agent_thought_chunk` / `agent_message_chunk` text under-counts thinking tokens (~4–5x in
  the probe), Parked-MCP now derives `completion_tokens` from `ΔoutputTokens` (and
  `reasoning_tokens` from `ΔthoughtTokens` when cleanly present and monotonic) on the same
  `#225`/`#293` `_hop_wm` / `_hop_seg_base` chain, stamping
  `completion_tokens_source = "hop_delta_output"`. Missing fields, zero deltas, and
  non-monotonic decreases (`_hop_dirty`) fail closed to `estimate_tokens(...)` under
  `completion_tokens_source = "local_estimate"`. The `#102`/`#219` prompt-side occupancy
  anchor, cache projection, local `_gen_output_est`, and `estimated=True` marker are
  unchanged; `scripts/acp_live_canary.py::_surfaced_collides` exempts the
  provenance-marked `hop_delta_output` bucket mirroring `#219`'s
  `usage_update_occupancy` exemption while keeping `total_tokens` and unmarked buckets
  fail-closed.

### Why: the 2026-11-26 production samples (anonymized S1–S4)

The server's per-turn `cachedReadTokens` reached 861,529 against a ~57K durable
transcript (15x) and 6.03M against ~140K (43x). The cache bucket alone seeded
anchors up to 1.09M against a 1,048,576 window, firing premature compactions
while the real transcript was small. S4's shape defeats every magnitude gate:
`inputTokens≈0` passes growth gates and 861,529 passes any window cap — the
inflation mode moves the mass into the ungated field. This is why #6, #87 and
#99 (plausibility, 8x growth, window cap) each passed CI and still lost: they
policed a channel that must not exist.

## Retired machinery (issue #102 debt cleanup)

With the server-reported breakdown excluded from the usage channel, the
following were removed from both engines (not dormant — deleted; history lives
in git):

- the 8x growth-consistency gate and its tolerance constants (#87/#6);
- the first-turn plausibility gate (#87);
- the active-model context-window cap and its per-model limit tracking (#99);
- per-conversation `(reported, local)` baseline storage;
- the machine-wide consumption-semantics **verdict** store, `agentInfo`
  identity extraction, and `server_consumption_semantics` telemetry key (#6);
- the drop counters `dropped_semantics_unverified` and
  `dropped_inflated_turn_usage`;
- the prompt-result usage parser (`_turn_usage_from_prompt_result` /
  `_consumption_from_prompt_result`) — the breakdown is no longer parsed at all.

## What consumption telemetry still exists (and what it does NOT claim)

`usage_update` frames remain visible as explicitly-scoped, non-billing
telemetry. Nothing here is an invoice or a quota reading; the scope label is
the static `unverified_server_semantics` for every identity (the
behavioral-verdict ladder that used to promote it is retired). The one gated
exception lives in the contract section above: a frame passing every gate may
anchor the prompt side of `completion.usage` with provenance marking (#219) —
that promotion is measured occupancy at token scale, not billing.

### Two different data classes — what is kept, what is lost

- **Prompt-result usage** (the `usage` object inside the `session/prompt`
  RESULT: `inputTokens`/`outputTokens`/`thoughtTokens`/`cachedReadTokens`/
  `totalTokens`) is DISCARDED by both engines: only `stopReason` is read from
  the result; the numeric breakdown is parsed nowhere, stored nowhere, and
  exported nowhere (the parked engine's former parser was deleted as dead
  code with #102). This is the cumulative-consumption class that poisoned
  Core's occupancy anchor (S1–S4); its loss is intentional and it must never
  be re-admitted into any path reaching `completion.usage`.
- **`usage_update` frames** (per-model-call `used`/`size` observations
  streamed as `session/update` notifications) are KEPT, per engine:
  - Replay: `context_occupancy` + `turn_consumption` on the completion's
    `antigravity_usage_telemetry` attribute, plus durable `usage_totals` in
    `cache/antigravity-acp-sessions.json` (below).
  - Parked-MCP: the completion's `antigravity_usage_observations` attribute
    (latest occupancy reading plus frame token fields), explicitly
    unverified, plus the same durable `usage_totals` (below) — since issue
    #124 the parked engine writes through the store the Replay engine uses,
    so switching engines no longer blinds per-session usage readers.
- **Core `/usage` and downstream token statistics**: `completion.usage`
  carries the adapter estimate, so Core's `record_response_usage` records
  per-model usage rows for ACP turns as ordinary measured rows
  (`billing_provider=antigravity-acp`). These are adapter-observed estimates,
  not billing: consumers that render them must mark them as estimates (the
  `hermes-kanban-capacity` report prints `(추정)` on bridge-provider rows) and
  must never read them as invoices or quota readings. Before this revision the
  rows were absent (usage-less path); before #102 they carried inflated sums
  (S2: 6.03M cache-read tokens on a ~140K-token transcript).

No new telemetry system was introduced: every kept field rides the
pre-existing attributes and state file above.

- `context_occupancy` in `antigravity_usage_telemetry`: the latest valid
  in-turn frame reading (`used`/`size`), `is_billing_usage: false`.
- `turn_consumption`: sum of valid nonzero frames observed inside the
  adapter's own in-flight `session/prompt` window, this turn.
- durable `usage_totals` in `cache/antigravity-acp-sessions.json`:
  per-Hermes-session sums keyed ONLY by the explicit Hermes session ID
  (never guessed; absent ID → no entry). Written by BOTH engines through the
  single owner `parked/usage_store.py` (issue #124); engine attribution is
  deliberately NOT split — one session's totals merge across engine
  switches. Schema `antigravity-acp-usage-totals-v1` with `summed_tokens`,
  `by_model`, `frames_observed`, timestamps, opaque native-session hash, and
  provenance `acp.usage_update.delta_sum(main-agent-only, may under-report,
  semantics unverified)`. `by_model` keys are the engine-recorded model
  string (the session's effective model id when known, otherwise the
  requested model or `antigravity-acp` — which may include a thinking-suffix
  composite id when selected), except the reserved `__unattributed__` bucket
  used when carrying forward legacy/pre-`by_model` mixed sums.

Accumulation is gated on structural lifecycle only, each rejection naming
itself in `usage_drop_counters`: whole-frame validity (`dropped_invalid`),
prompt-turn window (`dropped_outside_prompt_turn` — model-switch re-reports
and session-init placeholders land here), zero placeholders (`dropped_zero`),
missing identities (`dropped_no_session_identity`, `dropped_no_native_session`).
Frames are protocol-validated once in `parked/usage_contract.py`
(`usage_update_valid`, `nonnegative_usage_number`) — the single owner shared by
both engines; neither engine may re-bind these names (AST-enforced in
`tests/test_usage_contract_single_owner.py`). The durable store itself
(`parked/usage_store.py`: totals, counters, path, locks, atomic IO) is under
the same single-owner gate since issue #124; the Replay registry
(`conversation_state.py`) keeps its `add_usage_delta`/`note_usage_frame` API
only as delegation.

Window enforcement differs by engine shape (issue #124 decision): Replay
observes window-external frames in its handler and counts them as
`dropped_outside_prompt_turn`; the parked engine filters them at the session
boundary (`parked/session.py`'s `prompt_active` gate) BEFORE the durable
writer, so such frames neither sum nor count there. Neither engine may
accumulate a window-external re-report; the counter difference is diagnostic
only (pinned in `tests/design_c/test_c_usage_store.py`).

### Read contract (downstream consumers)

`usage_totals[<hermes_session_id>]` is fleet DIAGNOSTICS: observed server
processing for that Hermes session across BOTH engines and any engine switch.
`summed_tokens` is never billing, never context occupancy, and may under-report
(zero-delta frames are omitted; subagent calls excluded). `usage_drop_counters`
is additive fleet diagnostics, engine-merged. Entries are keyed by Hermes
session id only; the native ACP session appears solely as its opaque hash.

Per-turn token STATISTICS for consumers (e.g. the `hermes-kanban-capacity`
usage report) come from Core's accounting path — the estimated
`completion.usage` recorded as session usage rows — not from this store. No
consumer may read this adapter-private file; the only sanctioned boundary
between the adapter and any usage consumer is Hermes Core.

Known limits: the server omits zero-delta frames and excludes subagent calls,
so sums may under-report; there is no input/output split; failover-replayed
attempts' frames are not merged into the surfaced turn. When no valid frame is
observed the fields are `null` — a fabricated zero would suppress Core's
estimate, so it is never emitted.

Telemetry shape (all-null `request_usage` is the steady state, by contract):

```json
{
  "schema_id": "antigravity-acp-usage-v1",
  "status": "unavailable",
  "provider": "antigravity-acp",
  "model": "<requested model>",
  "request_usage": {
    "input_tokens": null, "output_tokens": null, "cache_read_tokens": null,
    "cache_write_tokens": null, "reasoning_tokens": null
  },
  "native_session_id_hash": "sha256:<opaque>",
  "turn_id_hash": "sha256:<opaque>",
  "context_occupancy": null,
  "turn_consumption": null
}
```

The native ACP session ID and per-turn correlation are SHA-256 opaque hashes
only. No prompt text, raw native IDs, credentials, or vendor payloads.

## Existing-anchor lifecycle (operational note)

A pre-#102 contaminated in-memory `agent._usage_anchor` is NOT cleared by a
missing usage reading, but under this revision every ACP turn supplies the
adapter estimate, and Core's `record_response_usage` re-anchors on every
usable reading — so the next recorded turn REPLACES a tainted anchor with the
honest estimate and the compression gate stops firing early. A restart is not
a reset: Core persists the anchor on the session row
(`model_config._usage_anchor`) and restores it into a resumed session whenever
the durable transcript still matches its fingerprint; the restored anchor
survives until the next recording replaces it. No silent database rewrite is
performed by this release. This is pinned by
`test_tainted_anchor_is_replaced_by_estimated_usage_recording` in the upstream
lane, which drives Core's real `record_response_usage` for both the poisoning
turn and the later estimated-usage turns.

## Account-quota hook (issue #220) — independent of this channel

The bundled unified CLI quota query rides a separate profile-hook boundary
(`parked/account_usage_fetch.py`, both engine profiles): lane queries run in
unified-CLI mode only, behind the declared pins' env replica, and a standalone
runtime returns `None` with zero subprocesses. The exact subprocess argv is
`<resolved managed antigravity CLI> usage --json` — there is no
`--output-format json` form. Queries bind to the active Hermes profile only:
the managed CLI and account registry resolve solely from that profile's
declared launch env, a single-account profile uses only its own managed
isolated home, and the TTL cache key includes the profile home; anything
unresolvable returns `None` with zero subprocesses (no ambient launch-env
fallback). It reads and writes nothing on the
`completion.usage` channel above — the #102/#219/#222 invariants are untouched by
design, and the two boundaries share no state.

## Validation strategy: CI vs live canary

CI PASS is not equivalent to "the production outage is solved"; the layers and
their honest limits are recorded here so nobody re-conflates them.

### CI (credential-free, every PR — no new workflows)

- Engine contract (both engines + stateless `llm_backend`):
  `tests/test_130_client_delta.py`, `tests/test_fake_acp_e2e.py` (incl. the
  S4-shaped e2e), `tests/design_c/test_c_usage_semantics.py`,
  `tests/design_c/test_c_usage_store.py` (issue #124 durable writer),
  `tests/test_llm_backend_policy_e2e.py`, `tests/test_121_client_stabilization.py`.
  These prove: on ANY server-reported shape (plausible, inflated, S4,
  malformed) the usage channel carries only the adapter estimate or the gated
  occupancy anchor — never a result-breakdown reading — consumption telemetry
  survives with the honest scope, and no gate state exists (`RETIRED_NAMES`
  removal pin in `tests/test_usage_contract_single_owner.py`). The #219 gate
  matrix and fallback shapes live in `tests/test_usage_occupancy_anchor.py`
  (contract unit) and `tests/design_c/test_c_usage_occupancy.py` (engine). The #222
  projection gate matrix lives in `tests/test_cache_ratio_projection.py` (contract
  unit) and `tests/design_c/test_cache_ratio_parity.py` (engine); the #225 hop-delta
  gates live in `tests/test_hop_delta_projection.py` (contract unit, including the
  simulated sixty-fold dilution resolution and the carry-forward ratio gates — None vs
  0.0 true-miss distinction) and `tests/design_c/test_hop_delta_parity.py`
  (engine parity: per-segment measured buckets, non-monotonic fail-closed + recovery,
  meta-absent terminal fallback, and the carry-forward witnesses — frame-gap folds keep
  the ρ/(1+ρ) hit share on both prompt scales (anchor-present and frameless local-estimate
  operational shapes), true miss / cold start / dirty rebase / retire all suppress);
  the inclusive-
  normalization seam pin rides `tests/test_upstream_hermes_runtime_contracts.py`.
- Core boundary (upstream-compatibility job, unmodified Hermes):
  `tests/test_upstream_hermes_runtime_contracts.py` — FULL-PATH regressions
  on the measured S1–S4 incident reports plus C1/C2 controls. RED feeds the
  pre-#102 completion shape through Core's real `record_response_usage`
  (normalize_usage → anchor → `_preflight_request_tokens` →
  `ContextCompressor.should_compress`): all four incidents poison the anchor
  and fire the compression gate against the true transcript. GREEN drives the
  SHIPPED Replay and Parked-MCP engines against the same reports: the anchor
  forms at adapter-observed (probe) scale only, never wire scale, and the gate
  never fires early. A lifecycle test pins that an existing tainted anchor is
  REPLACED by the next estimated-usage recording through the same real
  recording path.
- Red→Green evidence: the contract tests fail against `c52bc8e` (pre-fix)
  — verified in a throwaway worktree — and pass on this branch.

### Live credentialed canary (`scripts/acp_live_canary.py --parked-mcp`)

The canary is a SMOKE + semantic-regression lane against the real server, not
an endurance test:

- Smoke: connection, model selection, plain response, one parked MCP tool
  round with sentinel delivery, same-session follow-up, cancellation,
  direct-child teardown.
- Semantic regression (`usage_contract` verdict): for EVERY judged turn, the
  server's actual prompt-result usage is read off the wire and the engine's
  surfaced `completion.usage` is inspected against three independent signals.
  Any surfaced bucket equal to a server-reported figure →
  `surfaced_consumption_sum` FAIL (production breach shape, checked first).
  Issue #219 relaxes none of these rules: the gated anchor rides usage_update
  frames — a different channel than the result breakdown compared here — and an
  anchored value colliding with a reported figure still fails closed.
  Missing usage channel → `usage_channel_missing` FAIL. Marker not strictly
  `estimated=True` → `usage_provenance_unmarked` FAIL. The marker is a stamp
  CONVENTION (a boolean any hand-built object could set), not proof by
  itself: the AST shape gate (only the contract module may construct
  usage-shaped objects in the plugin tree) and the floor below are BOUNDED
  checks, not proof — they catch the historical breach shape and any
  under-pricing of the observed transcript, but a deliberately forged value
  that is marked, non-colliding, and above the transcript floor would pass.
  Non-numeric or negative totals → `surfaced_total_not_numeric`
  FAIL (fail closed). Surfaced total below the transcript the canary
  independently estimated for that turn → `estimate_below_observed_transcript`
  FAIL (a marked but arbitrary value cannot price less than the text it must
  have covered). All signals clean → `estimated_usage` PASS. Server never
  reported usage → the contamination channel was not exercised
  (`estimated_no_server_report`), noted in the summary.
- NOT covered by the canary (CI-only or unverified): long multi-hour
  endurance, real Core-side compaction decisions in the canary process, and
  anchor lifecycle across restarts. Treat those as NOT RUN unless separately
  executed. The judged-turn set is the final tool-round completion plus the
  follow-up turn (paired by prompt id when the server reports ids); earlier
  tool rounds of the same request are not individually judged in CI — the
  AST shape gate and the ledger unit tests cover their construction.

## Downstream ownership

This repository owns only the provider-boundary attribute and the fake-ACP
contract tests. It does not change or deploy Hermes Core, installed PAR
files, user profiles, databases, or running services.

- Hermes Core owns extraction and persistence of the response-level
  metadata. It must preserve provider/model identity and an explicit
  unavailable status rather than normalize missing request usage to numeric
  zero, and it owns how its own usage recording, session rows, and reporting
  surfaces interpret a provider that reports no billing usage.
- The adapter supplies provider/model plus opaque ACP session/turn
  correlations. Downstream attribution (profiles, tasks, runs, worker
  sessions) comes from the caller's execution context; those IDs are not
  inferable from ACP's prompt protocol and must not be fabricated here.

Downstream consumers that need persistence or reporting regressions for the
"provider reports no billing usage" case must add executable tests in their
own repositories; this repository pins only the provider-side boundary.

## Credential-free quick run

```sh
python -m pytest -q \
  tests/test_130_client_delta.py \
  tests/test_fake_acp_e2e.py \
  tests/test_121_client_stabilization.py \
  tests/test_usage_telemetry_contract.py \
  tests/test_usage_contract_single_owner.py \
  tests/test_usage_occupancy_anchor.py \
  tests/test_cache_ratio_projection.py
```

The upstream-boundary file runs only in the upstream-compatibility job
against an installed official Hermes checkout.
