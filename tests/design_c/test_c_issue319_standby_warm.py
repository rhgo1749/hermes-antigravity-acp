"""Regression tests for opt-in single-slot standby pre-warmer (issue #319)."""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path
from typing import Any

from antigravity_acp_mcp.acp_connection import AcpConnection
from antigravity_acp_mcp.conversation import Registry

from ._support import FAKE_AGY, SYS, TOOLS, asst, tool_rows


def _make_counting_spawn(log: Path, script: list[Any]):
    behaviour_json = json.dumps({"script": script, "log": str(log)})
    spawns: list[tuple[str, str]] = []

    def spawn(key: str, cwd: str) -> AcpConnection:
        spawns.append((key, cwd))
        conn = AcpConnection(sys.executable, [FAKE_AGY, behaviour_json], cwd)
        conn.start()
        conn.initialize()
        return conn

    return spawn, spawns


def _wait_for_slot(reg: Registry, timeout: float = 4.0) -> Any:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        with reg._standby._lock:
            slot = reg._standby._slot
        if slot is not None:
            return slot
        time.sleep(0.02)
    return None


def test_default_off_never_spawns_standby_child(tmp_path: Path) -> None:
    log = tmp_path / "standby_off.log"
    spawn, spawns = _make_counting_spawn(log, [[{"text": "ok"}]])
    reg = Registry(spawn, idle_ttl=60.0, reaper_interval=0.0, standby_refill_delay=0.01)
    try:
        res = reg.get("conv-1").run([SYS, {"role": "user", "content": "hi"}], TOOLS, "fake-model")
        assert res["text"] == "ok"
        time.sleep(0.12)
        assert len(spawns) == 1
        assert reg._standby._slot is None
    finally:
        reg.close_all()


def test_opt_in_standby_warms_and_claims_for_new_conversation_with_mcp_tool_callbacks(
    tmp_path: Path, caplog
) -> None:
    log = tmp_path / "standby_hit.log"
    step = [{"call": {"name": "fetch", "arguments": {"k": "a"}}}, {"text": "tool reply"}]
    script = [step, step]
    spawn, spawns = _make_counting_spawn(log, script)
    reg = Registry(
        spawn,
        idle_ttl=60.0,
        max_idle_warm=2,
        reaper_interval=0.0,
        env_source={"HERMES_ANTIGRAVITY_ACP_MCP_STANDBY_WARM": "1"},
        standby_refill_delay=0.02,
    )
    try:
        # First keyed conversation opens cold and schedules a standby pre-warm.
        c1 = reg.get("conv-1")
        msgs1: list[dict[str, Any]] = [SYS, {"role": "user", "content": "turn 1"}]
        r1 = c1.run(msgs1, TOOLS, "fake-model", thinking="high")
        msgs1 += [asst(r1["tool_calls"]), *tool_rows(r1["tool_calls"], ["v1"])]
        assert c1.run(msgs1, TOOLS, "fake-model", thinking="high")["text"] == "tool reply"

        slot = _wait_for_slot(reg)
        assert slot is not None, "standby slot was not pre-warmed"
        standby_conn = slot.conn
        standby_cwd = slot.cwd
        assert Path(standby_cwd).is_dir()

        # Second brand-new keyed conversation claims the exact standby conn + cwd and runs MCP tools cleanly.
        with caplog.at_level("INFO", logger="antigravity_acp_mcp.conversation"):
            c2 = reg.get("conv-2")
            msgs2: list[dict[str, Any]] = [SYS, {"role": "user", "content": "turn 2"}]
            r2 = c2.run(msgs2, TOOLS, "fake-model", thinking="high")
            assert c2.conn is standby_conn
            assert c2.cwd == standby_cwd
            assert len(r2["tool_calls"]) == 1
            msgs2 += [asst(r2["tool_calls"]), *tool_rows(r2["tool_calls"], ["v2"])]
            assert c2.run(msgs2, TOOLS, "fake-model", thinking="high")["text"] == "tool reply"
        assert "standby=hit" in caplog.text
    finally:
        reg.close_all()
        assert reg._standby._slot is None
        assert reg._standby._worker is None
        assert not Path(standby_cwd).exists()


def test_zero_tool_and_stateless_calls_never_consume_or_trigger_standby(tmp_path: Path) -> None:
    log = tmp_path / "standby_zero_tool.log"
    spawn, spawns = _make_counting_spawn(log, [[{"text": "ok"}]])
    reg = Registry(
        spawn,
        idle_ttl=60.0,
        max_idle_warm=2,
        reaper_interval=0.0,
        standby_warm=True,
        standby_refill_delay=0.02,
    )
    try:
        # 1. Zero-tool keyed call must NOT trigger standby pre-warm.
        reg.get("conv-notools").run([SYS, {"role": "user", "content": "plain"}], [], "fake-model")
        time.sleep(0.12)
        assert len(spawns) == 1
        assert reg._standby._slot is None

        # 2. Stateless guest call must NOT trigger standby pre-warm.
        guest = reg.guest()
        try:
            guest.run([SYS, {"role": "user", "content": "aux"}], TOOLS, "fake-model")
        finally:
            guest.close()
        time.sleep(0.12)
        assert len(spawns) == 2
        assert reg._standby._slot is None

        # 3. Tool-bearing keyed conversation warms a standby slot; a subsequent zero-tool call must NOT consume it.
        reg.get("conv-tools").run([SYS, {"role": "user", "content": "with tools"}], TOOLS, "fake-model")
        slot = _wait_for_slot(reg)
        assert slot is not None
        reg.get("conv-notools-2").run([SYS, {"role": "user", "content": "plain 2"}], [], "fake-model")
        with reg._standby._lock:
            assert reg._standby._slot is slot
    finally:
        reg.close_all()


def test_mismatch_ttl_expiry_dead_child_and_max_idle_zero_reap_standby_cleanly(tmp_path: Path) -> None:
    # 1. Mismatch on thinking / model / tools reaps old standby child and removes its temp cwd.
    log = tmp_path / "standby_cleanup.log"
    spawn, _spawns = _make_counting_spawn(log, [[{"text": "ok"}]])
    reg = Registry(
        spawn,
        idle_ttl=60.0,
        max_idle_warm=2,
        reaper_interval=0.0,
        standby_warm=True,
        standby_refill_delay=0.02,
    )
    try:
        reg.get("conv-a").run([SYS, {"role": "user", "content": "hi"}], TOOLS, "fake-model-a", thinking="high")
        slot1 = _wait_for_slot(reg)
        assert slot1 is not None
        cwd1 = Path(slot1.cwd)
        assert cwd1.is_dir()

        # Different thinking level -> old standby slot is reaped (child closed + temp cwd deleted).
        reg.get("conv-b").run([SYS, {"role": "user", "content": "hi"}], TOOLS, "fake-model-a", thinking="low")
        assert slot1._closed is True
        assert not cwd1.exists()

        # 2. TTL expiry reaped by reap_idle().
        slot2 = _wait_for_slot(reg)
        assert slot2 is not None
        cwd2 = Path(slot2.cwd)
        assert cwd2.is_dir()
        assert reg.reap_idle(now=slot2.created_at + 120.0) == 2  # both conversations + standby expired past 60s TTL
        assert slot2._closed is True
        assert not cwd2.exists()
        assert reg._standby._slot is None
    finally:
        reg.close_all()

    # 3. max_idle_warm=0 disables standby pre-warming completely.
    log0 = tmp_path / "standby_cap0.log"
    spawn0, spawns0 = _make_counting_spawn(log0, [[{"text": "ok"}]])
    reg0 = Registry(
        spawn0,
        idle_ttl=60.0,
        max_idle_warm=0,
        reaper_interval=0.0,
        standby_warm=True,
        standby_refill_delay=0.01,
    )
    try:
        reg0.get("conv-cap0").run([SYS, {"role": "user", "content": "hi"}], TOOLS, "fake-model")
        time.sleep(0.1)
        assert len(spawns0) == 1
        assert reg0._standby._slot is None
    finally:
        reg0.close_all()
