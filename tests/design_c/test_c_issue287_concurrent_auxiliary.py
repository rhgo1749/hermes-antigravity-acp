"""Issue #287: concurrent auxiliary calls must not supersede each other.

Regression coverage for Option A:
- Four concurrent ``vision`` auxiliary calls sharing the same
  ``auxiliary:vision`` affinity slot all finish without ``superseded`` errors;
  overlapping calls run in stateless guests that close cleanly in ``finally``.
- Guest execution forwards ``model``, ``reasoning_effort`` (``thinking``), and
  the request-scoped ``cancel_token``.
- Sequential auxiliary calls still reuse the warm ``auxiliary:vision`` slot
  without spawning a guest (#144/#159).
- ``Registry.guest()`` forwards a defensive copy of ``self._env_source``.
- Non-auxiliary live main sessions still retire/supersede normally instead of
  returning ``{"guest": True}``.
"""
from __future__ import annotations

import contextvars
import json
import os
import sys
import threading
import time
import types
from typing import Any

import pytest

import antigravity_acp_mcp.client as parked_client
import antigravity_acp_mcp.conversation as parked_conv
from antigravity_acp_mcp.acp_connection import AcpConnection
from antigravity_acp_mcp.client import AntigravityAcpMcpClient
from antigravity_acp_mcp.conversation import Conversation, ProviderError, Registry

from ._support import FAKE_AGY as FAKE, SYS, TOOLS, asst, make_conv, tool_rows


def _install_fake_aux_context(monkeypatch: pytest.MonkeyPatch) -> contextvars.ContextVar:
    aux_ctx: contextvars.ContextVar = contextvars.ContextVar(
        "issue287_auxiliary_relay_call", default=None
    )
    fake_aux = types.ModuleType("agent.auxiliary_client")
    fake_aux._RELAY_AUX_CALL_CONTEXT = aux_ctx
    monkeypatch.setitem(sys.modules, "agent.auxiliary_client", fake_aux)
    return aux_ctx


def _vision_messages(idx: int) -> list[dict[str, Any]]:
    return [
        {
            "role": "user",
            "content": [
                {"type": "text", "text": f"Describe image {idx}"},
                {
                    "type": "image_url",
                    "image_url": {"url": f"data:image/png;base64,AAAA{idx}"},
                },
            ],
        }
    ]


def test_four_concurrent_vision_auxiliary_calls_complete_via_guests_and_clean_up(
    tmp_path, monkeypatch
) -> None:
    aux_ctx = _install_fake_aux_context(monkeypatch)
    monkeypatch.setenv("HERMES_SESSION_KEY", f"issue287-concurrent-{tmp_path.name}")
    monkeypatch.setattr(parked_client, "_registries", {})
    monkeypatch.setattr(parked_client, "_registry_env_states", {})

    spawn_lock = threading.Lock()
    spawned_conns: list[AcpConnection] = []
    first_entered = threading.Event()
    release_first = threading.Event()
    guest_lock = threading.Lock()
    guest_convs: list[Conversation] = []
    guest_run_args: list[dict[str, Any]] = []

    def spawn(key: str, cwd: str) -> AcpConnection:
        with spawn_lock:
            call_num = len(spawned_conns)
        log = tmp_path / f"agy-{call_num}.log"
        # First call stays open until the other 3 have entered begin() and
        # routed to guests; deterministic overlap without fragile sleeps.
        script = (
            [[{"silent": 0.4}, {"text": f"vision-ok-{call_num}"}]]
            if call_num == 0
            else [[{"text": f"vision-ok-{call_num}"}]]
        )
        behaviour = json.dumps({"script": script, "log": str(log)})
        if call_num == 0:
            first_entered.set()
            release_first.wait(timeout=10.0)
        conn = AcpConnection(sys.executable, [FAKE, behaviour], cwd)
        conn.start()
        conn.initialize(timeout=10.0)
        with spawn_lock:
            spawned_conns.append(conn)
        return conn

    orig_guest = Registry.guest

    def tracked_guest(self: Registry) -> Conversation:
        conv = orig_guest(self)
        orig_run = conv.run

        def tracked_run(messages, tools, model, token=None, thinking=None):
            with guest_lock:
                guest_run_args.append(
                    {
                        "model": model,
                        "thinking": thinking,
                        "token_is_event": isinstance(token, threading.Event),
                    }
                )
            return orig_run(messages, tools, model, token, thinking)

        conv.run = tracked_run  # type: ignore[method-assign]
        with guest_lock:
            guest_convs.append(conv)
        return conv

    monkeypatch.setattr(Registry, "guest", tracked_guest)

    reg = Registry(spawn, idle_ttl=60.0, max_idle_warm=4, max_failovers=0)
    monkeypatch.setattr(parked_client, "_registry", lambda *a, **kw: reg)
    monkeypatch.setattr(
        parked_client,
        "_capture_turn_env",
        lambda *, command, args, raw_env: (dict(raw_env), str(tmp_path), "", {}),
    )
    monkeypatch.setattr(
        parked_client,
        "_resolve_launcher",
        lambda **kw: (sys.executable, [FAKE]),
    )

    outcomes: dict[int, Any] = {}
    errors: dict[int, BaseException] = {}
    outcomes_lock = threading.Lock()
    clients = [
        AntigravityAcpMcpClient(acp_command=sys.executable, acp_args=[FAKE])
        for _ in range(4)
    ]

    def worker(idx: int) -> None:
        tok = aux_ctx.set({"task": "vision", "request_id": f"aux-req-{idx}"})
        try:
            if idx != 0:
                assert first_entered.wait(timeout=10.0), "call 0 never entered spawn"
                # Wait briefly so call 0 is confirmed live on the shared slot.
                time.sleep(0.05 * idx)
            comp = clients[idx].chat.completions.create(
                model="fake-model-a",
                messages=_vision_messages(idx),
                reasoning_effort="high",
            )
            text = comp.choices[0].message.content
            with outcomes_lock:
                outcomes[idx] = text
        except BaseException as exc:  # noqa: BLE001 - asserted below
            with outcomes_lock:
                errors[idx] = exc
        finally:
            aux_ctx.reset(tok)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(4)]
    threads[0].start()
    assert first_entered.wait(timeout=10.0)
    for t in threads[1:]:
        t.start()

    # Wait until the 3 overlapping calls have all been dispatched as guests
    # before releasing call 0, proving true concurrent execution.
    deadline = time.monotonic() + 10.0
    while time.monotonic() < deadline:
        with guest_lock:
            if len(guest_convs) == 3:
                break
        time.sleep(0.02)
    release_first.set()

    for t in threads:
        t.join(timeout=20.0)
        assert not t.is_alive()

    try:
        assert not errors, f"unexpected concurrent auxiliary errors: {errors!r}"
        assert set(outcomes) == {0, 1, 2, 3}
        for idx, text in outcomes.items():
            assert text.startswith("vision-ok-"), f"call {idx} got {text!r}"
            assert "superseded" not in text

        assert len(guest_convs) == 3
        for g in guest_convs:
            assert g.closed is True
            assert g.conn is None

        assert len(guest_run_args) == 3
        for args in guest_run_args:
            assert args == {
                "model": "fake-model-a",
                "thinking": "high",
                "token_is_event": True,
            }

        # Every guest child (3 of the 4 spawns) must have exited after finally close().
        exited_deadline = time.monotonic() + 10.0
        while time.monotonic() < exited_deadline:
            exited_count = sum(1 for c in spawned_conns if c.exited)
            if exited_count >= 3:
                break
            time.sleep(0.05)
        assert sum(1 for c in spawned_conns if c.exited) >= 3
        # Warm owner slot stays open and not closed for subsequent sequential reuse.
        tok = aux_ctx.set({"task": "vision", "request_id": "check-owner"})
        try:
            owner_key = parked_client._conversation_affinity(_vision_messages(0), os.getcwd())
        finally:
            aux_ctx.reset(tok)
        assert list(reg._conversations) == [owner_key]
        owner_conv = reg._conversations[owner_key]
        assert owner_conv.closed is False
        assert owner_conv.live is False
    finally:
        for c in clients:
            c.close()
        reg.close_all()
        assert all(c.exited for c in spawned_conns)


def test_sequential_vision_auxiliary_calls_reuse_warm_slot(tmp_path, monkeypatch) -> None:
    aux_ctx = _install_fake_aux_context(monkeypatch)
    monkeypatch.setenv("HERMES_SESSION_KEY", f"issue287-seq-{tmp_path.name}")
    monkeypatch.setattr(parked_client, "_registries", {})
    monkeypatch.setattr(parked_client, "_registry_env_states", {})

    spawned_conns: list[AcpConnection] = []
    guest_calls = 0

    def spawn(key: str, cwd: str) -> AcpConnection:
        log = tmp_path / f"seq-{len(spawned_conns)}.log"
        behaviour = json.dumps(
            {
                "script": [[{"text": "first"}], [{"text": "second"}]],
                "log": str(log),
            }
        )
        conn = AcpConnection(sys.executable, [FAKE, behaviour], cwd)
        conn.start()
        conn.initialize(timeout=10.0)
        spawned_conns.append(conn)
        return conn

    orig_guest = Registry.guest

    def tracked_guest(self: Registry) -> Conversation:
        nonlocal guest_calls
        guest_calls += 1
        return orig_guest(self)

    monkeypatch.setattr(Registry, "guest", tracked_guest)
    reg = Registry(spawn, idle_ttl=60.0, max_idle_warm=4, max_failovers=0)
    monkeypatch.setattr(parked_client, "_registry", lambda *a, **kw: reg)
    monkeypatch.setattr(
        parked_client,
        "_capture_turn_env",
        lambda *, command, args, raw_env: (dict(raw_env), str(tmp_path), "", {}),
    )
    monkeypatch.setattr(
        parked_client,
        "_resolve_launcher",
        lambda **kw: (sys.executable, [FAKE]),
    )

    client = AntigravityAcpMcpClient(acp_command=sys.executable, acp_args=[FAKE])
    try:
        tok = aux_ctx.set({"task": "vision", "request_id": "seq-1"})
        try:
            msgs = _vision_messages(0)
            c1 = client.chat.completions.create(model="fake-model-a", messages=msgs)
        finally:
            aux_ctx.reset(tok)

        # Follow-up in same auxiliary:vision slot after call 1 completed.
        tok = aux_ctx.set({"task": "vision", "request_id": "seq-2"})
        try:
            msgs2 = msgs + [
                {"role": "assistant", "content": c1.choices[0].message.content},
                {"role": "user", "content": "Follow up"},
            ]
            c2 = client.chat.completions.create(model="fake-model-a", messages=msgs2)
        finally:
            aux_ctx.reset(tok)

        assert c1.choices[0].message.content == "first"
        assert c2.choices[0].message.content == "second"
        assert guest_calls == 0
        assert len(spawned_conns) == 1
    finally:
        client.close()
        reg.close_all()


def test_guest_failure_still_closes_guest_child(tmp_path, monkeypatch) -> None:
    aux_ctx = _install_fake_aux_context(monkeypatch)
    monkeypatch.setenv("HERMES_SESSION_KEY", f"issue287-err-{tmp_path.name}")
    monkeypatch.setattr(parked_client, "_registries", {})
    monkeypatch.setattr(parked_client, "_registry_env_states", {})

    def dummy_spawn(key: str, cwd: str) -> AcpConnection:
        raise AssertionError("dummy spawn should not run in this mocked test")

    reg = Registry(dummy_spawn, idle_ttl=60.0, max_idle_warm=4, max_failovers=0)
    tok = aux_ctx.set({"task": "vision", "request_id": "setup-owner"})
    try:
        owner_key = parked_client._conversation_affinity(_vision_messages(1), os.getcwd())
    finally:
        aux_ctx.reset(tok)
    owner = reg.get(owner_key)
    owner.view = parked_conv._inflight_view(_vision_messages(0))
    owner.run = lambda *a, **kw: {"guest": True}  # type: ignore[method-assign]

    closed_guests: list[bool] = []
    fake_guest = Conversation("", dummy_spawn, stateless=True)
    orig_close = fake_guest.close

    def tracked_close() -> None:
        closed_guests.append(True)
        orig_close()

    def failing_run(*a, **kw):
        raise ProviderError("synthetic guest failure")

    fake_guest.close = tracked_close  # type: ignore[method-assign]
    fake_guest.run = failing_run  # type: ignore[method-assign]

    monkeypatch.setattr(reg, "guest", lambda: fake_guest)
    monkeypatch.setattr(parked_client, "_registry", lambda *a, **kw: reg)
    monkeypatch.setattr(
        parked_client,
        "_capture_turn_env",
        lambda *, command, args, raw_env: (dict(raw_env), str(tmp_path), "", {}),
    )
    monkeypatch.setattr(
        parked_client,
        "_resolve_launcher",
        lambda **kw: (sys.executable, [FAKE]),
    )

    client = AntigravityAcpMcpClient(acp_command=sys.executable, acp_args=[FAKE])
    tok = aux_ctx.set({"task": "vision", "request_id": "err-1"})
    try:
        with pytest.raises(ProviderError, match="synthetic guest failure"):
            client.chat.completions.create(
                model="fake-model-a", messages=_vision_messages(1)
            )
    finally:
        aux_ctx.reset(tok)
        client.close()
        owner.view = parked_conv.TurnView()
        reg.close_all()

    assert closed_guests == [True]


def test_registry_guest_forwards_defensive_copy_of_env_source() -> None:
    def dummy_spawn(key: str, cwd: str) -> AcpConnection:
        raise AssertionError("spawn unused")

    source = {
        "HERMES_ANTIGRAVITY_ACP_STEP_DEADLINE_SECONDS": "42",
        "CUSTOM_PROFILE_MARKER": "profile-a",
    }
    reg = Registry(dummy_spawn, env_source=source)
    guest1 = reg.guest()
    try:
        assert guest1.stateless is True
        assert guest1._env_source == source
        assert guest1._env_source is not reg._env_source

        source["CUSTOM_PROFILE_MARKER"] = "mutated-outside"
        assert guest1._env_source["CUSTOM_PROFILE_MARKER"] == "profile-a"

        reg._env_source = {"CUSTOM_PROFILE_MARKER": "profile-b"}
        guest2 = reg.guest()
        try:
            assert guest2._env_source == {"CUSTOM_PROFILE_MARKER": "profile-b"}
        finally:
            guest2.close()
    finally:
        guest1.close()


def test_live_non_auxiliary_main_session_is_not_routed_to_guest(
    tmp_path, monkeypatch
) -> None:
    aux_ctx = _install_fake_aux_context(monkeypatch)
    conv, _ = make_conv(tmp_path, [[{"text": "first"}], [{"text": "second"}]])
    try:
        # Ensure we are outside any auxiliary call context.
        assert aux_ctx.get() is None
        conv.view = parked_conv._inflight_view([SYS, {"role": "user", "content": "u1"}])
        started = conv.begin(
            [SYS, {"role": "user", "content": "u2"}],
            None,
            "m",
        )
        assert "guest" not in started
        assert started["need_open"] is True
    finally:
        conv.close()


def test_live_auxiliary_resume_held_stays_on_owner_while_overlapping_call_is_guest(
    tmp_path, monkeypatch
) -> None:
    aux_ctx = _install_fake_aux_context(monkeypatch)
    conv, _ = make_conv(
        tmp_path,
        [[{"call": {"name": "fetch", "arguments": {"k": "a"}}}, {"text": "aux-tool-done"}]],
    )
    tok = aux_ctx.set({"task": "vision", "request_id": "held-1"})
    try:
        msgs = [SYS, {"role": "user", "content": "run tool"}]
        r1 = conv.run(msgs, TOOLS, "fake-model-a")
        assert [c.arguments for c in r1["tool_calls"]] == [{"k": "a"}]
        assert conv.view.live is True

        # An unrelated overlapping auxiliary call must route to a guest without
        # retiring the owner waiting on held tool results.
        tok2 = aux_ctx.set({"task": "vision", "request_id": "overlap-2"})
        try:
            assert conv.begin(_vision_messages(9), TOOLS, "fake-model-a") == {"guest": True}
        finally:
            aux_ctx.reset(tok2)

        # The held tool-result continuation must stay on the owner and finish.
        msgs += [asst(r1["tool_calls"]), *tool_rows(r1["tool_calls"], ["A"])]
        r2 = conv.run(msgs, TOOLS, "fake-model-a")
        assert r2["tool_calls"] == []
        assert r2["text"] == "aux-tool-done"
    finally:
        aux_ctx.reset(tok)
        conv.close()
