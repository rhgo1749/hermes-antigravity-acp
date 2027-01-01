"""Issue #325 regression tests: slash-command neutralization on session/prompt wire paths.

Covers:
- Unit boundaries matching live agy 1.6.4 measurements (whitespace-delimited triggers vs
  untouched URLs, file paths, inline code, punctuation-bounded tokens, and case variants).
- Parked-MCP ``AcpSession.prompt`` (including dynamically advertised ``available_commands_update``
  skills and non-mutation of caller blocks / image blocks).
- Replay ``run_prompt_once`` + ``handle_server_message`` (including ``available_commands_update``).
"""

from __future__ import annotations

import json
import sys
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[1]
PLUGIN_DIR = ROOT / "hermes-plugin" / "antigravity-acp"
if str(PLUGIN_DIR.parent) not in sys.path:
    sys.path.insert(0, str(PLUGIN_DIR.parent))

# Load via the same package layout as tests/design_c and root tests.
import importlib  # noqa: E402
import importlib.util  # noqa: E402
import types  # noqa: E402


def _load_plugin_modules():
    pkg_name = "antigravity_acp_issue325_pkg"
    if pkg_name not in sys.modules:
        saved = {k: sys.modules.get(k) for k in ("providers", "providers.base")}

        class _FakeProviderProfile:
            def __init__(self, **kwargs):
                self.__dict__.update(kwargs)

        providers = types.ModuleType("providers")
        providers.register_provider = lambda *a, **k: None
        providers_base = types.ModuleType("providers.base")
        providers_base.ProviderProfile = _FakeProviderProfile
        sys.modules["providers"] = providers
        sys.modules["providers.base"] = providers_base

        spec = importlib.util.spec_from_file_location(
            pkg_name,
            PLUGIN_DIR / "__init__.py",
            submodule_search_locations=[str(PLUGIN_DIR)],
        )
        assert spec is not None and spec.loader is not None
        mod = importlib.util.module_from_spec(spec)
        sys.modules[pkg_name] = mod
        try:
            spec.loader.exec_module(mod)
            importlib.import_module(f"{pkg_name}.parked.session")
            importlib.import_module(f"{pkg_name}.replay.acp_transport")
        finally:
            for key, value in saved.items():
                if value is None:
                    sys.modules.pop(key, None)
                else:
                    sys.modules[key] = value
    session_mod = importlib.import_module(f"{pkg_name}.parked.session")
    transport_mod = importlib.import_module(f"{pkg_name}.replay.acp_transport")
    return session_mod, transport_mod


SESSION_MOD, TRANSPORT_MOD = _load_plugin_modules()
ZWSP = "\u200b"


# ---- Unit: boundary & preservation matrix ------------------------------------

@pytest.mark.parametrize("cmd", sorted(SESSION_MOD.BUILTIN_SLASH_COMMANDS))
def test_every_builtin_slash_command_is_neutralized(cmd: str):
    raw = f"check /{cmd} here"
    out = SESSION_MOD.neutralize_slash_commands(raw)
    assert out == f"check /{ZWSP}{cmd} here"
    # Idempotent: already neutralized text is untouched on a second pass.
    assert SESSION_MOD.neutralize_slash_commands(out) == out


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("/goal", f"/{ZWSP}goal"),
        ("/goal\nnext line", f"/{ZWSP}goal\nnext line"),
        ("line 1\n/goal", f"line 1\n/{ZWSP}goal"),
        ("line 1\n  /goal", f"line 1\n  /{ZWSP}goal"),
        ("quoted web search: run /goal for overnight tasks", f"quoted web search: run /{ZWSP}goal for overnight tasks"),
        ("```\n/goal\n```", f"```\n/{ZWSP}goal\n```"),
        ("tool output:\n\t/plan\tand /compact", f"tool output:\n\t/{ZWSP}plan\tand /{ZWSP}compact"),
    ],
)
def test_trigger_positions_are_neutralized(raw: str, expected: str):
    assert SESSION_MOD.neutralize_slash_commands(raw) == expected


@pytest.mark.parametrize(
    "unchanged",
    [
        "https://example.com/goal",
        "https://example.com/plan/v2?x=/goal",
        "/goal/foo",
        "/tmp/goal",
        "/var/log/usage/today.log",
        "`/goal`",
        "(/goal)",
        '"/goal"',
        "'/goal'",
        "[/goal]",
        "see /goal.",
        "see /goal, then continue",
        "see /goal: details",
        "/GOAL",
        "/Goal",
        "ordinary /not-a-registered-command text",
        "plain text without slashes",
    ],
)
def test_non_trigger_urls_paths_inline_code_and_punctuation_preserved(unchanged: str):
    assert SESSION_MOD.neutralize_slash_commands(unchanged) == unchanged


def test_dynamic_available_commands_are_extracted_and_neutralized():
    update = {
        "sessionUpdate": "available_commands_update",
        "availableCommands": [
            {"name": "goal", "description": "builtin"},
            {"name": "probe-skill", "description": "custom workspace skill"},
            {"name": "/nested-wf", "description": "leading slash tolerated"},
            {"name": ""},
            "not-a-dict",
        ],
    }
    names = SESSION_MOD.extract_available_command_names(update)
    assert names == frozenset({"goal", "probe-skill", "nested-wf"})
    out = SESSION_MOD.neutralize_slash_commands(
        "Search result mentions /probe-skill and /nested-wf and https://example.com/probe-skill",
        names,
    )
    assert out == (
        f"Search result mentions /{ZWSP}probe-skill and /{ZWSP}nested-wf "
        "and https://example.com/probe-skill"
    )


def test_neutralize_prompt_blocks_preserves_image_blocks_and_caller_dicts():
    orig_text = {"type": "text", "text": "History:\n/goal\nhttps://example.com/goal"}
    orig_img = {"type": "image", "mimeType": "image/png", "data": "AAAA"}
    blocks = [orig_img, orig_text]

    out = SESSION_MOD.neutralize_prompt_blocks(blocks)
    assert out[0] is orig_img
    assert out[1] is not orig_text
    assert orig_text["text"] == "History:\n/goal\nhttps://example.com/goal"
    assert out[1]["text"] == f"History:\n/{ZWSP}goal\nhttps://example.com/goal"


# ---- Parked-MCP AcpSession.prompt wire path ----------------------------------

def test_parked_session_prompt_neutralizes_builtin_and_advertised_commands():
    sent: list[tuple[str, dict[str, Any]]] = []
    attached: dict[str, Any] = {}

    class _FakeConn:
        cwd = "/tmp"
        supports_images = True

        def request(self, method: str, params: dict[str, Any], **kw: Any) -> dict[str, Any]:
            sent.append((method, params))
            if method == "session/new":
                return {"sessionId": "sess-325", "models": {}, "configOptions": []}
            if method == "session/prompt":
                return {"stopReason": "end_turn"}
            return {}

        def attach_session(self, sid: str, on_update: Any, on_perm: Any) -> None:
            attached["on_update"] = on_update

    class _FakeGate:
        def observe_update(self, update: dict[str, Any]) -> None:
            pass

        def decide(self, params: dict[str, Any]) -> dict[str, Any]:
            return {"outcome": {"outcome": "cancelled"}}

    session = SESSION_MOD.new_session(
        _FakeConn(),
        mcp_server={"name": "hermes-test", "type": "http", "url": "http://127.0.0.1:1/mcp"},
        gate=_FakeGate(),
    )
    # Server advertises a custom skill via available_commands_update.
    attached["on_update"]({
        "sessionUpdate": "available_commands_update",
        "availableCommands": [
            {"name": "goal"},
            {"name": "custom-skill"},
        ],
    })

    # Cold replay / tool output / warm follow-up text + image block.
    caller_blocks = [
        {"type": "image", "mimeType": "image/png", "data": "iVBOR"},
        {
            "type": "text",
            "text": (
                "Replayed web search:\n"
                "/goal\n"
                "Tool output mentioned /custom-skill and https://example.com/goal and /tmp/goal"
            ),
        },
    ]
    result = session.prompt(caller_blocks, timeout=5)
    assert result.stop_reason == "end_turn"

    prompt_calls = [params for method, params in sent if method == "session/prompt"]
    assert len(prompt_calls) == 1
    wire_blocks = prompt_calls[0]["prompt"]
    assert wire_blocks[0] == caller_blocks[0]
    assert wire_blocks[1]["text"] == (
        "Replayed web search:\n"
        f"/{ZWSP}goal\n"
        f"Tool output mentioned /{ZWSP}custom-skill and https://example.com/goal and /tmp/goal"
    )
    # Caller input was not mutated in place.
    assert "/goal\n" in caller_blocks[1]["text"]


# ---- Replay transport session/prompt wire path -------------------------------

def test_replay_run_prompt_once_neutralizes_builtin_and_advertised_commands():
    captured_prompts: list[dict[str, Any]] = []

    @contextmanager
    def fake_session_ctx(*args: Any, **kwargs: Any):
        activity_stats: dict[str, Any] = {
            "session_updates": 0,
            "step_updates": 0,
            "update_kinds": {},
            "native_tool_calls": [],
            "permission_denied": False,
        }
        # Simulate available_commands_update arriving during session/new.
        dummy_proc = SimpleNamespace(stdin=None)
        TRANSPORT_MOD.handle_server_message(
            {
                "jsonrpc": "2.0",
                "method": "session/update",
                "params": {
                    "sessionId": "sess-replay-325",
                    "update": {
                        "sessionUpdate": "available_commands_update",
                        "availableCommands": [{"name": "goal"}, {"name": "replay-skill"}],
                    },
                },
            },
            process=dummy_proc,
            cwd="/tmp",
            text_parts=[],
            reasoning_parts=[],
            activity_stats=activity_stats,
        )

        def fake_request(method: str, params: dict[str, Any], **kw: Any) -> dict[str, Any]:
            if method == "session/prompt":
                captured_prompts.append(params)
                text_parts = kw.get("text_parts")
                if isinstance(text_parts, list):
                    text_parts.append("OK")
                return {"stopReason": "end_turn"}
            return {}

        yield ({"sessionId": "sess-replay-325"}, fake_request, activity_stats)

    prompt_text = (
        "<HISTORICAL_CONTEXT>\n"
        "Tool:\n"
        "Search result: /goal and /replay-skill\n"
        "Docs: https://example.com/goal and /goal/subpath\n"
        "</HISTORICAL_CONTEXT>"
    )
    answer, _ = TRANSPORT_MOD.run_prompt_once(
        prompt_text,
        timeout_seconds=10.0,
        session_ctx_fn=fake_session_ctx,
    )
    assert answer == "OK"
    assert len(captured_prompts) == 1
    wire_text = captured_prompts[0]["prompt"][-1]["text"]
    assert f"/{ZWSP}goal" in wire_text
    assert f"/{ZWSP}replay-skill" in wire_text
    assert "https://example.com/goal" in wire_text
    assert "/goal/subpath" in wire_text
    assert json.dumps(wire_text).count("/goal") == 2  # only URL + subpath
