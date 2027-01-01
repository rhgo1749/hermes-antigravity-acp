# Changelog

Tagged releases also ship as GitHub Releases carrying the same notes; this
file starts at v0.13.0 because that release switched the default official
runtime.

## v0.13.17 — 2027-01-02

- **#328:** Neutralize whitespace-delimited built-in and server-advertised
  slash commands in ACP prompt text for both Parked and Replay, preventing
  unintended command expansion in user text, replayed history, and tool output.
- **#317:** On macOS, force file token storage for isolated unified CLI homes
  and mux lanes; allow `AGY_CLI_AUTO_COMPACT_OVERRIDE` through managed spawns.
- **#318:** Log routine declared MCP bridge lifecycle frames at DEBUG instead
  of WARNING while retaining warnings and permission enforcement for unsafe
  or unverified tool activity.
- **#322:** Reap idle warm Parked children periodically in the background,
  respecting the existing idle TTL and protecting active or handed-off turns.
- **#323:** Split oversized cold-replay units into priming prompts and apply
  tiered slimming to older tool content to preserve more conversation history.
- **#326:** Reconcile verified Core history rewrites with warm sessions and
  durable `disk_resume` hashes; unverified edits still fail closed and legacy
  checkpoints retain exact-prefix matching.
- **#324:** Group model-picker quota windows by model group, show the limiting
  window, and refresh cached windows at reset.
- **#316:** Add opt-in `warm_tool_text_prompt` (default `false`) to deliver
  large MCP tool text through warm follow-up prompts, with cold-replay fallback.
- **#321:** Add opt-in `warm_tool_image_prompt` (default `false`) for native
  image delivery on image-capable warm sessions, with cold-replay fallback.
- **#327:** Add opt-in `standby_warm` (default `false`), a single pre-warmed
  child for matching keyed conversations; it honors the idle limits and adds
  approximately 300–400 MB of idle RSS when enabled.

## v0.13.16 — 2026-12-31

- **#310:** `disk_resume` checkpoints now preserve a deterministic
  `mcp_server_name` (`hermes-<8hex>`), preventing MCP tool-prefix mismatch
  against the prior trajectory and orphan schema-cache accumulation on
  resume; tampered checkpoints fail closed and guest random names are
  preserved.
- **#312 / #313:** Added opt-in `detach_long_calls` (default `false`;
  `HERMES_ANTIGRAVITY_ACP_MCP_DETACH_LONG_CALLS=1`). For tool calls over
  170s, only the native prompt is cancelled instead of retiring the whole
  warm session, and a subsequent `session/prompt` delivers text and native
  image results; if cancellation does not settle or the connection drops,
  it falls back fail-closed to retire + cold replay.
- **#314:** Upstream `NousResearch/hermes-agent` `main` compatibility sync:
  `home_retirement` snapshot, priority import of
  `agent.compaction.image_token_cost` with legacy-path fallback, and seam
  test false-positive updates.

## v0.13.15 — 2026-12-30

- **#307 / #308:** Third-party (server-side model) quota digests
  (`⚠ Third-party quota reached.`, `⚠︎ Third-party quota reached.`, and
  the bare `Third-party quota reached.`) are now classified as quota
  exhaustion in `parked/vendor_digest.py` and `scripts/antigravity-acp-mux.py`,
  so Parked surfaces `RateLimited`/fails over, Replay recovers on retry,
  and mux lanes fail over instead of returning the digest as a normal answer.

## v0.13.14 — 2026-12-30

- **#301 / #302:** `_normalize_schema_types()` now emits
  `"additionalProperties": true` for free-form `object` schemas, so
  `agy_acp_server` tool-argument validation no longer rejects them.
- **#304 / #305:** Multimodal tool results (`vision_analyze`,
  `browser_exec`, and similar) or attached `steer_messages` carrying inline
  images now promote `resume_held` to `"replay"`, bypassing `agy 1.6.4` MCP
  image offloading; `render_replay` `role == "tool"` trimming uses
  `_trim_content_with_images` so oversized multimodal tool results keep
  their images; `discover_models()` declares per-model
  `supports_vision: true` for vision-capable models the server actually
  offers, including collapsed base ids.
- **#303:** CI `macOS arm64` lane moved to `macos-latest` and upstream
  `agent.compaction.usage_anchor` compatibility was followed.

## v0.13.13 — 2026-12-26

### Vendor orchestrator planner mode-transition frames (`exit_plan_mode` / `enter_plan_mode`)

- **#298 / #299:** Two-phase orchestrator models (for example
  `gemini-pro-orchestrator-neon`) emit vendor-internal planner
  mode-transition frames (`exit_plan_mode` and, on re-plan,
  `enter_plan_mode`) that previously tripped the Parked-MCP `#81`
  native-tool tripwire, dropping the connection and triggering repeated
  cold-replay retry loops that burned 5-hour quota. Live wire captures
  against unified Antigravity CLI (`1.6.2` launcher directory,
  `agentInfo.version: "1.6.4"`) verified both frames are side-effect-free
  `tool_call`/`tool_call_update` notifications (`kind: "other"`, no
  `session/request_permission`, no `_meta`/`locations`/`content`/`rawOutput`,
  no workspace writes). `parked/permission.py` now adds
  `_vendor_planner_mode_transition()` alongside `_vendor_planner_update_steps()`
  (`#209`) inside `PermissionGate._suppresses_tripwire()` only (below the
  explicit-`_meta` rejection gate), allowing exact `{"plan": str}` for
  `exit_plan_mode` and `{"reason": str}` for `enter_plan_mode` while
  failing closed on any surplus/swapped/non-string key, populated
  `locations`/`content`, `_meta`, or split-brain `rawInput`/`args`.
  `decide()` remains untouched and keeps rejecting permission requests
  for both names (`#81` invariant preserved).

## v0.13.12 — 2026-12-26

### Multi-turn cache bucket recovery, per-hop output/thought deltas, and configurable collect window

- **#293 / #294 (reported by @BMnandu):** In the Parked-MCP engine,
  `_meta.antigravity.turnUsage` restarts from `0` on each new
  `session/prompt` (user turn) rather than accumulating across the entire
  native session. `_start_prompt()` now resets `_hop_wm`, `_hop_seg_base`,
  `_hop_dirty`, and `_last_hop_ratio` while leaving `resume_held`
  continuations untouched, preventing false non-monotonic resets from
  dropping projected cache buckets on `continue` turns.
- **#292 / #295 (reported by @BMnandu):** Verified on unified
  Antigravity CLI `1.6.2` that `usage_update._meta.antigravity.turnUsage`
  reports monotonic per-hop `outputTokens` and `thoughtTokens` before
  tool handoffs and `end_turn`, resetting on new `session/prompt` turns.
  `parked/usage_contract.py` and `parked/conversation.py` now compute
  `completion_tokens` (and `reasoning_tokens`) from per-hop deltas under
  `completion_tokens_source = "hop_delta_output"`, falling back
  fail-closed to `estimate_tokens(...)` (`"local_estimate"`) when fields
  are missing, zero-delta, or non-monotonic. Preserves `#102`/`#219`
  prompt occupancy, `estimated=True`, and cache-projection contracts;
  `scripts/acp_live_canary.py` exempts only the explicit
  `hop_delta_output` provenance marker from exact-collision failure.
- **#292 / #295 / #296:** Added `collect_window_seconds`
  (`type: float`, clamped `0.0`..`5.0`, overridden by
  `HERMES_ANTIGRAVITY_ACP_MCP_COLLECT_WINDOW_SECONDS`) to `plugin.yaml`,
  `parked/plugin_config.py`, and `parked/conversation.py`, and lowered
  its default from `0.3` to `0.05` seconds after live CLI `1.6.2`
  measurements showed strictly sequential `tools/call` dispatch (6/6
  trials) and `usage_update` arriving `1.55–5.32 ms` ahead of
  `tools/call` (0/50 inversions), saving `250 ms` per tool-call hop.

## v0.13.11 — 2026-12-26

### Unmanaged `PATH` `agy` fallback and opt-in prompt-limit canary probe

- **#271 (thanks @forgegod):** `parked/launcher.py:resolve_launcher()`
  now falls back to an unmanaged `agy` binary found on `PATH`, as
  `(path, ["acp", "--process-per-session"])`, after the managed
  `antigravity-acp-cli` / `antigravity-acp-official` launchers and
  before the bare-name fallback, logging an `INFO` notice when the
  fallback is used. All provider surfaces (Parked, Replay,
  `discover_models`, `fetch_account_usage`) share the single fallback
  decision. Backed by precedence, logging, and `ProviderProfile`
  integration tests in `tests/test_launcher_resolver.py`.
- **#270 (thanks @forgegod):** Added the opt-in, head+tail canary
  probe `scripts/probe_prompt_limit.py` to measure an ACP server's
  single-prompt UTF-8 byte ceiling and detect silent tail clipping
  (a `stopReason: end_turn` reply with the tail dropped). It never
  runs during normal Hermes startup or model discovery, reuses
  `process_teardown.terminate_process_tree` and
  `AGY_CLI_DISABLE_AUTO_UPDATE=true`, drains no stderr pipe, and
  handles agent-to-client requests. Backed by regression tests in
  `tests/test_probe_prompt_limit.py`.

## v0.13.10 — 2026-12-25

### Windows isolated-home profile pinning and concurrent auxiliary guest routing

- **#286 (thanks @kieuanhson) / #288:** On Windows (`os.name == "nt"`),
  isolated-home and mux lane env builders pinned `HOME` and `GEMINI_HOME`
  while leaving `USERPROFILE`/`HOMEDRIVE`/`HOMEPATH` pointing at the host
  profile, causing the unified CLI (`1.6.2`) to read personal
  `settings.json` (e.g., `toolPermission: always-proceed`), bypass
  `session/request_permission`, and trip the `#81` native-tool
  cancellation gate on Hermes MCP calls. `parked/_upstream.py`,
  `replay/acp_transport.py`, `login.py`, `parked/account_usage_fetch.py`,
  and `scripts/acp_mux.py` (via shared `_pin_lane_home_env`) now pin
  `USERPROFILE` and `HOMEDRIVE`/`HOMEPATH` for drive-letter paths (and
  clear `HOMEDRIVE`/`HOMEPATH` for UNC/drive-less paths), while keeping
  `APPDATA`/`LOCALAPPDATA` and `#81` fail-closed behavior untouched.
  Backed by a cross-surface poisoned-env regression test that runs on
  both Linux and Windows CI.
- **#287 (thanks @kieuanhson) / #289:** Concurrent auxiliary calls (such
  as parallel `vision_analyze` invocations) shared one
  `auxiliary:<task>` affinity slot and retired each other with
  `superseded by a newer request`. `Conversation.begin()` now routes
  overlapping auxiliary calls (`get_auxiliary_call_task()`) on a live,
  non-stateless conversation to a stateless guest (`{"guest": True}`)
  instead of retiring the live generation — preserving `#144`/`#159`
  warm-slot reuse for sequential calls, keeping `resume_held`
  continuations on the owner, and preserving main-session
  cancel/supersede semantics. `Registry.guest()` now forwards a
  defensive copy of `self._env_source` to preserve active-profile env
  scoping.

## v0.13.9 — 2026-12-25

### Unified CLI 1.6.2 pin, Parked `end_turn` quota failover fix, and CI/upstream sync

- **#280:** Bumped the default unified Antigravity CLI pin from `1.5.32`
  to `1.6.2` across the runtime registry, documentation, and verification
  contracts.
- **#281 (thanks @Mu4096) / #282:** In the default Parked-MCP engine
  (single-account setups), unified CLI quota-exhaustion digests returned
  under `stopReason: "end_turn"` were not classified as `RateLimited`,
  preventing `max_failovers` and Hermes `fallback_providers` from
  activating. In-band quota digests under `end_turn` (when no tool
  activity occurred in the turn) now raise `RateLimited`, backed by
  end-to-end regression tests across the unmodified Hermes Core fallback
  seam and `antigravity-acp-mux` multi-account failover.
- **#276 / #283:** Fixed live-canary judge false positives for meta-less
  bridge permissions and `#219` occupancy anchors, and aligned the
  live-canary `usage_contract` verdict documentation with the judge.
- **#277:** Added `CONTRIBUTING.md` and a pull-request checklist template.
- **#278 / #279 / #284:** Stabilized CI and synced upstream Hermes
  `main` compatibility: accepted `main`'s digest-named provider snapshot
  slot, synchronized the `design_c` child-spawn-after-close regression
  test on spawn entry, and added the new top-level `hermes_sdk` package
  to `HERMES_TOP_LEVEL_SNAPSHOT`.

## v0.13.8 — 2026-12-22

### Default CLI launcher resolution fixed; single launcher resolver

- **#272 / #273 / #274:** A fresh default (CLI) install creates only
  `antigravity-acp-cli` and no `launch_config.json`, but the plugin
  resolved only `antigravity-acp-official`, so `create_client()` raised
  `FileNotFoundError` and `discover_models()` came back empty. Launcher
  resolution is now a single shared resolver
  (`parked/launcher.py`) returning the paired `(command, args)` for both
  engines: explicit env override, stored `launch_config.json`, absolute
  pin, managed `antigravity-acp-cli`, then `antigravity-acp-official`.
  Explicit commands no longer inherit another target's args, and
  `install_acp.py verify` now checks the installed plugin's own resolved
  `process_command` instead of only the installer's calculation. A
  default-runtime `cli-clean-room` CI lane (install -> verify -> provider
  probe with only `antigravity-acp-cli` present) guards the regression.
  Users who worked around #272 in v0.13.7 by writing a temporary
  `launch_config.json` pointing at `antigravity-acp-cli` can remove it
  after upgrading; the resolver finds the managed CLI without one.

## v0.13.7 — 2026-12-21

### Unified CLI auto-update disabled for managed spawns

- **#267 / #268:** Force `AGY_CLI_DISABLE_AUTO_UPDATE=true` at every
  managed child-env assembly — Replay and vendored Parked env builders,
  final spawn seams, login, account-usage fetch, mux, and the health-check
  probe — without widening any env allowlist, so the pinned unified CLI
  binary can no longer be overwritten in place by its built-in
  auto-updater. Launcher-not-managed refusals now carry a recovery hint
  (re-extract from the retained publisher archive, or re-run the
  installer).

## v0.13.6 — 2026-12-20

### Active-profile-bound usage reads and hidden paste input

- **#264:** Bound the on-demand account-usage hook to the active Hermes
  profile only — the managed CLI, registry, and isolated home resolve from
  the profile's declared launch env, never from ambient launch-env pins —
  with a TTL cache keyed on the active profile home, resolved CLI, and
  queried lane homes; unresolved profile/CLI/home fails closed with zero
  subprocesses instead of falling back to an ambient single query.
- **#264:** Corrected the usage invocation wording to the exact
  `usage --json` form and hid the login paste-code prompt behind TTY-only
  `getpass` input, refusing non-TTY input so the code is never echoed.

## v0.13.5 — 2026-12-20

### Parked usage-anchor fallback and held-call history replay

- **#261 (`Closes #259`):** Rebased adapter-local fallback counters from
  positive validated `#219` occupancy anchors, protected rounded-zero anchors
  from serving as a fallback baseline, and guarded `_drain_updates()`
  text/reasoning/usage frames against stale retired generations.
- **#262 (`Closes #260`):** Tracked `prefix_drifted` across `resume_held`,
  intermediate hops, and durable checkpoints so a history rewrite during a
  held tool call replays cleanly at the next safe boundary without
  re-executing or dropping completed tool results.

## v0.13.4 — 2026-12-19

### Parked failure handoff, inline audio, and native-video cleanup

- **#256 (`Refs #255`):** Fixed a race in `_open_interruptibly()` and
  `_resume_or_replay()` where worker-thread failure cleanup called `conn.close()`
  after advancing `self.gen`, allowing slow teardown to mask real `auth`,
  `model-unsupported`, and `quota` failures as `"superseded by a newer request"`.
  Classified failures now use `_OpenFailure` and `_drop_failed_connection` so
  connection teardown does not advance the generation before the polling thread
  handles the failure.
- **#253 (`Closes #249`):** Added Parked inline audio block mapping for
  `input_audio` parts (Link 3): `[audio #m]` markers plus inline
  `{"type":"audio"}` blocks, with count and 2 MiB caps and no `resource_link`
  fallback. The `#81` permission gate remains unchanged.
- **#252 (`Closes #251`):** Retired the unused native-video `resource_link`
  path from the opt-in Replay engine and cleaned up its documentation and tests.

## v0.13.3 — 2026-12-18

### Multimodal media contract docs, versionless launcher resolution, zero-tool routing guidance (#245, #246, #247)

- Document the multimodal media contract: which media types ride each engine
  path (parked vs opt-in replay), including the replay `resource_link` video
  route behind `HERMES_ANTIGRAVITY_ACP_NATIVE_VIDEO=1` (#245).
- Resolve and unwrap versionless managed launchers in the mux so declared pins
  can name the stable launcher instead of a versioned binary path;
  `install_acp.py status/verify` reports stale `.par` pins with the
  versionless-launcher recommendation (#246).
- Inject zero-tool routing guidance (`NO_TOOLS_ROUTING_NOTE`) at the head of
  the system band on turns that declare no tools, closing the nested
  image-analysis blind spot where a model could retry native tools or an MCP
  vision tool against an empty declared set; the fail-closed permission/
  tripwire gate (#81) is unchanged (closes #244) (#247).

## v0.13.2 — 2026-12-17

### Unified-CLI in-band quota digest classification (#241, #242)

- Classify unified-CLI in-band `"Individual quota reached."` assistant digests
  (warning glyph with/without VS16 and bare turn-head sentence) as vendor `quota`
  failures in both `parked/vendor_digest.py` and `scripts/antigravity-acp-mux.py`,
  with multi-chunk head buffering and strict start-of-turn anchoring, restoring
  lane cooldown and bounded failover before native tool activity.

## v0.13.1 — 2026-12-17

### Unified CLI pin bump to `1.5.32` (#236)

- Bumped the pinned unified Antigravity CLI from `1.5.29` to `1.5.32` across
  registry, login driver, installer scripts and tests; CLI version strings are
  now derived from the pin constants instead of hardcoded literals. Carries the
  upstream `1.5.30`–`1.5.32` fixes including removal of the bundled self-signed
  localhost TLS certificate/HTTPS listener, hung-turn and permission handling
  fixes, and credential-proxy hardening.
- Clean-env diagnostic tests aligned with the default `cli` runtime versus the
  explicit `standalone` lane (the standalone fixture now verifies with
  `runtime="standalone"` instead of relying on a version-prefix coincidence).

### Compatibility snapshot sync (#239)

- Synced the upstream Hermes `main` top-level namespace snapshot with the two
  newly reported names (`hermes_secret_port`, `storage_space`), restoring green
  `Advisory upstream main compatibility`. Import-inventory classification only:
  no plugin core-import surface widened.

## v0.13.0 — 2026-12-16

### Breaking / Migration Notice

- **The default official runtime is now the unified Antigravity CLI `1.5.29`**
  (`antigravity acp --process-per-session`). Fresh installs, interactive
  login, and the mux spawn contract all select it by default (issue #211).
- The pinned standalone server stays at ACP `1.5.2` as an explicit opt-out:
  install with `--runtime standalone`, or keep the mux there via
  `ACP_MUX_RUNTIME=standalone`. An empty or unset declaration follows the new
  default, matching the installer's resolution order.
- Users of the existing `1.5.2` standalone distribution should plan for a
  **one-time CLI sign-in** per isolated home when cutting over — the CLI keeps
  its own credential store separate from the standalone server. Standalone
  distributions, publisher digests, and existing credentials are never moved
  or rewritten by the switch, and rollback is one flag away
  (`docs/opt-in-cli-runtime.md`).

### Highlights

- **Real-time thought-token streaming** during turns.
- **Server context occupancy anchor (#219):** validated `usage_update`
  used/size figures are promoted as a gated, provenance-marked occupancy
  projection, with bounded cache-hit scaling layered on top.
- **Measured per-hop cache hit rate with gap carry-forward (#222/#225, PR #233):**
  the last measured hop ratio now survives frame-gap folds instead of being
  dropped, ending multi-hop hit-rate dilution.
- **Official `/usage` and WebApp multi-lane account-quota hooks (#220, PR #231/#232):**
  unified-CLI account-quota parity across lanes, with distinct usage-window
  labels inside tagged lanes.

### Fixes & Hardening

- **Vendor quota exhaustion failover (#201):** a shared vendor-quota digest
  classifier lets the parked refusal wall engage `RateLimited` failover.
- **Model-switch thought-level clamp fails open (#228):** after a model switch,
  a `-32602` refusal no longer wedges the effort surface; clamping uses the
  model-switch response surface and refusals fail open.
- **Bridge-only tool routing guard (#218):** injected guidance keeps bridge
  tools routed correctly inside the replay system band.
- **Declarative `env` pins (#212), stale-launcher precedence (#214), and
  split-HOME cleanup guidance (#216):** declared mux env passthrough in
  launch-config pins, pinned launch commands win over stale same-basename
  duplicates, and upgrade cleanup documents safe symlink-replacement checks
  under a service `HOME`/`PATH`.