"""Issues #201 / #241 engine behaviour: vendor quota digest classifies as rate-limit (Parked-MCP lane).

The unified-CLI runtime answers an exhausted account quota either with stop reason ``refusal``
(legacy wall) or ``end_turn`` (in-band ``⚠ Individual quota reached.`` digest) whose leading
text is the vendor digest. Each fold consults the shared strict-anchor classifier
(parked/vendor_digest.py) BEFORE the finish-reason mapping:

- ``refusal`` or ``end_turn`` + leading quota digest, no tool activity handed off this turn →
  RateLimited through the existing failure path (warm child dropped; run() retries on a fresh
  lane within budget, or surfaces RateLimited for Hermes fallback_providers);
- tools already executed this turn → existing shape kept (no automatic in-turn replay after tool
  execution — the #81-class invariant);
- every other refusal, and any ``end_turn`` text merely mentioning the wording → unchanged.

Harness basis: fake_agy injects RESULT stop reasons via ``stop_reason`` steps alongside streamed
text; failover shape mirrors test_c_issue116_quota_failover.py (fake children, tracked spawns).
"""

import json
import sys
from pathlib import Path

from antigravity_acp_mcp.acp_connection import AcpConnection
from antigravity_acp_mcp.conversation import Conversation

from ._support import FAKE_AGY as FAKE, SYS, TOOLS, asst, events, tool_rows

U1 = {"role": "user", "content": "check a"}
QUOTA_TEXT = ("Usage Limit Reached\n\n"
              "You have reached your current quota for this period.\n"
              "Your limit will reset in 6 days, 2 hours.")
UNIFIED_QUOTA_TEXT = (
    "\u26a0 Individual quota reached. Please upgrade your subscription"
    " to increase your limits. Resets in 44m55s."
)
THIRD_PARTY_QUOTA_TEXT = (
    "\u26a0 Third-party quota reached. Please switch to Gemini models or upgrade"
    " your subscription to increase your limits. Resets in 121h57m12s."
)


def _make_tracked_conv(tmp_path: Path, script: list, **kw):
    """Conversation over fake_agy with every spawned child recorded (issue #116 pattern)."""
    log = tmp_path / "agy.log"
    behaviour = json.dumps({"script": script, "log": str(log), "new_delay": 0})
    conns: list[AcpConnection] = []

    def spawn(key: str, cwd: str) -> AcpConnection:
        conn = AcpConnection(sys.executable, [FAKE, behaviour], cwd)
        try:
            conn.start()
            conn.initialize()
        except BaseException:
            conn.close()
            raise
        conns.append(conn)
        return conn

    return Conversation("k1", spawn, **kw), log, conns


def _prompts(log: Path) -> list[dict]:
    return [e for e in events(log) if e["ev"] == "prompt"]


def test_quota_refusal_fails_over_to_a_healthy_lane(tmp_path):
    conv, log, conns = _make_tracked_conv(tmp_path, [
        [{"text": QUOTA_TEXT}, {"stop_reason": "refusal"}],   # first attempt: the quota wall
        [{"text": "healthy lane ok"}],                        # failover retry on a fresh session
    ], max_failovers=1)
    try:
        r = conv.run([SYS, U1], TOOLS, "m")
        assert r["text"] == "healthy lane ok"                 # bounded failover consumed the wall
        prompts = _prompts(log)
        assert len(prompts) == 2                             # attempt + retry prompt
        assert len(conns) >= 2                               # retry spawned a fresh child (drop_conn)
    finally:
        conv.close()


def test_quota_refusal_without_failover_budget_surfaces_rate_limited(tmp_path):
    from antigravity_acp_mcp.conversation import RateLimited
    import pytest
    conv, log, _ = _make_tracked_conv(tmp_path, [
        [{"text": QUOTA_TEXT}, {"stop_reason": "refusal"}],
    ], max_failovers=0)
    try:
        with pytest.raises(RateLimited):
            conv.run([SYS, U1], TOOLS, "m")
        assert len(_prompts(log)) == 1                       # surfaced, never silently replayed
    finally:
        conv.close()


def test_quota_refusal_after_tools_keeps_content_filter(tmp_path):
    """#81-class invariant: tools already executed this turn → no automatic in-turn failover."""
    conv, log, _ = _make_tracked_conv(tmp_path, [
        # ONE prompt execution spans the handoff and the resumed quota wall (two-hop shape).
        [{"call": {"name": "fetch", "arguments": {"k": "a"}}},
         {"text": QUOTA_TEXT}, {"stop_reason": "refusal"}],
    ], max_failovers=1)
    try:
        msgs = [SYS, U1]
        r1 = conv.run(msgs, TOOLS, "m")
        assert len(r1["tool_calls"]) == 1                    # first hop handed off
        msgs += [asst(r1["tool_calls"]), *tool_rows(r1["tool_calls"], ["A"])]
        r2 = conv.run(msgs, TOOLS, "m")
        assert r2["finish_reason"] == "content_filter"       # wall kept its old shape after tools
        assert len(_prompts(log)) == 1                       # never retried: one prompt execution
    finally:
        conv.close()


def test_generic_refusal_stays_content_filter(tmp_path):
    conv, log, _ = _make_tracked_conv(tmp_path, [
        [{"text": "Some policy refusal text."}, {"stop_reason": "refusal"}],
    ], max_failovers=0)                                      # zero budget: a misfire would raise
    try:
        r = conv.run([SYS, U1], TOOLS, "m")
        assert r["finish_reason"] == "content_filter"        # unchanged mapping for other refusals
    finally:
        conv.close()


def test_end_turn_mentioning_the_wording_is_a_normal_answer(tmp_path):
    conv, log, _ = _make_tracked_conv(tmp_path, [
        [{"text": ("Note: the vendor digest reads Usage Limit Reached\n\n"
                   "You have reached your current quota for this period. "
                   "My answer stands.")}],                    # end_turn (default), mid-text mention
    ], max_failovers=0)
    try:
        r = conv.run([SYS, U1], TOOLS, "m")
        assert r["finish_reason"] == "stop"                  # normal terminal response
        assert "My answer stands." in r["text"]
    finally:
        conv.close()


def test_end_turn_unified_quota_digest_fails_over_to_a_healthy_lane(tmp_path):
    """Unified-CLI in-band quota digest arrives with default end_turn and must engage failover."""
    conv, log, conns = _make_tracked_conv(tmp_path, [
        [{"text": UNIFIED_QUOTA_TEXT}],                      # default end_turn result
        [{"text": "healthy lane ok"}],                       # failover retry on a fresh session
    ], max_failovers=1)
    try:
        r = conv.run([SYS, U1], TOOLS, "m")
        assert r["text"] == "healthy lane ok"
        assert len(_prompts(log)) == 2
        assert len(conns) >= 2
    finally:
        conv.close()


def test_end_turn_quota_digest_without_failover_budget_surfaces_rate_limited(tmp_path):
    """With max_failovers=0, end_turn quota digests surface RateLimited for host fallback."""
    import pytest
    from antigravity_acp_mcp.conversation import RateLimited
    for i, digest_text in enumerate((UNIFIED_QUOTA_TEXT, QUOTA_TEXT)):
        case_dir = tmp_path / f"case_{i}"
        case_dir.mkdir()
        conv, log, _ = _make_tracked_conv(case_dir, [
            [{"text": digest_text}],                         # default end_turn result
        ], max_failovers=0)
        try:
            with pytest.raises(RateLimited, match="end_turn"):
                conv.run([SYS, U1], TOOLS, "m")
            assert len(_prompts(log)) == 1
        finally:
            conv.close()


def test_end_turn_unified_quota_after_tools_keeps_stop(tmp_path):
    """#81-class invariant: tools already executed this turn → no automatic in-turn failover."""
    conv, log, _ = _make_tracked_conv(tmp_path, [
        [{"call": {"name": "fetch", "arguments": {"k": "a"}}},
         {"text": UNIFIED_QUOTA_TEXT}],
    ], max_failovers=1)
    try:
        msgs = [SYS, U1]
        r1 = conv.run(msgs, TOOLS, "m")
        assert len(r1["tool_calls"]) == 1
        msgs += [asst(r1["tool_calls"]), *tool_rows(r1["tool_calls"], ["A"])]
        r2 = conv.run(msgs, TOOLS, "m")
        assert r2["finish_reason"] == "stop"
        assert len(_prompts(log)) == 1
    finally:
        conv.close()


def test_end_turn_mentioning_unified_quota_mid_text_is_a_normal_answer(tmp_path):
    conv, _, _ = _make_tracked_conv(tmp_path, [
        [{"text": f"The error message was: {UNIFIED_QUOTA_TEXT} My answer stands."}],
    ], max_failovers=0)
    try:
        r = conv.run([SYS, U1], TOOLS, "m")
        assert r["finish_reason"] == "stop"
        assert "My answer stands." in r["text"]
    finally:
        conv.close()


def test_end_turn_third_party_quota_digest_fails_over_to_a_healthy_lane(tmp_path):
    """Issue #307: server-side (third-party) model quota digest, end_turn."""
    conv, log, conns = _make_tracked_conv(tmp_path, [
        [{"text": THIRD_PARTY_QUOTA_TEXT}],                   # default end_turn result
        [{"text": "healthy lane ok"}],                        # failover retry on a fresh session
    ], max_failovers=1)
    try:
        r = conv.run([SYS, U1], TOOLS, "m")
        assert r["text"] == "healthy lane ok"
        assert len(_prompts(log)) == 2
        assert len(conns) >= 2
    finally:
        conv.close()


def test_end_turn_third_party_quota_digest_without_failover_budget_surfaces_rate_limited(tmp_path):
    """Issue #307: max_failovers=0 surfaces RateLimited for host fallback."""
    import pytest
    from antigravity_acp_mcp.conversation import RateLimited
    conv, log, _ = _make_tracked_conv(tmp_path, [
        [{"text": THIRD_PARTY_QUOTA_TEXT}],                   # default end_turn result
    ], max_failovers=0)
    try:
        with pytest.raises(RateLimited, match="end_turn"):
            conv.run([SYS, U1], TOOLS, "m")
        assert len(_prompts(log)) == 1
    finally:
        conv.close()


def test_end_turn_mentioning_third_party_quota_mid_text_is_a_normal_answer(tmp_path):
    conv, _, _ = _make_tracked_conv(tmp_path, [
        [{"text": f"The error message was: {THIRD_PARTY_QUOTA_TEXT} My answer stands."}],
    ], max_failovers=0)
    try:
        r = conv.run([SYS, U1], TOOLS, "m")
        assert r["finish_reason"] == "stop"
        assert "My answer stands." in r["text"]
    finally:
        conv.close()
