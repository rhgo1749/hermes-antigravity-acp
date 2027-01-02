# hermes-antigravity-acp

[![Release](https://img.shields.io/github/v/release/rhgo1749/hermes-antigravity-acp)](https://github.com/rhgo1749/hermes-antigravity-acp/releases/latest)
[![CI](https://github.com/rhgo1749/hermes-antigravity-acp/actions/workflows/ci.yml/badge.svg)](https://github.com/rhgo1749/hermes-antigravity-acp/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)

Use Google's **official Antigravity ACP server** as a model provider for
[Hermes Agent](https://github.com/NousResearch/hermes-agent) over standard ACP v1
JSON-RPC stdio. No Hermes Core patch, TUI scraping, or private transport is
required.

The default **Parked-MCP** engine keeps tool execution in Hermes while
preserving the official ACP session; the selectable **Replay** engine remains
available. This is an independent project, not affiliated with Google. It
neither redistributes Google's proprietary binaries nor extracts, copies, or
emulates Google OAuth tokens.

![How Hermes connects to the official Antigravity ACP server](docs/images/how-it-works.svg)

- **Hermes-owned tools:** native execution is never auto-approved; Parked-MCP
  parks tool calls for Hermes to run.
- **Live model discovery:** server-advertised model IDs only — no curated
  fallback list.
- **Session continuity:** scoped per conversation, including delegated children.
- **Publisher-pinned installer:** explicit HTTPS download from `dl.google.com`
  with SHA-256 verification and no self-update.

## Status at a glance

| Topic | Status |
|---|---|
| Current release | [v0.13.17](https://github.com/rhgo1749/hermes-antigravity-acp/releases/tag/v0.13.17), default unified CLI 1.6.2; standalone opt-out ACP server 1.5.2 |
| Hermes | `>=0.21.6` CI-proven floor; stable baseline v1.0.0 |
| OS evidence | Ubuntu 24.04 x86_64 dedicated-UID clean room; Linux aarch64, macOS arm64, Windows x64/arm64 native hosted-CI lifecycle evidence |
| Catalog (checked 2026-12-18) | Listed for Linux, macOS, and Windows at 0.12.3; see [official entry](https://github.com/NousResearch/hermes-agent/blob/main/plugin-catalog/antigravity-acp-provider.yaml) for the current pin |
| Download | Explicit install only, HTTPS from `dl.google.com`, publisher SHA-256 verified before extraction. No self-update; no redistribution. |
| Live validation | Credential-free CI does not validate authentication or real inference. An earlier supervised canary returned a response; no published end-to-end authentication or inference result for v0.13.17. |
| Usage | Both engines return only an adapter-local estimate in `completion.usage`; `/quota` is unavailable. An on-demand account-usage hook queries only the active profile's managed CLI with `usage --json`. |

## 5-minute Quick Start (single account, credential-free)

Requires Hermes `>=0.21.6`, Python 3, Git, and a supported target.

```bash
git clone --branch v0.13.17 https://github.com/rhgo1749/hermes-antigravity-acp.git
cd hermes-antigravity-acp
python3 scripts/install_acp.py install
python3 scripts/install_acp.py status
python3 scripts/install_acp.py verify
```

On Windows, clone the same tag and run [install-windows.cmd](install-windows.cmd).
Select **Antigravity ACP** in Hermes after restart. Optional admission check:

```bash
hermes plugins validate hermes-plugin/antigravity-acp --install-deps
```

The hosted clean-room validates install and unauthenticated handshake
([historical evidence](docs/official-server-1.4.4-clean-room-e2e-2026-11-07.md));
there is no published end-to-end authentication or inference result for v0.13.17.
`verify` requires no credentials and its own code reads no credential stores,
sending one unauthenticated `initialize`. It starts Google's proprietary binary
with the caller's environment and no filesystem sandbox, so what that binary
accesses is not observable from this repository — neither claimed nor excluded
(see [data and permissions](docs/data-and-permissions.md)). Read
[terms and authentication](#important-personal-antigravity-oauth-and-third-party-harnesses)
before signing in. Full lifecycle: [docs/quick-start.md](docs/quick-start.md).

## Installation paths: standalone or catalog

**Standalone:** `scripts/install_acp.py` manages both the server and provider
for the selected Hermes home (use `--all-profiles` or `--hermes-home` as
needed). It refuses catalog-managed or provenance-unknown provider directories.

**Catalog path (Linux, macOS, Windows) — provider and server are separate.**

1. Run `hermes plugins install antigravity-acp-provider`. This step installs no Google binary.
2. Read the [official catalog entry](https://github.com/NousResearch/hermes-agent/blob/main/plugin-catalog/antigravity-acp-provider.yaml),
   check out this repository at that entry's exact `sha` (not `main`), and run
   `python3 scripts/install_official.py`.

Do not use `scripts/install_acp.py install` for this step. Both routes default
to the unified CLI (`1.6.2`) since v0.13.0; the standalone server `1.5.2`
remains selectable via `--runtime standalone` ([docs/opt-in-cli-runtime.md](docs/opt-in-cli-runtime.md)).
See the [ACP Registry entry](https://github.com/agentclientprotocol/registry/tree/main/antigravity-acp).

## Important: personal Antigravity OAuth and third-party harnesses

Google's [Antigravity Terms](https://antigravity.google/terms) restrict
third-party use of personal Antigravity OAuth; the
[FAQ](https://www.antigravity.google/docs/faq/) recommends Gemini Enterprise or
Google AI Studio API keys for third-party agents. Advertising an auth method
does **not** prove it is permitted in a third-party client. Do not use account
rotation to evade quotas. This project holds no Google credentials; sign in only
through Google's official runtime using a route permitted by your terms. See
[terms and licensing](docs/terms-and-licensing.md).

## Provider engines and configuration

| Provider ID | Engine | Registration |
|---|---|---|
| `antigravity-acp` | Parked-MCP | Default since 0.9.0 (`antigravity-acp-mcp` / `agy-mcp` aliases) |
| `antigravity-acp-replay` | Replay | Explicit opt-in via `launch_config.json` `extra_providers` |

All 27 settings declared in [`plugin.yaml`](hermes-plugin/antigravity-acp/plugin.yaml)
are configured via `Settings ▸ Plugins`, `hermes plugins config antigravity-acp-provider`,
`${HERMES_HOME}/config.yaml`, or `HERMES_ANTIGRAVITY_ACP_*` environment overrides.
Opt-in warm and standby settings (`detach_long_calls`, `warm_tool_text_prompt`,
`warm_tool_image_prompt`, `standby_warm`) all default to `false`; when
`standby_warm` is explicitly enabled, it keeps one extra idle ACP child process
tree resident (**~525 MiB** RSS measured in a disposable canary).

Full 27-key table, precedence, env-var overrides, Replay opt-in, and
isolated-home routing: **[docs/configuration.md](docs/configuration.md)**.

## Data, permissions, and processes (summary)

- **Network:** runtime model/protocol traffic to Google originates from the
  Google-distributed official binary; the plugin never connects directly to
  Google's model service (Parked-MCP binds an authenticated loopback endpoint
  on `127.0.0.1`). The installer fetches the pinned archive over HTTPS from
  `dl.google.com` during an explicit install command. Other networking inside
  the proprietary binary is not observed here.
- **Environment:** ACP children receive a minimal allowlist with no ambient
  provider API keys, gateway tokens, or session identity variables, plus a
  deliberately synthesized, bounded set of `ACP_MUX_*` routing/session metadata
  (not Google credentials). Subprocesses run unsandboxed under the invoking
  account, defaulting `HOME`/`GEMINI_HOME` to a plugin-managed `0700` home
  directory ([isolated-home routing](docs/configuration.md#isolated-home-routing-default-on)).
- **Tools & state:** unapproved native tool activity is rejected fail-closed by
  the permission/tripwire gate (#81); native writes are denied. Replay and
  Parked-MCP checkpoints use hashed keys and native session IDs for resume.
- **Processes:** the default topology launches one official server child per ACP
  session or attempt, so concurrency or retries can run more than one child
  over a Hermes lifetime. Healthy children are parked and reused when affinity
  and launch identity match; failed children are terminated. Not a daemonized service.
- **Usage:** both engines return only an adapter-local token estimate in
  `completion.usage` (#102); `usage_update` frames never populate request usage
  buckets, and `context_occupancy` is non-billing. `/quota` is unavailable.

Full contracts: [data and permissions](docs/data-and-permissions.md) and
[usage telemetry](docs/acp-usage-telemetry.md).

## OS support and verification tiers

| Platform | Evidence |
|---|---|
| Linux x86_64 (Ubuntu 24.04) | Dedicated OS UID, real-binary clean-room lifecycle |
| Linux aarch64 | Native hosted CI |
| macOS arm64 | Native hosted CI |
| Windows x64 / arm64 | Native hosted CI |

Historical [clean-room evidence](docs/official-server-1.4.4-clean-room-e2e-2026-11-07.md):
the earlier shared-UID container lifecycle was NOT EXECUTED as clean-room
acceptance evidence; an environment scrub does not establish a separate OS UID.
The [v0.13.13 release gate](https://github.com/rhgo1749/hermes-antigravity-acp/actions/runs/51956789050)
passed all five platforms on the exact release SHA.

The credential-free `fake-acp` job performs no live feed fetch, no auth, and no
real-binary execution; real-binary CI execution belongs to the dedicated-UID
`acp-clean-room` job and platform install lanes. Authentication, ACP
`initialize`, model discovery, and real model inference are four distinct
evidence classes (see [verification matrix](docs/release-verification-matrix.md)).

## Documentation

- **Setup & config:** [configuration](docs/configuration.md) · [quick start](docs/quick-start.md) · [opt-in CLI runtime](docs/opt-in-cli-runtime.md) · [troubleshooting](docs/troubleshooting.md) · [MUX packaging (optional preview)](docs/mux-packaging.md)
- **Contracts & privacy:** [data and permissions](docs/data-and-permissions.md) · [terms and licensing](docs/terms-and-licensing.md) · [provider runtime](docs/provider-runtime.md) · [Parked-MCP contracts](docs/design-c-opt-in.md) · [multimodal media](docs/multimodal-media-contract.md) · [usage telemetry](docs/acp-usage-telemetry.md) · [ACP path contract](docs/acp-path-contract.md) · [Hermes compatibility](docs/hermes-compatibility.md)
- **Protocol & CI:** [server 1.2.1 contract](docs/official-server-1.2.1-contract.md) · [model surfaces](docs/official-server-1.4.4-model-surface.md) · [web research bridge](docs/web-research-bridge.md) · [CI scope policy](docs/ci-main-push-scope.md) · [evidence ledger](docs/clean-env-e2e-smoke.md) · [live canary](docs/live-canary.md)

## License

Project code is MIT licensed. Google's official binaries and services remain
subject to Google's licenses and terms. See [LICENSE](LICENSE),
[NOTICE.md](NOTICE.md), and [terms and licensing](docs/terms-and-licensing.md).
