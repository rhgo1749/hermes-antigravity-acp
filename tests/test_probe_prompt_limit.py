"""Fake-ACP subprocess tests for scripts/probe_prompt_limit.py."""
from __future__ import annotations

import importlib.util
from pathlib import Path
import sys

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts/probe_prompt_limit.py"
_spec = importlib.util.spec_from_file_location("probe_prompt_limit_mod", SCRIPT)
assert _spec is not None and _spec.loader is not None
probe = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(probe)

FAKE_SERVER = r"""
import json
import os
import re
import sys

clip_at = int(os.environ.get("FAKE_CLIP_BYTES", "163840"))
saw_disable = os.environ.get("AGY_CLI_DISABLE_AUTO_UPDATE") == "true"

def send(obj):
    sys.stdout.write(json.dumps(obj) + "\n")
    sys.stdout.flush()

for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    msg = json.loads(line)
    mid = msg.get("id")
    method = msg.get("method")
    params = msg.get("params") or {}
    if method == "initialize":
        send({"jsonrpc": "2.0", "id": mid, "result": {"protocolVersion": 1}})
    elif method == "session/new":
        send({
            "jsonrpc": "2.0",
            "id": mid,
            "result": {
                "sessionId": "fake-sess-1",
                "configOptions": [{
                    "id": "model",
                    "category": "model",
                    "currentValue": "fake-model-a",
                    "options": [{"value": "fake-model-a"}],
                }],
            },
        })
    elif method in ("session/set_config_option", "session/set_model"):
        send({"jsonrpc": "2.0", "id": mid, "result": {}})
    elif method == "session/prompt":
        if not saw_disable:
            send({"jsonrpc": "2.0", "id": mid, "error": {"code": -32000, "message": "missing AGY_CLI_DISABLE_AUTO_UPDATE"}})
            continue
        if os.environ.get("FAKE_STDERR_FLOOD") == "1":
            sys.stderr.write("x" * (128 * 1024) + "\n")
            sys.stderr.flush()
        perm_note = ""
        if os.environ.get("FAKE_AGENT_REQUESTS") == "1":
            send({
                "jsonrpc": "2.0",
                "id": "srv-perm-1",
                "method": "session/request_permission",
                "params": {"sessionId": "fake-sess-1"},
            })
            perm_resp = json.loads(sys.stdin.readline())
            perm_ok = perm_resp.get("id") == "srv-perm-1" and perm_resp.get("result") == {
                "outcome": {"outcome": "cancelled"}
            }
            send({
                "jsonrpc": "2.0",
                "id": "srv-unk-2",
                "method": "custom/unsupported",
                "params": {},
            })
            unk_resp = json.loads(sys.stdin.readline())
            unk_ok = unk_resp.get("id") == "srv-unk-2" and (unk_resp.get("error") or {}).get("code") == -32601
            audit = os.environ.get("FAKE_AUDIT_FILE")
            if audit:
                with open(audit, "w", encoding="utf-8") as fh:
                    json.dump({"perm_ok": perm_ok, "unk_ok": unk_ok}, fh)
            perm_note = f" perm_ok={perm_ok} unk_ok={unk_ok}"
        text = params["prompt"][0]["text"]
        clipped = text.encode("utf-8")[:clip_at].decode("utf-8", "ignore")
        head = re.search(r"HEAD-[0-9A-F]+", clipped)
        tail = re.search(r"TAIL-[0-9A-F]+", clipped)
        reply = f"head={head.group(0) if head else 'MISS'} tail={tail.group(0) if tail else 'MISS'} env={saw_disable}{perm_note}"
        send({
            "jsonrpc": "2.0",
            "method": "session/update",
            "params": {
                "sessionId": "fake-sess-1",
                "update": {"sessionUpdate": "usage_update", "used": 100, "size": 1048576},
            },
        })
        send({
            "jsonrpc": "2.0",
            "method": "session/update",
            "params": {
                "sessionId": "fake-sess-1",
                "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": reply}},
            },
        })
        send({"jsonrpc": "2.0", "id": mid, "result": {"stopReason": "end_turn"}})
"""


def test_probe_detects_silent_tail_clip_and_binary_searches(tmp_path: Path, monkeypatch) -> None:
    server = tmp_path / "fake_acp.py"
    server.write_text(FAKE_SERVER, encoding="utf-8")
    monkeypatch.setenv("FAKE_CLIP_BYTES", str(160 * 1024))

    result = probe.measure_model(
        [sys.executable, str(server)],
        str(tmp_path),
        "fake-model-a",
        "ascii",
        min_bytes=128 * 1024,
        max_bytes=256 * 1024,
        precision_bytes=32 * 1024,
        timeout=15.0,
    )

    assert result["max_pass_bytes"] == 160 * 1024
    assert result["first_fail_bytes"] == 192 * 1024
    assert result["recommended_safe_bytes"] == int(160 * 1024 * 0.8)
    assert result["context_size"] == 1048576
    assert any(p["head_ok"] and not p["tail_ok"] and p["stop_reason"] == "end_turn" for p in result["probes"])


def test_probe_passes_disable_auto_update_and_handles_utf8(tmp_path: Path, monkeypatch) -> None:
    server = tmp_path / "fake_acp.py"
    server.write_text(FAKE_SERVER, encoding="utf-8")
    monkeypatch.setenv("FAKE_CLIP_BYTES", str(512 * 1024))

    outcome = probe._probe_size(
        [sys.executable, str(server)],
        str(tmp_path),
        "fake-model-a",
        128 * 1024,
        "utf8",
        15.0,
    )

    assert outcome["passed"] is True
    assert outcome["head_ok"] is True
    assert outcome["tail_ok"] is True
    assert outcome["actual_bytes"] == 128 * 1024
    assert outcome["actual_chars"] < outcome["actual_bytes"]


def test_probe_drains_large_stderr_and_answers_agent_requests(tmp_path: Path, monkeypatch) -> None:
    import json

    server = tmp_path / "fake_acp.py"
    server.write_text(FAKE_SERVER, encoding="utf-8")
    audit = tmp_path / "audit.json"
    monkeypatch.setenv("FAKE_CLIP_BYTES", str(512 * 1024))
    monkeypatch.setenv("FAKE_STDERR_FLOOD", "1")
    monkeypatch.setenv("FAKE_AGENT_REQUESTS", "1")
    monkeypatch.setenv("FAKE_AUDIT_FILE", str(audit))

    outcome = probe._probe_size(
        [sys.executable, str(server)],
        str(tmp_path),
        "fake-model-a",
        64 * 1024,
        "ascii",
        15.0,
    )

    assert outcome["passed"] is True
    assert json.loads(audit.read_text(encoding="utf-8")) == {"perm_ok": True, "unk_ok": True}


@pytest.mark.parametrize(
    ("min_b", "max_b", "prec_b"),
    [
        (0, 1024, 256),
        (-1, 1024, 256),
        (2048, 1024, 256),
        (1024, 2048, 0),
        (1024, 2048, -64),
    ],
)
def test_measure_model_rejects_invalid_byte_bounds(tmp_path: Path, min_b: int, max_b: int, prec_b: int) -> None:
    with pytest.raises(ValueError):
        probe.measure_model(
            [sys.executable, "-c", "pass"],
            str(tmp_path),
            "fake-model-a",
            "ascii",
            min_bytes=min_b,
            max_bytes=max_b,
            precision_bytes=prec_b,
            timeout=5.0,
        )


@pytest.mark.parametrize(
    "bad_args",
    [
        ["--models", "fake-model-a", "--min-bytes", "0"],
        ["--models", "fake-model-a", "--min-bytes", "2048", "--max-bytes", "1024"],
        ["--models", "fake-model-a", "--precision-bytes", "0"],
    ],
)
def test_main_rejects_invalid_byte_bounds(bad_args: list[str]) -> None:
    with pytest.raises(SystemExit) as exc:
        probe.main(bad_args)
    assert exc.value.code == 2


def test_main_uses_os_aware_shlex_split(tmp_path: Path, monkeypatch) -> None:
    seen: dict[str, object] = {}

    def fake_split(value: str, *, posix: bool = True) -> list[str]:
        seen["value"] = value
        seen["posix"] = posix
        return ["fake-acp", "acp"]

    monkeypatch.setattr(probe.shlex, "split", fake_split)
    monkeypatch.setattr(probe, "_cli_version", lambda _cmd: "fake-0.1")
    monkeypatch.setattr(
        probe,
        "measure_model",
        lambda *_a, **_k: {
            "model": "fake-model-a",
            "encoding": "ascii",
            "max_pass_bytes": 1024,
            "first_fail_bytes": None,
            "recommended_safe_bytes": 819,
            "context_size": None,
            "probes": [],
        },
    )
    monkeypatch.setattr(probe.os, "name", "nt")

    rc = probe.main(["--command", r"C:\tools\agy.exe acp", "--models", "fake-model-a", "--cwd", str(tmp_path), "--json"])
    assert rc == 0
    assert seen == {"value": r"C:\tools\agy.exe acp", "posix": False}
