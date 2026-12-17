# Changelog

Tagged releases also ship as GitHub Releases carrying the same notes; this
file starts at v0.13.0 because that release switched the default official
runtime.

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