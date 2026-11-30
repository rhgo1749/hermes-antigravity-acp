"""Issue #124: the Parked-MCP engine persists per-session usage totals.

The durable writer is the shared single owner ``parked/usage_store.py`` — both
engines write ONE schema, so an engine switch no longer blinds per-session
readers (e.g. the hermes-kanban-capacity report). These tests drive the REAL
parked Conversation against the fake agy and read the store file back.

The lane conftest pins ``HERMES_ANTIGRAVITY_ACP_STATE_FILE`` into tmp_path, so
these never touch a real Hermes home. Session identity is injected at the seam
boundary (``conversation.get_runtime_session_env``) to stay deterministic
regardless of the lane's gateway availability; the seam's own env/ContextVar
fallback is pinned by the compat tests.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

from antigravity_acp_mcp.acp_connection import AcpConnection
from antigravity_acp_mcp.conversation import Conversation

from ._support import FAKE_AGY, TOOLS

_CAPTURE = "antigravity_acp_mcp.conversation.get_runtime_session_env"


def _payload() -> dict:
    path = Path(os.environ["HERMES_ANTIGRAVITY_ACP_STATE_FILE"])
    if not path.exists():  # no frame ever reached the store: nothing was written
        return {}
    return json.loads(path.read_text(encoding="utf-8"))


def _make(tmp_path: Path, behaviour: dict) -> Conversation:
    # The fake indexes its script by the count of prompt events in this log;
    # without a log path every prompt would replay script[0].
    blob = json.dumps({**behaviour, "log": str(tmp_path / "agy.log")})

    def spawn(key: str, cwd: str) -> AcpConnection:
        conn = AcpConnection(sys.executable, [FAKE_AGY, blob], cwd)
        conn.start()
        conn.initialize()
        return conn

    return Conversation("k1", spawn)


def test_parked_turn_persists_usage_totals(tmp_path, monkeypatch):
    """In-window frames accumulate into the schema-v1 entry keyed by the
    explicit Hermes session id — the exact shape the Replay engine writes."""
    monkeypatch.setattr(_CAPTURE, lambda: ("hermes-c-session", "key-must-not-appear"))
    conv = _make(tmp_path, {"script": [[
        {"usage": {"used": 500, "size": 1_048_576}},
        {"usage": {"used": 250, "size": 1_048_576}},
        {"text": "ok"},
    ]]})
    try:
        result = conv.run([{"role": "user", "content": "q"}], TOOLS, "m")
        assert result["text"] == "ok"
    finally:
        conv.close()

    payload = _payload()
    entry = payload["usage_totals"]["hermes-c-session"]
    assert entry["schema"] == "antigravity-acp-usage-totals-v1"
    assert entry["summed_tokens"] == 750
    assert entry["frames_observed"] == 2
    assert entry["by_model"] == {"m": 750}
    assert entry["semantics"] == "unverified_server_semantics"
    assert entry["native_session_id_hash"].startswith("sha256:")
    assert payload["usage_drop_counters"]["frames_seen"] == 2
    assert "key-must-not-appear" not in json.dumps(payload)


def test_turns_accumulate_into_one_entry(tmp_path, monkeypatch):
    """A second turn on the same conversation adds to the SAME entry."""
    monkeypatch.setattr(_CAPTURE, lambda: ("hermes-c-two-turns", ""))
    conv = _make(tmp_path, {"script": [
        [{"usage": {"used": 100, "size": 1_048_576}}, {"text": "one"}],
        [{"usage": {"used": 40, "size": 1_048_576}}, {"text": "two"}],
    ]})
    msgs = [{"role": "user", "content": "q1"}]
    try:
        r1 = conv.run(msgs, TOOLS, "m")
        msgs = [*msgs, {"role": "assistant", "content": r1["text"]},
                {"role": "user", "content": "q2"}]
        conv.run(msgs, TOOLS, "m")
    finally:
        conv.close()

    entry = _payload()["usage_totals"]["hermes-c-two-turns"]
    assert entry["summed_tokens"] == 140
    assert entry["frames_observed"] == 2


def test_window_external_frames_never_reach_the_store(tmp_path, monkeypatch):
    """Parked filters window-external frames at the session boundary
    (session.py's prompt_active gate) BEFORE the durable writer: model-switch
    re-reports and session-init placeholders neither sum nor count.  Replay
    counts the same frames as dropped_outside_prompt_turn; the divergence is
    diagnostic-only and pinned here so neither engine may silently start
    accumulating re-reports (issue #124 decision)."""
    monkeypatch.setattr(_CAPTURE, lambda: ("hermes-c-window", ""))
    conv = _make(tmp_path, {
        "script": [[{"text": "ok"}]],
        "pre_prompt_usage": {"used": 9999, "size": 1},
    })
    try:
        result = conv.run([{"role": "user", "content": "q"}], TOOLS, "m")
        assert result["text"] == "ok"
    finally:
        conv.close()

    payload = _payload()
    assert "hermes-c-window" not in payload.get("usage_totals", {})
    assert payload.get("usage_drop_counters", {}).get("frames_seen", 0) == 0



def test_missing_session_identity_fails_closed(tmp_path, monkeypatch):
    """A seam lookup failure must NOT inherit a previous id: the frame is
    counted as dropped_no_session_identity and no totals entry is created."""

    def boom():
        raise RuntimeError("ambiguous delegated child")

    monkeypatch.setattr(_CAPTURE, boom)
    conv = _make(tmp_path, {"script": [[{"usage": {"used": 300, "size": 1}}, {"text": "ok"}]]})
    try:
        conv.run([{"role": "user", "content": "q"}], TOOLS, "m")
    finally:
        conv.close()

    payload = _payload()
    assert not payload.get("usage_totals")
    counters = payload["usage_drop_counters"]
    assert counters["frames_seen"] == 1
    assert counters["dropped_no_session_identity"] == 1
