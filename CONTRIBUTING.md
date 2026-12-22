# Contributing

Anyone — maintainer, agent, or external contributor — can implement and
test changes here with the same two commands. No credentials, Google
sign-in, or live server is needed for the standard test lane.

## Quick Local Verification

```bash
python3 scripts/audit_public_tree.py
python3 -m pytest -q tests --ignore=tests/test_upstream_hermes_runtime_contracts.py
```

> Tip: ambient `HERMES_ANTIGRAVITY_ACP_*` variables on a host (for example
> `HERMES_ANTIGRAVITY_ACP_MCP_COMMAND`) can leak into tests. If a run looks
> polluted, re-run under `env -i` with a clean `PATH`.

## Architecture & Single Source of Truth Map

| Concern | Owner | Notes |
|---|---|---|
| Launcher resolution | `parked/launcher.py` | Shared by Parked, Replay, `discover_models`, and `fetch_account_usage`. One resolver returns the paired `(command, args)`. |
| Permission gate / tripwire | `parked/permission.py` | Keep the `scripts/acp_live_canary.py` judge in sync with gate behavior. |
| Usage / quota boundary | `parked/usage_contract.py` | Server-reported usage never enters `completion.usage` as a measured value. |
| Plugin settings | `hermes-plugin/antigravity-acp/plugin.yaml` + `parked/plugin_config.py` | |
| Adding/removing provider files | `scripts/deploy_hermes_profiles.py` (`REQUIRED`) + `scripts/audit_public_tree.py` (`PUBLIC_PROVIDER_FILES`) | Both lists must stay in sync; the audit enforces it. |

## Regression Checklist

1. **Cross-surface check:** when changing launcher, session, or model
   behavior, confirm the impact on Parked, Replay, `discover_models`,
   `fetch_account_usage`, `mux`, `install_acp.py verify`, and zero-tool
   turns.
2. **Wire-first for new binary/protocol features:** before writing a
   Fake-ACP implementation, observe real server `initialize`
   capabilities and 1–2 turns of raw NDJSON frames.
3. **Default flip = CI flip:** a PR that changes the default runtime or
   settings must also update the CI default lane and `verify` coverage
   in the same PR.
4. **Stateful edge cases:** session, model-switch, replay, or usage
   changes need tests for empty initial state, multi-turn state changes
   (`resume_held` / prefix drift), zero-tool turns, and preservation of
   the original underlying error (no masking).
5. **Subprocess/security invariants:** new spawn or env paths keep
   `AGY_CLI_DISABLE_AUTO_UPDATE=true`, active-profile scoping (no
   ambient env), the isolated home (#182), and the fail-closed
   `PermissionGate` (#81).

## Maintainer Release / Catalog Bump Note

- When updating the upstream `NousResearch/hermes-agent` catalog PR,
  read the existing PR body first, accumulate changes against the
  current pin on `main`, link this repo's issues/PRs by full URL, and
  record the `release-gate` run number and
  `release-verification-<run_id>-1` artifact ID.
- For an approved live canary run, if the host's default `HOME` is
  signed out, use an authenticated account home with
  `HERMES_ANTIGRAVITY_ACP_ISOLATED_HOME=0`.
