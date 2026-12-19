# Unified CLI runtime — default since v0.13.0 (issue #211)

The official Antigravity ACP update feed that advertises the pinned standalone
server `1.5.2` also serves a newer **unified CLI distribution** (`1.5.29`,
single `antigravity` binary, `acp --process-per-session`). This document covers
both official runtimes and their selection contract: issue #204 shipped the
machinery as an opt-in, and issue #211 (v0.13.0, Plan B) moved the default.

**Default since v0.13.0.** A default install, the default launcher
(`antigravity-acp-cli`), the default login flow, and the default mux spawn
contract all use unified CLI `1.5.29`. The pinned standalone server `1.5.2`,
its launcher name (`antigravity-acp-official`), its credential layout, and its
historical spawn argv survive unchanged as an **explicit opt-out** —
`--runtime standalone` (installer/login driver) or `ACP_MUX_RUNTIME=standalone`
(mux declaration); nothing about them needs re-verification. Isolated probe
evidence for the `1.5.2` → `1.5.29` transition lives in issue #204; the default
decision itself is recorded in issue #211, and the pre-flip canary gates below
remain as the historical evidence log.

## Runtime surfaces at a glance

| Surface | Standalone opt-out (pinned `1.5.2`) | **Default** (`--runtime cli`, CLI `1.5.29`) |
|---|---|---|
| Version directory | `<prefix>/1.5.2/` | `<prefix>/1.5.29/` |
| Archive format | `.zip` (`agy_acp_server.par` + `localharness_external`) | `.tar.gz` (single `antigravity` binary) on Linux/macOS; raw `.exe` on Windows |
| Managed launcher | `~/.local/bin/antigravity-acp-official(.cmd)` | `~/.local/bin/antigravity-acp-cli(.cmd)` |
| Spawn args | `--uid=` | `acp --process-per-session` (per-session worker processes) |
| Vendor state dir | `<HOME>/.gemini/antigravity-acp/` | `<HOME>/.gemini/antigravity-cli/` |
| Headless login | JSON-RPC `authenticate`, URL prompt on stderr | paste-code flow via `acp --login` (headless JSON-RPC `authenticate` returns `-32603` and prints no URL) |
| Mux spawn contract | `ACP_MUX_PAR` + historical `--uid=` argv (declared `standalone`) | `ACP_MUX_PAR` pointing at the versioned binary; declaration unset/empty or `cli` |

Both runtimes can be installed side by side under the same prefix/bin dir;
each uninstall removes only its own artifacts.

## Install, verify, remove

```sh
# default install (unified CLI 1.5.29; fail-closed SHA-256 before extraction)
python3 scripts/install_official.py

# explicit opt-out install (pinned standalone server 1.5.2, historical launcher name)
python3 scripts/install_official.py --runtime standalone

# status / integrity verification of the selected runtime (no authentication attempted)
python3 scripts/install_official.py --status
python3 scripts/install_official.py --verify

# remove only one runtime's artifacts (each uninstall touches only its own side)
python3 scripts/install_official.py --uninstall --runtime cli
python3 scripts/install_official.py --uninstall --runtime standalone
```

Integrity contract is identical to the standalone path: the downloaded archive
must match the publisher digest pinned in `antigravity_acp/registry.py`
(`_CLI_DISTRIBUTIONS`, provenance comment cites the first-party feed channel,
fetch date, and upstream registry parity commit) **before** it is opened,
staged, or extracted. Tarball extraction additionally validates every member
(relative names, no `..`, regular files/directories only, resolved destinations
inside the staging root) and applies the stdlib `data` filter as a second layer.
Windows raw `.exe` distributions are placed directly; the verified artifact is
the executable itself. A retained archive inside the version directory lets a
re-install re-verify without a network download.

Publisher pins live in three places that parity tests keep identical: the
registry table, the login driver's embedded pins (installed-plugin fallback),
and the test fixtures' recorded feed digests. Rotation follows the same rule as
the standalone table: move version and every digest together in one reviewed
commit against a first-party feed; never promote a locally computed hash.

## Login (paste-code flow)

```sh
python3 scripts/acp_login.py                    # default runtime: unified CLI paste-code sign-in
# explicit opt-out lane instead (historical JSON-RPC browser flow of the pinned server):
python3 scripts/acp_login.py --runtime standalone
# or, from an installed plugin tree:
python /path/to/plugins/model-providers/antigravity-acp/login.py
```

Why a different flow: on `1.5.29`, headless JSON-RPC `authenticate` fails with
`-32603` ("no browser … run `agy acp --login`") and prints no URL, so the
standalone stderr-scraping contract does not exist on this runtime. The CLI
flow instead runs the verified binary's one-shot `acp --login`, which prints a
marker line plus a Google sign-in URL (PKCE, relay callback
`https://antigravity.google/oauth-callback`) and reads one pasted line — an
authorization code or the full callback URL. The driver:

- byte-verifies the managed `antigravity-acp-cli` launcher against the CLI
  publisher pins exactly like the standalone launcher (unmanaged bodies,
  symlinked launchers, and binaries diverging from the retained archive are
  refused), then spawns the verified versioned binary directly;
- shows only the validated URL (`accounts.google.com`, fixed relay redirect,
  no credential-bearing query keys), reads the pasted code with terminal echo
  disabled (`getpass` on a TTY; non-TTY input is refused), and never prints it back;
- decides success solely from the child's exit status — vendor token files are
  never read, copied, or inspected;
- runs in the same isolated-home policy as every login (issue #182): the
  explicit `--isolated-home`, `HERMES_ANTIGRAVITY_ACP_ISOLATED_HOME`, and the
  default isolated home all apply unchanged;
- bounds the whole flow with one `--timeout` envelope by design: the URL
  phase, the human paste window, and the exit-status wait share a single
  budget (whatever the paste consumes is deducted from the bounded wait), so
  a stuck flow always ends in a defined outcome — never a silent hang.

`--method` must be `oauth-personal` (or unset) on this runtime: the paste-code
flow is Google personal sign-in only; the other advertised methods have no
verified CLI equivalent here.

**One-time re-login per lane.** The vendor state directory moved from
`.gemini/antigravity-acp/` to `.gemini/antigravity-cli/`, so credentials saved
by `1.5.2` are not picked up by `1.5.29`. Switching a lane to the CLI runtime
means running this login once per isolated home; existing vendor credentials
are never copied between the two layouts.

## Engine wiring (Parked-MCP / Replay)

No engine code change is required: both engines already spawn whatever command
the provider configuration names. Point them at the managed CLI launcher — its
body embeds `acp --process-per-session`, so no extra args are needed:

```sh
export HERMES_ANTIGRAVITY_ACP_COMMAND="$HOME/.local/bin/antigravity-acp-cli"
# HERMES_ANTIGRAVITY_ACP_ARGS stays empty for the managed launcher.
```

(The profile-level `acp_command`/`acp_args` provider settings accept the same
pair.) Note that `login.py` refuses to run while a custom command env is set —
by design, login always selects a direct official server; use `--runtime cli`
for the CLI login instead of exporting the override first.

## Mux wiring

```sh
# Optional override: if ACP_MUX_PAR is omitted, antigravity-acp-mux resolves
# antigravity-acp-cli (or antigravity-acp-official for standalone) on PATH or
# beside itself. Avoid hardcoding a versioned directory here.
export ACP_MUX_PAR="$HOME/.local/bin/antigravity-acp-cli"
# declaration left unset or empty resolves to the cli DEFAULT since issue #211;
# declare standalone only for the explicit opt-out lane:
# export ACP_MUX_RUNTIME=standalone
```

The same two knobs can be declared per install instead of exported per shell:
the optional `"env"` block of `launch_config.json` (allowlist `ACP_MUX_RUNTIME`,
`ACP_MUX_PAR`, `ACP_MUX_ACCOUNTS`; validation and merge contract in
`docs/mux-packaging.md`) is merged into the mux child environment by both
engines on mux launches. Declared values lose to dynamic per-request keys, and
a declaration paired with a non-mux launch target fails closed; rollback is
removing the block.

- Omitting `ACP_MUX_PAR` or pointing it at the versionless managed launcher
  (`antigravity-acp-cli` / `antigravity-acp-official`) lets future
  `install_official.py` upgrades take effect without updating
  `launch_config.json`. When pointed at an installer-managed launcher,
  `antigravity-acp-mux` unwraps the underlying binary, checks that any embedded
  args match `ACP_MUX_RUNTIME`, and spawns it without duplicating flags.
  Pointing directly at a versioned binary remains supported for isolated
  testing, though `install_acp.py status` / `verify` flag stale versioned pins.
- `ACP_MUX_RUNTIME` accepts `standalone` (explicit opt-out; historical `--uid=`
  argv, byte-identical behavior) and `cli` (`acp --process-per-session`). Since
  issue #211 an unset or empty declaration resolves to the **cli default**, like
  every other mux knob. Any other value fails closed at bind/probe time instead
  of guessing an argv shape.
- Per-lane isolation is unchanged: each account lane keeps its own child
  `HOME`, with `GEMINI_HOME` pinned to `<child HOME>/.gemini`. Note that the
  CLI runtime **ignores** `GEMINI_HOME` in `acp` mode and always resolves state
  under `<HOME>/.gemini/antigravity-cli/`; because the mux pins both values to
  the same root, lane isolation is preserved. A stray parent `GEMINI_HOME`
  redirection no longer takes effect on this runtime (same for direct spawns).
- The CLI runtime serves each session from an isolated worker process
  (`acp --worker`, same process group as the front router); teardown contracts
  (group signals, stdin EOF) behave the same or better than standalone — probe
  evidence in issue #204 recorded clean SIGINT/EOF shutdown with zero stray
  processes across six variants.

### Stale duplicate copies on upgrade (issue #214)

Switching lanes to the unified CLI runtime only works when the pinned mux
launcher is the current bundle: a pre-CLI copy of `antigravity-acp-mux` left in
another directory ignores the declared `ACP_MUX_RUNTIME=cli` env and hangs each
turn in a 60s `initialize` timeout loop. Both engines now enforce the absolute
pin over same-basename duplicates (warning logged), and
`scripts/install_acp.py status` / `verify` surface stale copies and pre-CLI
bodies before runtime — detection, cleanup, and guard details live in
`docs/mux-packaging.md` ("Stale duplicate bundles on upgrade"). Under a
split-service `HOME`/`PATH` layout, never delete a same-basename duplicate
blindly: replace it with a symlink to the pinned target and re-check the
service's effective environment first (the cleanup procedure there covers this).

## Behavioral differences to know before switching a lane

Recorded by the isolated side-by-side probe (issue #204 comment,
2026-12-12): `initialize` keeps `protocolVersion: 1` and now advertises
`mcpCapabilities.http` in both spawn modes (the Parked-MCP loopback bridge
requirement); `oauth-business` is gone from `authMethods` (enterprise coverage
moves to `agent-platform`/ADC); `mcpCapabilities.sse` is gone (unused here);
`sessionCapabilities` gains `close`/`load`/`fork` (now really implemented);
cold-start `initialize` round-trip improves ~15x; MCP tool schemas load lazily
through `call_mcp_tool` since CLI `1.5.26`, which can change how loopback
bridge tools surface to the model.

On the unified CLI `1.5.29`, `_meta.antigravity.disabledTools` is no longer a native-tool kill switch:
measured in isolated lanes (issue #217), listed names stay visible to the model and model-driven attempts
reach the permission/execute pipeline as foreign frames regardless of meta spelling or placement. Parked-MCP
compensates at the prompt level — when a session declares bridge tools, `render_replay` injects a short
routing note into the system band (native tools host-policy blocked; use only declared MCP bridge tools);
an isolated probe measured 3/3 turns completing through the bridge with zero native attempts. The #81
fail-closed gate (`PermissionGate` foreign tripwire → retiring session) deliberately stays as the backstop:
the guidance lowers occurrence, it does not absorb frames or relax any invariant.

An exhausted account quota arrives as stop reason ``refusal`` whose whole text is the vendor digest
("Usage Limit Reached…"). Issue #201: both engines now consult ONE strict-anchor classifier
(``parked/vendor_digest.py`` — whitespace-normalized prefix match; a mid-text mention never classifies) before
the finish-reason mapping. The Parked-MCP engine raises the quota wall as ``RateLimited`` through the existing
failure path, so bounded ``max_failovers`` and mux lane failover engage instead of reporting a content-policy
``content_filter``; a refusal arriving after tool handoffs in the same turn keeps the old shape (no automatic
in-turn replay — #81-class invariant), and every other refusal maps unchanged. The Replay engine's classification
is untouched — it shares the same signature module through its historical seam names.

## Canary gate evidence log (issue #204 pre-flip checklist)

Issue #211 recorded the v0.13.0 default decision (Plan B), so this checklist now
serves as the historical evidence log for that transition rather than a merge
blocker; per-item sign-off still requires an authenticated session and human
browser logins, and anything not yet closed by a tracked issue stays unchecked:

- [ ] #81 zero-escape native tool matrix re-run on `1.5.29` (`fs`/`terminal`
      capabilities false + `_meta.antigravity.disabledTools` + deny-all):
      confirm native file/shell tools never execute without
      `session/request_permission`.
- [ ] #201 surfaces: `usage_update` frames, model discovery
      (`currentModelId` / effort variants), vendor quota refusal handling.
- [ ] Parked-MCP loopback bridge tool visibility under lazy MCP tool loading
      (CLI 1.5.26+ behavior change).
- [ ] macOS Keychain vs isolated-home behavior on `1.5.29` (issue #81 blocker
      3; Linux falls back to file-based token storage without D-Bus — verified
      by probe, macOS untested here).
- [ ] One-time per-lane re-login runbook rehearsal (`antigravity-acp/` →
      `antigravity-cli/` state directories) across the account registry.

## Rollback to standalone 1.5.2

Since v0.13.0 the CLI runtime IS the default, so rollback means declaring the
explicit opt-out rather than removing anything: re-install (or pin) the lanes
with `--runtime standalone` / `ACP_MUX_RUNTIME=standalone`, clear any
`HERMES_ANTIGRAVITY_ACP_COMMAND` override pointing at the CLI launcher, and let
the pinned standalone artifacts serve again — the historical JSON-RPC browser
login flow returns with it. The `1.5.2` version directory, its credentials
layout, and the launcher are untouched by every default-runtime operation above;
keep them installed during any transition so a fallback needs no re-download.
Removing one runtime's artifacts entirely is per-side:
`--uninstall --runtime cli` / `--uninstall --runtime standalone`.
