# Configuration reference

Full reference for all 27 `config_schema` settings declared in
[`hermes-plugin/antigravity-acp/plugin.yaml`](../hermes-plugin/antigravity-acp/plugin.yaml),
their environment-variable overrides, isolated-home routing, and engine
selection.

## Where settings live and resolution precedence

Configure settings through Hermes Desktop (`Settings ▸ Plugins`) or
`hermes plugins config antigravity-acp-provider`. Values are stored under
`plugins.entries.<plugin_id>.settings` in `${HERMES_HOME}/config.yaml`.

Resolution precedence (strict):

1. Explicit function or constructor argument
2. Non-empty `HERMES_ANTIGRAVITY_ACP_*` environment variable
3. `${HERMES_HOME}/config.yaml` (`plugins.entries.<plugin_id>.settings.<key>`)
4. Code default

> **Manual `plugins/model-providers/` installs:** Plugins installed via the
> catalog or `hermes plugins install` (`${HERMES_HOME}/plugins/<id>/`) appear
> in Hermes Desktop under `Settings ▸ Plugins`. Manual or developer deployments
> placed under `${HERMES_HOME}/plugins/model-providers/<id>/` may be hidden in
> Hermes Desktop due to an upstream UI filter treating `model-providers/`
> entries as built-in providers; in that layout, configure settings via
> `hermes plugins config`, `${HERMES_HOME}/config.yaml`
> (`plugins.entries.model-providers/antigravity-acp.settings`), or
> `HERMES_ANTIGRAVITY_ACP_*` environment variables.

## Enabling the Replay engine

The default engine is **Parked-MCP** (`antigravity-acp`; aliases:
`antigravity-acp-mcp`, `agy-mcp`). To also register the selectable **Replay**
engine (`antigravity-acp-replay`), add `extra_providers` to the installed
provider's `launch_config.json` under
`${HERMES_HOME}/plugins/model-providers/antigravity-acp/` (preserving existing
settings), then restart Hermes:

```json
{"extra_providers": ["antigravity-acp-replay"]}
```

Engine choice is explicit; there is no automatic fallback or cross-engine retry
of side-effecting tools.

## `config_schema` settings (27 keys)

| Setting key | Scope | Type / Choices | Default | Bounds | Environment override |
|---|---|---|---|---|---|
| `thinking_level` | Both | `str` (`auto`, `low`, `medium`, `high`, `xhigh`) | `"auto"` | `xhigh` maps to `high` on Replay | `HERMES_ANTIGRAVITY_ACP_MCP_THINKING_LEVEL` / `HERMES_ANTIGRAVITY_ACP_THINKING_LEVEL` |
| `collapse_effort_models` | Parked-MCP | `bool` | `true` | — | `HERMES_ANTIGRAVITY_ACP_MCP_COLLAPSE_EFFORT_MODELS` |
| `max_idle_warm` | Parked-MCP | `int` | `4` | `>= 0` (`0` disables idle retention) | `HERMES_ANTIGRAVITY_ACP_MCP_MAX_IDLE_WARM` |
| `idle_ttl_seconds` | Parked-MCP | `float` | `1800.0` | `>= 0` | `HERMES_ANTIGRAVITY_ACP_MCP_IDLE_TTL_SECONDS` |
| `parked_disk_resume` | Parked-MCP | `bool` | `true` | — | `HERMES_ANTIGRAVITY_ACP_PARKED_DISK_RESUME` |
| `parked_resume_ttl_seconds` | Parked-MCP | `float` | `604800.0` | `>= 0` (`0` disables disk resume) | `HERMES_ANTIGRAVITY_ACP_PARKED_RESUME_TTL_SECONDS` |
| `max_sessions_per_conn` | Parked-MCP | `int` | `3` | `>= 1` | `HERMES_ANTIGRAVITY_ACP_MCP_MAX_SESSIONS_PER_CONN` |
| `step_deadline_seconds` | Parked-MCP | `float` | `300.0` | `>= 1` | `HERMES_ANTIGRAVITY_ACP_MCP_STEP_DEADLINE_SECONDS` |
| `collect_window_seconds` | Parked-MCP | `float` | `0.05` | clamped `0.0`..`5.0` | `HERMES_ANTIGRAVITY_ACP_MCP_COLLECT_WINDOW_SECONDS` |
| `detach_long_calls` | Parked-MCP | `bool` | `false` | opt-in | `HERMES_ANTIGRAVITY_ACP_MCP_DETACH_LONG_CALLS` |
| `warm_tool_text_prompt` | Parked-MCP | `bool` | `false` | opt-in | `HERMES_ANTIGRAVITY_ACP_MCP_WARM_TOOL_TEXT_PROMPT` |
| `warm_tool_image_prompt` | Parked-MCP | `bool` | `false` | opt-in | `HERMES_ANTIGRAVITY_ACP_MCP_WARM_TOOL_IMAGE_PROMPT` |
| `standby_warm` | Parked-MCP | `bool` | `false` | opt-in; ~525 MiB measured idle RSS | `HERMES_ANTIGRAVITY_ACP_MCP_STANDBY_WARM` |
| `initialize_timeout_seconds` | Parked-MCP | `float` | `60.0` | `>= 1` | `HERMES_ANTIGRAVITY_ACP_MCP_INITIALIZE_TIMEOUT_SECONDS` |
| `discovery_ttl_seconds` | Parked-MCP | `float` | `600.0` | `0`..`86400` | `HERMES_ANTIGRAVITY_ACP_MCP_DISCOVERY_TTL_SECONDS` |
| `max_failovers` | Parked-MCP | `int` | `1` | clamped `0`..`2` | `HERMES_ANTIGRAVITY_ACP_MCP_MAX_FAILOVERS` |
| `warm_max_total` | Replay | `int` | `6` | `>= 0` | `HERMES_ANTIGRAVITY_ACP_WARM_MAX_TOTAL` |
| `warm_max_per_key` | Replay | `int` | `2` | `>= 0` | `HERMES_ANTIGRAVITY_ACP_WARM_MAX_PER_KEY` |
| `warm_ttl_seconds` | Replay | `float` | `30.0` | `>= 0` | `HERMES_ANTIGRAVITY_ACP_WARM_TTL_SECONDS` |
| `rate_limit_retries` | Replay | `int` | `2` | clamped `0`..`8` | `HERMES_ANTIGRAVITY_ACP_RATE_LIMIT_RETRIES` |
| `probe_timeout_seconds` | Replay | `float` | `60.0` | `> 0` | `HERMES_ANTIGRAVITY_ACP_PROBE_TIMEOUT_SECONDS` |
| `discovery_timeout_seconds` | Replay | `float` | `60.0` | `> 0` | `HERMES_ANTIGRAVITY_ACP_DISCOVERY_TIMEOUT_SECONDS` |
| `state_ttl_seconds` | Replay | `int` | `86400` | `> 0` | `HERMES_ANTIGRAVITY_ACP_STATE_TTL_SECONDS` |
| `state_max_entries` | Replay | `int` | `512` | `> 0` | `HERMES_ANTIGRAVITY_ACP_STATE_MAX_ENTRIES` |
| `limit_ttl_seconds` | Replay | `int` | `604800` | `> 0` | `HERMES_ANTIGRAVITY_ACP_LIMIT_TTL_SECONDS` |
| `trace` | Both | `bool` | `false` | opt-in | `HERMES_ANTIGRAVITY_ACP_TRACE` |
| `trace_silence_seconds` | Both | `float` | `60.0` | `> 0` | `HERMES_ANTIGRAVITY_ACP_TRACE_SILENCE_SECONDS` |

Boolean environment variables follow the shared strict convention: only `"1"`
enables the setting; any other non-empty value (`0`, `false`, `off`, etc.)
disables it, and an explicit opt-out is never silently overridden. Invalid,
non-finite, or out-of-range numeric values fall back to the setting's default
(except clamped settings, which clamp into their documented range).

## Detailed notes

### `thinking_level`

Selects reasoning effort for Antigravity ACP turns. `"auto"` follows each
request's `reasoning_effort` or the server default. On Replay, `"xhigh"` maps
to `"high"`.

### `collapse_effort_models` (default `true`, Parked-MCP only)

Groups `-low`/`-medium`/`-high`/`-xhigh` sibling model IDs into a single base
entry in the model picker and selects the matching sibling from request
`reasoning_effort` or `thinking_level`.

- **Opt-out:** Set `collapse_effort_models: false` in plugin settings or export
  `HERMES_ANTIGRAVITY_ACP_MCP_COLLAPSE_EFFORT_MODELS=0` (`0`/`false`/`off`).
  An explicit opt-out is never silently overridden; `=1` forces collapsing on.
- **Mid-thread effort changes:** Switching between explicit composite models
  causes Hermes to warn about accumulated context. With collapsing enabled,
  changing `reasoning_effort` keeps the same base model ID in the picker so the
  warning does not trigger. Parked-MCP re-selects on the live ACP session — the
  server records the selection and rebuilds its agent at the start of the next
  turn using the persisted trajectory, avoiding a history replay. A fresh
  session with full replay occurs only when the tool list changes or the switch
  RPC fails.
- **Multi-account mux compatibility:** When using an optional multiplexer, it
  matches a collapsed `<base>` ID against each lane's cached
  `<base>-{low,medium,high,xhigh}` sibling group (2+ variants, mirroring the
  plugin's grouping rule), preserving `ACP_MUX_MODEL` pre-filtering,
  `ACP_MUX_AFFINITY` pinning, and LRU/quota-aware routing. Effort-suffixed
  composite IDs and singleton families keep exact-match semantics. An
  unsupported-model error naming only the synthetic base ID is not recorded in
  `excluded_models`; the real rejected sibling named in the error is evicted
  instead.

### `parked_disk_resume` and `parked_resume_ttl_seconds` (default `true`, 7 days)

Persists `0600` idle resume checkpoints to
`<owner_home>/cache/antigravity-acp-parked-sessions.json` (override path with
`HERMES_ANTIGRAVITY_ACP_PARKED_STATE_FILE`). Checkpoints store hashed
conversation keys/fingerprints, durable prefix hashes, and the raw native ACP
`session_id` needed for `session/resume`, with **zero prompt, reply, or image
text**.

Checkpoints are cleared while a turn is in flight and excluded for auxiliary,
`background_review`, `side_question`, stateless, and delegated child calls.
Disable with `parked_disk_resume: false`,
`HERMES_ANTIGRAVITY_ACP_PARKED_DISK_RESUME=0`, or
`HERMES_ANTIGRAVITY_ACP_PARKED_RESUME_TTL_SECONDS=0`.

### Opt-in warm follow-up delivery (all `default: false`, Parked-MCP only)

- **`detach_long_calls` (`HERMES_ANTIGRAVITY_ACP_MCP_DETACH_LONG_CALLS=1`):**
  When a handed Parked-MCP tool call outlives the 170s parked deadline, cancels
  only the native ACP prompt and keeps the warm session/connection alive so the
  completed result is delivered via a warm follow-up `session/prompt` instead of
  retiring and cold-replaying. Fails closed back to retire + cold replay if
  cancellation does not settle or the connection drops.
- **`warm_tool_text_prompt` (`HERMES_ANTIGRAVITY_ACP_MCP_WARM_TOOL_TEXT_PROMPT=1`):**
  When a Parked-MCP text tool result exceeds 10,000 UTF-8 bytes (above the
  unified CLI's 10,240-byte MCP truncation cap), answers the MCP call with a
  compact stub, waits for any sequential sibling tool calls to settle, then
  delivers the full fenced text via a warm follow-up `session/prompt` on the
  same session. Fails closed back to retire + cold replay if cancellation does
  not settle or the connection drops.
- **`warm_tool_image_prompt` (`HERMES_ANTIGRAVITY_ACP_MCP_WARM_TOOL_IMAGE_PROMPT=1`):**
  When a Parked-MCP tool result (or `/steer` message during `resume_held`)
  carries inline images on an image-capable connection, answers the MCP call
  with a compact stub, waits for any sequential sibling tool calls to settle,
  then delivers native ACP image blocks via a warm follow-up `session/prompt`
  on the same session instead of cold-replaying (#305). Fails closed back to
  cold replay if `promptCapabilities.image` is absent, cancellation does not
  settle, or the connection drops.

### `standby_warm` (default `false`, Parked-MCP only) — Rule-13 disclosure

When explicitly enabled (`standby_warm: true` or
`HERMES_ANTIGRAVITY_ACP_MCP_STANDBY_WARM=1`), keeps one background standby ACP
child pre-warmed (spawn + `initialize` + `session/new`) for the active
`(model, thinking, tools_fp, scope)` tuple to hide ~2s cold-start latency on
new keyed conversations. Reuses `idle_ttl_seconds` and honors `max_idle_warm`
(disabled when `max_idle_warm=0`); zero-tool and stateless/auxiliary calls are
excluded.

**Resource disclosure:** While enabled, one extra idle ACP subprocess tree
remains resident until claimed, mismatched, expired, or closed. A disposable
`v0.13.17` canary using the unified CLI `1.6.2` measured approximately
**525 MiB** aggregate standby child process-tree RSS (~500–550 MiB across
runs); actual usage varies by platform, runtime version, and launcher setup.

### Trace logging (`trace`, `trace_silence_seconds`)

When `trace` is enabled (`HERMES_ANTIGRAVITY_ACP_TRACE=1`), writes privacy-safe
ACP lifecycle stage trace events to `acp-stage-trace.jsonl`. See
[`docs/acp-stage-trace.md`](acp-stage-trace.md) for event details.

## Additional environment overrides (outside `config_schema`)

These environment variables are supported directly by the provider runtime and
are not exposed as `Settings ▸ Plugins` UI fields:

| Environment variable | Purpose |
|---|---|
| `HERMES_ANTIGRAVITY_ACP_COMMAND` | Override resolved ACP launcher executable path |
| `HERMES_ANTIGRAVITY_ACP_ARGS` | Override arguments passed to the ACP launcher |
| `HERMES_ANTIGRAVITY_ACP_ISOLATED_HOME` | Isolated-home routing mode (see below) |
| `HERMES_ANTIGRAVITY_ACP_STATE_FILE` | Override Replay session checkpoint path (default `~/.hermes/cache/antigravity-acp-sessions.json`) |
| `HERMES_ANTIGRAVITY_ACP_PARKED_STATE_FILE` | Override Parked-MCP disk-resume checkpoint path |
| `HERMES_ANTIGRAVITY_ACP_LIMIT_STATE_FILE` | Override learned native trajectory limit cache path |
| `HERMES_ANTIGRAVITY_ACP_NATIVE_TOKEN_LIMIT` | Override initial native trajectory token limit ceiling |
| `HERMES_ANTIGRAVITY_ACP_ROTATION_FRACTION` | Override trajectory rotation fraction (default 0.9) |

See [`docs/provider-runtime.md`](provider-runtime.md) for continuation and
learned-limit details.

## Isolated home routing (default on)

By default the plugin points each official-server subprocess at a
plugin-managed home directory, created `0700` and starting empty, so the vendor
runtime's `$HOME/.gemini` state (`GEMINI.md`, global skills/rules, native
session stores) stays out of Hermes turns and out of the user's regular home.
The plugin never reads or copies vendor credential files into it. This is
environment-variable routing by the plugin, not a security boundary around the
subprocess: there is no filesystem sandbox for it, and its direct file
operations under the invoking account are not observed or prevented by the
plugin.

Roots:

- **Hermes runtime:** `<HERMES_HOME>/plugin-data/antigravity-acp/isolated-home`
  (naturally per-profile under multiplexed gateways).
- **Standalone:** `${XDG_STATE_HOME:-~/.local/state}/hermes-antigravity-acp/isolated-home`.
- **Mux launches:** bypass the routing automatically — the optional MUX owns
  per-account lane homes and flock leases.

`HERMES_ANTIGRAVITY_ACP_ISOLATED_HOME` selects the mode:

| Value | Behavior |
|---|---|
| unset or empty (default) | non-mux launches use the default home; mux launches bypass |
| `0` / `false` / `off` / `disabled` (case-insensitive) | opt out — subprocesses keep the resolved user home (immediate rollback) |
| an absolute directory path | use that home; must already exist (fail-closed); combining it with a mux launch fails closed |

**One-time re-login after upgrading.** The default home starts empty and
credential copying is deliberately not a migration path. Run the provider login
command once to authenticate into the resolved home (`setup_status` reports it
as `login_command`; `login.py --isolated-home PATH` targets an explicit home,
and the opt-out tokens above disable that routing for one login). Vendor-side
native session state does not move with the upgrade, while Hermes-side
continuation checkpoints under the Hermes home are unaffected.

On Linux, the managed home covers the vendor's file-based state; on macOS,
`GEMINI_HOME` routes `GEMINI.md`/global skills while isolated unified CLI homes
force `AGY_CLI_FORCE_FILE_TOKEN_STORAGE=1` (since v0.13.17, #317); Windows
credential-store behavior is out of scope. Native session stores
(`conversations/`, `brain/` under `<isolated-home>/.gemini/antigravity-cli/`
for the unified CLI and `.gemini/antigravity-acp/` for standalone) accumulate
inside the managed home and are not swept by opt-in native GC. A
container/image rebuild that discards the home requires re-login.

See [`docs/data-and-permissions.md`](data-and-permissions.md) for the full
privacy, environment, and file-access contract.
