"""Regression tests for background idle child reaper on Registry (issue #320 Part 1)."""

from __future__ import annotations

import json
import sys
import threading
import time
from pathlib import Path
from typing import Any

from antigravity_acp_mcp.acp_connection import AcpConnection
from antigravity_acp_mcp.conversation import Registry

from ._support import FAKE_AGY, SYS, TOOLS, asst, tool_rows


def _make_spawn(log: Path, script: list[Any]):
    behaviour_json = json.dumps({"script": script, "log": str(log)})

    def spawn(key: str, cwd: str) -> AcpConnection:
        conn = AcpConnection(sys.executable, [FAKE_AGY, behaviour_json], cwd)
        conn.start()
        conn.initialize()
        return conn

    return spawn


def test_background_reaper_closes_idle_child_after_ttl_and_stops_on_close_all(tmp_path: Path) -> None:
    log = tmp_path / "reaper_idle.log"
    reg = Registry(
        _make_spawn(log, [[{"text": "hello"}]]),
        idle_ttl=0.12,
        reaper_interval=0.03,
    )
    try:
        # Lazy start: no background thread until a keyed conversation is tracked.
        assert reg._reaper_thread is None
        conv = reg.get("sess-idle")
        assert reg._reaper_thread is not None and reg._reaper_thread.is_alive()
        assert reg._reaper_thread.daemon is True

        res = conv.run([SYS, {"role": "user", "content": "hi"}], TOOLS, "fake-model")
        assert res["text"] == "hello"
        assert not conv.closed

        deadline = time.monotonic() + 2.0
        while not conv.closed and time.monotonic() < deadline:
            time.sleep(0.02)
        assert conv.closed, "background reaper did not close idle conversation after idle_ttl"
        assert "sess-idle" not in reg._conversations
    finally:
        reaper_thread = reg._reaper_thread
        reg.close_all()
        if reaper_thread is not None:
            assert not reaper_thread.is_alive(), "reaper thread leaked after close_all()"


def test_background_reaper_never_reaps_inflight_or_handed_conversation(tmp_path: Path) -> None:
    log = tmp_path / "reaper_live.log"
    script = [
        [
            {"call": {"name": "fetch", "arguments": {"k": "a"}}},
            {"text": "finished after tool"},
        ]
    ]
    reg = Registry(
        _make_spawn(log, script),
        idle_ttl=0.05,
        reaper_interval=0.02,
    )
    try:
        conv = reg.get("sess-handed")
        msgs: list[dict[str, Any]] = [SYS, {"role": "user", "content": "run tool"}]
        r1 = conv.run(msgs, TOOLS, "fake-model")
        assert len(r1["tool_calls"]) == 1
        assert conv.handed

        # Wait well past idle_ttl while the tool call is handed out to Hermes.
        time.sleep(0.18)
        assert not conv.closed, "reaper closed a conversation with handed tool calls!"
        assert "sess-handed" in reg._conversations

        # Completing the tool turn succeeds on the still-warm session.
        msgs += [asst(r1["tool_calls"]), *tool_rows(r1["tool_calls"], ["ok"])]
        r2 = conv.run(msgs, TOOLS, "fake-model")
        assert r2["text"] == "finished after tool"

        # Now that the turn is idle, the reaper reaps it once idle_ttl elapses.
        deadline = time.monotonic() + 2.0
        while not conv.closed and time.monotonic() < deadline:
            time.sleep(0.02)
        assert conv.closed
    finally:
        reg.close_all()


def test_background_reaper_never_reaps_active_running_turn(tmp_path: Path) -> None:
    log = tmp_path / "reaper_active.log"
    script = [[{"sleep": 0.25}, {"text": "slow reply"}]]
    reg = Registry(
        _make_spawn(log, script),
        idle_ttl=0.05,
        reaper_interval=0.02,
    )
    out: dict[str, Any] = {}
    err: list[BaseException] = []

    def runner() -> None:
        try:
            conv = reg.get("sess-active")
            out["res"] = conv.run([SYS, {"role": "user", "content": "slow"}], TOOLS, "fake-model")
        except BaseException as exc:  # noqa: BLE001
            err.append(exc)

    try:
        t = threading.Thread(target=runner)
        t.start()
        t.join(timeout=5.0)
        assert not err, f"unexpected error: {err}"
        assert out["res"]["text"] == "slow reply"
    finally:
        reg.close_all()


def test_reaper_can_be_disabled_and_restarts_cleanly_after_close_all(tmp_path: Path) -> None:
    log = tmp_path / "reaper_toggle.log"
    reg_off = Registry(_make_spawn(log, [[{"text": "ok"}]]), idle_ttl=0.05, reaper_interval=0.0)
    try:
        reg_off.get("sess-off")
        assert reg_off._reaper_thread is None
    finally:
        reg_off.close_all()

    reg = Registry(_make_spawn(log, [[{"text": "ok"}]]), idle_ttl=60.0, reaper_interval=0.05)
    try:
        reg.get("sess-1")
        t1 = reg._reaper_thread
        assert t1 is not None and t1.is_alive()
        reg.close_all()
        assert not t1.is_alive()

        # Reusing the Registry after close_all starts a fresh reaper cleanly.
        reg.get("sess-2")
        t2 = reg._reaper_thread
        assert t2 is not None and t2.is_alive() and t2 is not t1
    finally:
        t_final = reg._reaper_thread
        reg.close_all()
        if t_final is not None:
            assert not t_final.is_alive()
