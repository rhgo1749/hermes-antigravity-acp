## Summary

<!-- What changed and why. -->

## Test plan

<!-- Commands run and their results. -->

- [ ] `python3 scripts/audit_public_tree.py` and `pytest -q tests --ignore=tests/test_upstream_hermes_runtime_contracts.py` pass locally
- [ ] Checked all affected surfaces (Parked, Replay, `discover_models`, `fetch_account_usage`, `install_acp.py verify`, zero-tool turns)
- [ ] For new binary/protocol behavior: verified against real server wire frames (not fake-ACP only)
- [ ] If defaults changed: updated CI / `verify` coverage in the same PR
- [ ] Checked whether upstream catalog Rule-13 `Disclosure` needs updating
