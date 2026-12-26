#!/usr/bin/env python3
"""Opt-in head+tail canary probe to measure ACP single-prompt UTF-8 byte limits.

Sends fresh ``session/new`` + ``session/prompt`` probes containing random HEAD
and TAIL markers to detect silent tail clipping (where a server returns
``stopReason: end_turn`` without raising an error). Never runs during normal
Hermes startup or model discovery.
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import os
from pathlib import Path
import queue
import secrets
import shlex
import subprocess
import threading
import time
from typing import Any

# Reuse the production #31 process-tree teardown contract.
_TEARDOWN = Path(__file__).resolve().parents[1] / "hermes-plugin/antigravity-acp/process_teardown.py"
_spec = importlib.util.spec_from_file_location("probe_prompt_limit_teardown", _TEARDOWN)
assert _spec is not None and _spec.loader is not None
_teardown = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_teardown)
terminate_process_tree = _teardown.terminate_process_tree


def _cli_version(command: str) -> str:
    try:
        proc = subprocess.run(
            [command, "--version"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
            stdin=subprocess.DEVNULL,
            env={**os.environ, "AGY_CLI_DISABLE_AUTO_UPDATE": "true"},
            check=False,
        )
        out = (proc.stdout or proc.stderr or "").strip().splitlines()
        return out[0] if out else "unknown"
    except Exception:
        return "unknown"


def _build_canary_prompt(target_bytes: int, encoding_mode: str) -> tuple[str, str, str]:
    head = f"HEAD-{secrets.token_hex(4).upper()}"
    tail = f"TAIL-{secrets.token_hex(4).upper()}"
    prefix = (
        "You are running a prompt-integrity probe.\n"
        f"Start marker: {head}\n"
        "Ignore the filler lines between markers.\n"
    )
    suffix = (
        f"\nEnd marker: {tail}\n"
        "Reply with exactly one line and nothing else: head=<start> tail=<end>\n"
    )
    overhead = len(prefix.encode("utf-8")) + len(suffix.encode("utf-8"))
    remaining = max(0, target_bytes - overhead)
    if encoding_mode == "utf8":
        unit = "漢"
        filler = unit * (remaining // 3) + ("." * (remaining % 3))
    else:
        line = "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcde\n"
        line_len = len(line.encode("utf-8"))
        filler = (line * (remaining // line_len)) + ("x" * (remaining % line_len))
    return prefix + filler + suffix, head, tail


class _AcpProbeSession:
    def __init__(self, command: list[str], cwd: str):
        self.proc = subprocess.Popen(
            command,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            cwd=cwd,
            start_new_session=os.name != "nt",
            # Issue #267: force-disable the unified CLI's in-place self-updater.
            env={**os.environ, "AGY_CLI_DISABLE_AUTO_UPDATE": "true"},
        )
        self._inbox: queue.Queue[dict[str, Any]] = queue.Queue()
        self._rid = 0
        threading.Thread(target=self._pump, daemon=True).start()

    def _pump(self) -> None:
        if self.proc.stdout is None:
            return
        for line in self.proc.stdout:
            line = line.strip()
            if not line:
                continue
            try:
                self._inbox.put(json.loads(line))
            except json.JSONDecodeError:
                continue

    def rpc(self, method: str, params: dict[str, Any], *, timeout: float) -> tuple[Any, str, int | None]:
        assert self.proc.stdin is not None
        self._rid += 1
        my_id = self._rid
        self.proc.stdin.write(json.dumps({"jsonrpc": "2.0", "id": my_id, "method": method, "params": params}) + "\n")
        self.proc.stdin.flush()
        deadline = time.monotonic() + timeout
        text_parts: list[str] = []
        context_size: int | None = None
        while time.monotonic() < deadline:
            if self.proc.poll() is not None and self._inbox.empty():
                raise RuntimeError(f"ACP process exited with code {self.proc.returncode}")
            try:
                msg = self._inbox.get(timeout=0.1)
            except queue.Empty:
                continue
            if msg.get("method") == "session/update":
                update = (msg.get("params") or {}).get("update") or {}
                su = update.get("sessionUpdate")
                if su == "agent_message_chunk":
                    content = update.get("content") or {}
                    if isinstance(content, dict) and content.get("text"):
                        text_parts.append(str(content["text"]))
                elif su == "usage_update":
                    size = update.get("size")
                    if type(size) is int and size > 0:
                        context_size = size
                continue
            if "method" in msg and msg.get("id") is not None:
                req_id = msg["id"]
                req_method = msg.get("method")
                if req_method == "session/request_permission":
                    reply = {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {"outcome": {"outcome": "cancelled"}},
                    }
                else:
                    reply = {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "error": {"code": -32601, "message": f"Method not found: {req_method}"},
                    }
                try:
                    self.proc.stdin.write(json.dumps(reply) + "\n")
                    self.proc.stdin.flush()
                except OSError:
                    pass
                continue
            if msg.get("id") != my_id:
                continue
            if "error" in msg:
                err = msg.get("error") or {}
                raise RuntimeError(str(err.get("message") if isinstance(err, dict) else err))
            return msg.get("result"), "".join(text_parts), context_size
        raise TimeoutError(f"timed out waiting for {method}")

    def close(self) -> None:
        if terminate_process_tree(self.proc) is not True:
            raise RuntimeError("ACP probe owned process-tree cleanup was not verified")


def _select_model(session: _AcpProbeSession, sess: dict[str, Any], sid: str, model: str, timeout: float) -> None:
    options = sess.get("configOptions") or []
    has_model_option = any(
        isinstance(o, dict) and o.get("id") == "model" and any(
            isinstance(opt, dict) and opt.get("value") == model for opt in (o.get("options") or [])
        )
        for o in options
    )
    if has_model_option:
        session.rpc(
            "session/set_config_option",
            {"sessionId": sid, "configId": "model", "value": model},
            timeout=timeout,
        )
    else:
        session.rpc("session/set_model", {"sessionId": sid, "modelId": model}, timeout=timeout)


def _probe_size(command: list[str], cwd: str, model: str, target_bytes: int,
                encoding_mode: str, timeout: float) -> dict[str, Any]:
    prompt, head, tail = _build_canary_prompt(target_bytes, encoding_mode)
    actual_bytes = len(prompt.encode("utf-8"))
    actual_chars = len(prompt)
    started = time.monotonic()
    session = _AcpProbeSession(command, cwd)
    try:
        session.rpc("initialize", {
            "protocolVersion": 1,
            "clientCapabilities": {
                "fs": {"readTextFile": False, "writeTextFile": False},
                "terminal": False,
            },
            "clientInfo": {"name": "acp-limit-probe", "title": "ACP Limit Probe", "version": "0.1.0"},
        }, timeout=min(timeout, 30.0))
        sess = session.rpc("session/new", {"cwd": cwd, "mcpServers": []}, timeout=min(timeout, 30.0))[0] or {}
        sid = str(sess.get("sessionId") or "").strip()
        if not sid:
            raise RuntimeError("missing sessionId")
        _select_model(session, sess, sid, model, min(timeout, 30.0))
        result, reply, context_size = session.rpc(
            "session/prompt",
            {"sessionId": sid, "prompt": [{"type": "text", "text": prompt}]},
            timeout=timeout,
        )
        head_ok = head in reply
        tail_ok = tail in reply
        return {
            "target_bytes": target_bytes,
            "actual_bytes": actual_bytes,
            "actual_chars": actual_chars,
            "passed": head_ok and tail_ok,
            "head_ok": head_ok,
            "tail_ok": tail_ok,
            "stop_reason": (result or {}).get("stopReason") if isinstance(result, dict) else None,
            "context_size": context_size,
            "elapsed_s": round(time.monotonic() - started, 2),
        }
    except Exception as exc:
        return {
            "target_bytes": target_bytes,
            "actual_bytes": actual_bytes,
            "actual_chars": actual_chars,
            "passed": False,
            "head_ok": False,
            "tail_ok": False,
            "error": str(exc),
            "elapsed_s": round(time.monotonic() - started, 2),
        }
    finally:
        session.close()


def measure_model(command: list[str], cwd: str, model: str, encoding_mode: str,
                  *, min_bytes: int, max_bytes: int, precision_bytes: int, timeout: float) -> dict[str, Any]:
    if min_bytes <= 0:
        raise ValueError("min_bytes must be > 0")
    if max_bytes < min_bytes:
        raise ValueError("max_bytes must be >= min_bytes")
    if precision_bytes <= 0:
        raise ValueError("precision_bytes must be > 0")
    probes: list[dict[str, Any]] = []
    max_pass: int | None = None
    first_fail: int | None = None

    size = min_bytes
    while size <= max_bytes:
        outcome = _probe_size(command, cwd, model, size, encoding_mode, timeout)
        probes.append(outcome)
        if outcome["passed"]:
            max_pass = size
            if size == max_bytes:
                break
            size = min(size * 2, max_bytes)
        else:
            first_fail = size
            break

    if max_pass is not None and first_fail is not None:
        lo, hi = max_pass, first_fail
        while (hi - lo) > precision_bytes:
            mid = ((lo + hi) // 2 // precision_bytes) * precision_bytes
            if mid <= lo or mid >= hi:
                break
            outcome = _probe_size(command, cwd, model, mid, encoding_mode, timeout)
            probes.append(outcome)
            if outcome["passed"]:
                lo = mid
                max_pass = mid
            else:
                hi = mid
                first_fail = mid

    context_size = next((p.get("context_size") for p in probes if p.get("context_size")), None)
    return {
        "model": model,
        "encoding": encoding_mode,
        "max_pass_bytes": max_pass,
        "first_fail_bytes": first_fail,
        "recommended_safe_bytes": int(max_pass * 0.8) if max_pass is not None else None,
        "context_size": context_size,
        "probes": probes,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Measure ACP single-prompt UTF-8 byte ceiling via head+tail canaries.")
    parser.add_argument("--command", default="", help="ACP server command (defaults to HERMES_ANTIGRAVITY_ACP_COMMAND or agy acp).")
    parser.add_argument("--models", required=True, help="Comma-separated advertised model IDs to probe.")
    parser.add_argument("--encoding", choices=("ascii", "utf8", "both"), default="ascii")
    parser.add_argument("--min-bytes", type=int, default=128 * 1024)
    parser.add_argument("--max-bytes", type=int, default=1024 * 1024)
    parser.add_argument("--precision-bytes", type=int, default=64 * 1024)
    parser.add_argument("--timeout", type=float, default=90.0)
    parser.add_argument("--cwd", default=os.getcwd())
    parser.add_argument("--json", action="store_true", help="Emit full JSON report.")
    args = parser.parse_args(argv)

    if args.min_bytes <= 0:
        parser.error("--min-bytes must be > 0")
    if args.max_bytes < args.min_bytes:
        parser.error("--max-bytes must be >= --min-bytes")
    if args.precision_bytes <= 0:
        parser.error("--precision-bytes must be > 0")

    raw_cmd = args.command.strip() or os.getenv("HERMES_ANTIGRAVITY_ACP_COMMAND", "").strip() or "agy acp"
    command = shlex.split(raw_cmd, posix=os.name != "nt")
    if not command:
        parser.error("--command must not be empty")
    models = [m.strip() for m in args.models.split(",") if m.strip()]
    encodings = ("ascii", "utf8") if args.encoding == "both" else (args.encoding,)

    report: dict[str, Any] = {
        "cli_version": _cli_version(command[0]),
        "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "results": [],
    }
    for model in models:
        for enc in encodings:
            result = measure_model(
                command,
                args.cwd,
                model,
                enc,
                min_bytes=args.min_bytes,
                max_bytes=args.max_bytes,
                precision_bytes=args.precision_bytes,
                timeout=args.timeout,
            )
            report["results"].append(result)
            if not args.json:
                print(
                    f"{model} [{enc}]: max_pass={result['max_pass_bytes']} "
                    f"first_fail={result['first_fail_bytes']} "
                    f"safe_80pct={result['recommended_safe_bytes']} "
                    f"context_size={result['context_size']}"
                )

    if args.json:
        print(json.dumps(report, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
