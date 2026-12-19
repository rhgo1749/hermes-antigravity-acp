"""Issue #255: classified opener failures must not become false external supersede errors.

A connection close that outlasts the 0.2 second poll interval is the regression shape: retiring from the
spawn/resume thread used to advance the generation while that thread was still alive.
"""

import threading
import time

import pytest

from antigravity_acp_mcp import conversation as conv_mod
from antigravity_acp_mcp.acp_connection import AcpProcessExit, AcpRpcError
from antigravity_acp_mcp.conversation import (
    CancelledByUser,
    Conversation,
    ModelUnsupported,
    ProviderError,
    RateLimited,
)

U1 = {"role": "user", "content": "check a and b"}
SYS = {"role": "system", "content": "You are Hermes."}
MODEL = "fake-model-a"


class _SlowCloseConn:
    """Fake connection whose close exceeds the poller's join interval."""

    exited = False

    def __init__(self, close_delay: float = 0.45) -> None:
        self.close_delay = close_delay
        self.closed_at: float | None = None
        self.close_started = threading.Event()
        self.close_finished = threading.Event()
        self.supports_session_resume = False
        self.child_home = None

    def close(self) -> None:
        self.close_started.set()
        time.sleep(self.close_delay)
        self.closed_at = time.monotonic()
        self.close_finished.set()


def _trigger(kind: str) -> Exception:
    if kind == "model":
        return AcpRpcError(-32602, f"Unknown model ID: {MODEL}")
    if kind == "quota":
        return AcpProcessExit("child exited", exit_status=-1, retry_class="rate-limit")
    return AcpProcessExit("child exited", exit_status=-1, retry_class="authentication")


def _stub_open(conv: Conversation, monkeypatch, conn: _SlowCloseConn, kind: str) -> None:
    conv.conn = conn
    monkeypatch.setattr(conv, "_connection", lambda model=None: conn)

    def fail_new_session(*_args, **_kwargs):
        raise _trigger(kind)

    monkeypatch.setattr(conv_mod, "new_session", fail_new_session)


def _resume_handle(conv: Conversation) -> dict:
    return {
        "gen": conv.gen,
        "token": threading.Event(),
        "resume_ckpt": {"session_id": "s1", "model": MODEL},
        "resume_delta": [U1],
        "messages": [SYS, U1],
        "tools": [],
        "model": MODEL,
        "tools_fp": "[]",
        "thinking": None,
    }


def _stub_resume(conv: Conversation, monkeypatch, conn: _SlowCloseConn, kind: str) -> None:
    conn.supports_session_resume = True
    conv.conn = conn
    monkeypatch.setattr(conv, "_connection", lambda model=None: conn)

    class _Server:
        server_name = "hermes-test"
        tool_names: list[str] = []

        def __init__(self, *_args, **_kwargs) -> None:
            pass

        def start(self):
            return self

        def acp_mcp_server_config(self) -> dict:
            return {}

        def retire(self) -> None:
            pass

        def mark_completed(self, _call) -> None:
            pass

        def close(self) -> None:
            pass

    def fail_resume(*_args, **_kwargs):
        raise _trigger(kind)

    monkeypatch.setattr(conv_mod, "ParkedMcpServer", _Server)
    monkeypatch.setattr(conv_mod, "resume_session", fail_resume)


def _assert_original_failure(caught, expected_type: type[Exception], fragment: str, conn: _SlowCloseConn,
                             conv: Conversation) -> None:
    assert type(caught.value) is expected_type
    assert "superseded by a newer request" not in str(caught.value)
    assert fragment in str(caught.value)
    assert conn.closed_at is not None
    assert conv.conn is None


def _capture(call):
    result: dict[str, BaseException | None] = {}

    def target() -> None:
        try:
            call()
        except BaseException as exc:  # noqa: BLE001 - assert the propagated exception in the test thread
            result["error"] = exc
        else:
            result["error"] = None

    thread = threading.Thread(target=target, daemon=True)
    thread.start()
    return thread, result


@pytest.mark.parametrize(("kind", "expected_type", "fragment"), [
    ("model", ModelUnsupported, "model unsupported"),
    ("quota", RateLimited, "request failed"),
    ("auth", ProviderError, "request failed"),
])
def test_slow_close_does_not_mask_open_failure(tmp_path, monkeypatch, kind, expected_type, fragment):
    conv = Conversation("k1", lambda *_args: None, cwd=str(tmp_path), max_failovers=0)
    conn = _SlowCloseConn()
    _stub_open(conv, monkeypatch, conn, kind)
    try:
        with pytest.raises(expected_type) as caught:
            conv.run([SYS, U1], [], MODEL, threading.Event())
        _assert_original_failure(caught, expected_type, fragment, conn, conv)
    finally:
        conv.close()


@pytest.mark.parametrize(("kind", "expected_type", "fragment"), [
    ("model", ModelUnsupported, "model unsupported"),
    ("quota", RateLimited, "request failed"),
    ("auth", ProviderError, "request failed"),
])
def test_slow_close_does_not_mask_resume_failure(tmp_path, monkeypatch, kind, expected_type, fragment):
    conv = Conversation("k1", lambda *_args: None, cwd=str(tmp_path))
    conn = _SlowCloseConn()
    _stub_resume(conv, monkeypatch, conn, kind)
    try:
        with pytest.raises(expected_type) as caught:
            conv._resume_or_replay(_resume_handle(conv))
        _assert_original_failure(caught, expected_type, fragment, conn, conv)
    finally:
        conv.close()


def test_genuine_external_supersede_still_reports_within_poll_interval(tmp_path, monkeypatch):
    conv = Conversation("k1", lambda *_args: None, cwd=str(tmp_path))
    conn = _SlowCloseConn(close_delay=0.0)
    gate = threading.Event()

    def blocking_new_session(*_args, **_kwargs):
        gate.wait(timeout=5.0)
        raise AcpProcessExit("late exit", exit_status=-1, retry_class=None)

    _stub_open(conv, monkeypatch, conn, "model")
    monkeypatch.setattr(conv_mod, "new_session", blocking_new_session)
    token = threading.Event()

    def external_retire():
        time.sleep(0.35)
        with conv.lock:
            conv.gen += 1

    threading.Thread(target=external_retire, daemon=True).start()
    started = time.monotonic()
    try:
        with pytest.raises(ProviderError, match="superseded by a newer request"):
            conv._open_interruptibly(conv.gen, [SYS, U1], [], MODEL, "[]", token)
        assert time.monotonic() - started < 1.5
    finally:
        gate.set()
        conv.close()


def test_cancel_during_open_still_wins_within_poll_interval(tmp_path, monkeypatch):
    conv = Conversation("k1", lambda *_args: None, cwd=str(tmp_path))
    conn = _SlowCloseConn(close_delay=0.0)
    gate = threading.Event()

    def blocking_new_session(*_args, **_kwargs):
        gate.wait(timeout=5.0)
        raise AcpProcessExit("late exit", exit_status=-1, retry_class=None)

    _stub_open(conv, monkeypatch, conn, "model")
    monkeypatch.setattr(conv_mod, "new_session", blocking_new_session)
    token = threading.Event()

    def canceller():
        time.sleep(0.35)
        token.set()

    threading.Thread(target=canceller, daemon=True).start()
    started = time.monotonic()
    try:
        with pytest.raises(CancelledByUser):
            conv._open_interruptibly(conv.gen, [SYS, U1], [], MODEL, "[]", token)
        assert time.monotonic() - started < 1.5
    finally:
        gate.set()
        conv.close()


def test_late_open_failure_after_supersede_still_drops_connection(tmp_path, monkeypatch):
    conv = Conversation("k1", lambda *_args: None, cwd=str(tmp_path), max_failovers=0)
    conn = _SlowCloseConn(close_delay=0.0)
    entered, release = threading.Event(), threading.Event()
    conv.conn = conn
    monkeypatch.setattr(conv, "_connection", lambda model=None: conn)

    def blocked_new_session(*_args, **_kwargs):
        entered.set()
        release.wait(timeout=5.0)
        raise AcpRpcError(-32602, f"Unknown model ID: {MODEL}")

    monkeypatch.setattr(conv_mod, "new_session", blocked_new_session)
    token = threading.Event()
    thread, result = _capture(lambda: conv._open_interruptibly(
        conv.gen, [SYS, U1], [], MODEL, "[]", token
    ))
    try:
        assert entered.wait(2.0)
        with conv.lock:
            conv._retire("superseded")
        thread.join(2.0)
        assert not thread.is_alive()
        assert isinstance(result.get("error"), ProviderError)
        assert "superseded by a newer request" in str(result["error"])
        release.set()
        assert conn.close_finished.wait(2.0)
        assert conv.conn is None
    finally:
        release.set()
        conv.close()


def test_late_resume_failure_after_supersede_still_drops_connection(tmp_path, monkeypatch):
    conv = Conversation("k1", lambda *_args: None, cwd=str(tmp_path), max_failovers=0)
    conn = _SlowCloseConn(close_delay=0.0)
    _stub_resume(conv, monkeypatch, conn, "model")
    entered, release = threading.Event(), threading.Event()

    def blocked_resume(*_args, **_kwargs):
        entered.set()
        release.wait(timeout=5.0)
        raise AcpRpcError(-32602, f"Unknown model ID: {MODEL}")

    monkeypatch.setattr(conv_mod, "resume_session", blocked_resume)
    handle = _resume_handle(conv)
    thread, result = _capture(lambda: conv._resume_or_replay(handle))
    try:
        assert entered.wait(2.0)
        with conv.lock:
            conv._retire("superseded")
        thread.join(2.0)
        assert not thread.is_alive()
        assert isinstance(result.get("error"), ProviderError)
        assert "superseded by a newer request" in str(result["error"])
        release.set()
        assert conn.close_finished.wait(2.0)
        assert conv.conn is None
    finally:
        release.set()
        conv.close()


def test_cancel_during_open_failure_close_keeps_priority(tmp_path, monkeypatch):
    conv = Conversation("k1", lambda *_args: None, cwd=str(tmp_path), max_failovers=0)
    conn = _SlowCloseConn(close_delay=0.5)
    _stub_open(conv, monkeypatch, conn, "model")
    token = threading.Event()
    started = time.monotonic()
    thread, result = _capture(lambda: conv.run([SYS, U1], [], MODEL, token))
    try:
        assert conn.close_started.wait(2.0)
        conv.cancel(token)
        thread.join(2.0)
        assert not thread.is_alive()
        assert isinstance(result.get("error"), CancelledByUser)
        assert time.monotonic() - started < 1.5
    finally:
        token.set()
        conv.close()


def test_supersede_during_resume_failure_close_keeps_priority(tmp_path, monkeypatch):
    conv = Conversation("k1", lambda *_args: None, cwd=str(tmp_path), max_failovers=0)
    conn = _SlowCloseConn(close_delay=0.5)
    _stub_resume(conv, monkeypatch, conn, "model")
    handle = _resume_handle(conv)
    started = time.monotonic()
    thread, result = _capture(lambda: conv._resume_or_replay(handle))
    try:
        assert conn.close_started.wait(2.0)
        with conv.lock:
            conv._retire("superseded")
        thread.join(2.0)
        assert not thread.is_alive()
        assert isinstance(result.get("error"), ProviderError)
        assert "superseded by a newer request" in str(result["error"])
        assert time.monotonic() - started < 1.5
    finally:
        handle["token"].set()
        conv.close()
