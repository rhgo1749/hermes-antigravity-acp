import threading
from collections import Counter

from antigravity_acp_mcp.parked_mcp import ParkedMcpServer, signature_key
from antigravity_acp_mcp.permission import (
    _MAX_TRACKED_SIG_KEYS,
    PermissionGate,
    _bounded_equal,
    _extract_sig_keys,
)

SERVER = "hermes-deadbeef"
CANCELLED = {"outcome": {"outcome": "cancelled"}}


def meta(server=SERVER, tool="terminal", is_mcp=True):
    return {"is_mcp_tool_call": is_mcp, "mcp": {"server": server, "tool": tool}}


def request(tool_meta, kinds=("allow_always", "allow_once", "reject_once"), title="terminal",
            call_id="t1", raw_input=None):
    tool_call = {"toolCallId": call_id, "title": title, "_meta": tool_meta}
    if raw_input is not None:
        tool_call["rawInput"] = raw_input
    return {
        "toolCall": tool_call,
        "options": [{"optionId": f"opt-{k}", "name": k, "kind": k} for k in kinds],
    }


def selected(option_id):
    return {"outcome": {"outcome": "selected", "optionId": option_id}}


def gate(**kw):
    return PermissionGate(SERVER, {"terminal", "read_file"}, **kw)


def test_allows_our_mcp_call_with_allow_once_only():
    assert gate().decide(request(meta())) == selected("opt-allow_once")


def test_title_only_match_is_rejected():
    assert gate().decide(request(None, title=f"{SERVER}: terminal")) == selected("opt-reject_once")
    assert gate().decide(request({"mcp": {"server": SERVER, "tool": "terminal"}})) == selected("opt-reject_once")
    assert gate().decide(request(meta(is_mcp="true"))) == selected("opt-reject_once")


def test_foreign_server_and_unknown_tool_are_rejected():
    assert gate().decide(request(meta(server="hermes-00000000"))) == selected("opt-reject_once")
    assert gate().decide(request(meta(tool="run_command"))) == selected("opt-reject_once")


def test_never_picks_allow_always():
    assert gate().decide(request(meta(), kinds=("allow_always", "reject_once"))) == selected("opt-reject_once")
    assert gate().decide(request(meta(), kinds=("allow_always",))) == CANCELLED
    assert gate().decide(request(meta(server="x"), kinds=("allow_always", "allow_once"))) == CANCELLED


def test_tripwire_fires_only_when_a_foreign_call_actually_runs():
    seen = []
    g = gate(on_foreign_tool_call=seen.append)
    g.observe_update({"sessionUpdate": "tool_call", "toolCallId": "mine", "status": "in_progress", "_meta": meta()})
    g.observe_update({"sessionUpdate": "tool_call_update", "toolCallId": "mine", "status": "completed"})
    g.observe_update({"sessionUpdate": "agent_message_chunk"})
    assert seen == []
    # a disabled native tool the model only tries: pending -> failed, never runs (live 2026-11-23)
    g.observe_update({"sessionUpdate": "tool_call", "toolCallId": "n0", "status": "pending", "title": "write_to_file"})
    g.observe_update({"sessionUpdate": "tool_call_update", "toolCallId": "n0", "status": "failed"})
    assert seen == []
    native = {"sessionUpdate": "tool_call", "toolCallId": "n1", "status": "in_progress", "title": "view_file"}
    g.observe_update(native)
    g.observe_update({"sessionUpdate": "tool_call_update", "toolCallId": "n2", "status": "completed",
                      "_meta": meta(server="other")})
    assert seen[0] == native and len(seen) == 2


def test_permission_request_registers_the_call_as_ours():
    seen = []
    g = gate(on_foreign_tool_call=seen.append)
    g.decide(request(meta()))
    g.observe_update({"sessionUpdate": "tool_call", "toolCallId": "t1", "status": "in_progress"})
    assert seen == []


def test_our_tool_completed_callback_on_followup_and_single_frame():
    completed, foreign = [], []
    g = gate(on_foreign_tool_call=foreign.append,
             on_our_tool_completed=lambda tool, sigs: completed.append((tool, sigs)))
    # 1) _our_meta on tool_call, followed by tool_call_update(completed) without _meta.
    g.observe_update({"sessionUpdate": "tool_call", "toolCallId": "c1", "status": "in_progress",
                      "_meta": meta(tool="terminal")})
    assert completed == []
    g.observe_update({"sessionUpdate": "tool_call_update", "toolCallId": "c1", "status": "completed"})
    assert completed == [("terminal", ())] and foreign == []

    # 2) Registered via decide() then completed via tool_call_update without _meta.
    g.decide(request(meta(tool="read_file")))
    g.observe_update({"sessionUpdate": "tool_call_update", "toolCallId": "t1", "status": "completed"})
    assert completed == [("terminal", ()), ("read_file", ())] and foreign == []

    # 3) Single-frame _our_meta + completed.
    g.observe_update({"sessionUpdate": "tool_call", "toolCallId": "s1", "status": "completed",
                      "_meta": meta(tool="read_file")})
    assert completed == [("terminal", ()), ("read_file", ()), ("read_file", ())] and foreign == []


def test_duplicate_completed_is_idempotent_and_failed_does_not_fire():
    completed, foreign = [], []
    g = gate(on_foreign_tool_call=foreign.append,
             on_our_tool_completed=lambda tool, sigs: completed.append((tool, sigs)))
    g.observe_update({"sessionUpdate": "tool_call", "toolCallId": "c1", "status": "in_progress", "_meta": meta()})
    g.observe_update({"sessionUpdate": "tool_call_update", "toolCallId": "c1", "status": "completed"})
    g.observe_update({"sessionUpdate": "tool_call_update", "toolCallId": "c1", "status": "completed"})
    g.observe_update({"sessionUpdate": "tool_call_update", "toolCallId": "c1", "status": "completed", "_meta": meta()})
    assert completed == [("terminal", ())] and foreign == []

    # status="failed" never fires on_our_tool_completed.
    g.observe_update({"sessionUpdate": "tool_call", "toolCallId": "f1", "status": "in_progress", "_meta": meta()})
    g.observe_update({"sessionUpdate": "tool_call_update", "toolCallId": "f1", "status": "failed"})
    assert completed == [("terminal", ())] and foreign == []


def test_empty_call_id_does_not_disable_h1_or_fire_completion():
    completed, foreign = [], []
    g = gate(on_foreign_tool_call=foreign.append,
             on_our_tool_completed=lambda tool, sigs: completed.append((tool, sigs)))
    # Empty/missing toolCallId with our _meta must not register "" in _ours or fire completion (SEC-M3-6).
    g.decide({
        "toolCall": {"toolCallId": "", "title": "terminal", "_meta": meta()},
        "options": [{"optionId": "opt-allow_once", "name": "allow_once", "kind": "allow_once"}],
    })
    g.observe_update({"sessionUpdate": "tool_call", "toolCallId": "", "status": "completed", "_meta": meta()})
    g.observe_update({"sessionUpdate": "tool_call", "status": "completed", "_meta": meta()})
    assert completed == [] and foreign == []

    # Foreign tool with empty/missing toolCallId still trips H1.
    f1 = {"sessionUpdate": "tool_call", "toolCallId": "", "status": "in_progress", "title": "view_file"}
    f2 = {"sessionUpdate": "tool_call_update", "status": "completed", "title": "run_command"}
    g.observe_update(f1)
    g.observe_update(f2)
    assert foreign == [f1, f2] and completed == []


def test_concurrent_decide_and_observe_update_thread_safety():
    completed, foreign = [], []
    cb_lock = threading.Lock()

    def on_done(tool_name, sig_keys):
        with cb_lock:
            completed.append((tool_name, sig_keys))

    g = gate(on_foreign_tool_call=foreign.append, on_our_tool_completed=on_done)
    n_ids = 120
    barrier = threading.Barrier(4)
    errors = []

    def worker(offset, tool_name):
        try:
            barrier.wait(5)
            for i in range(n_ids):
                cid = f"cid-{offset}-{i}"
                args = {"offset": offset, "i": i}
                raw_input = {"arguments": args, **args}
                g.decide({
                    "toolCall": {"toolCallId": cid, "title": tool_name, "_meta": meta(tool=tool_name),
                                 "rawInput": raw_input},
                    "options": [{"optionId": "opt-allow_once", "name": "allow_once", "kind": "allow_once"}],
                })
                g.observe_update({"sessionUpdate": "tool_call", "toolCallId": cid, "status": "in_progress",
                                  "_meta": meta(tool=tool_name), "rawInput": raw_input})
                g.observe_update({"sessionUpdate": "tool_call_update", "toolCallId": cid, "status": "completed"})
                g.observe_update({"sessionUpdate": "tool_call_update", "toolCallId": cid, "status": "completed"})
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [
        threading.Thread(target=worker, args=(0, "terminal")),
        threading.Thread(target=worker, args=(1, "read_file")),
        threading.Thread(target=worker, args=(2, "terminal")),
        threading.Thread(target=worker, args=(3, "read_file")),
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join(10)
    assert errors == []
    assert foreign == []
    assert Counter(t for t, _ in completed) == {"terminal": 2 * n_ids, "read_file": 2 * n_ids}
    assert all(len(sigs) == 2 for _, sigs in completed)
    assert g._our_sig_keys == {}


def test_bounded_equal_bool_int_depth_nodes_and_cycles():
    assert _bounded_equal({"a": [1, True, None]}, {"a": [1, True, None]}) is True
    assert _bounded_equal(True, 1) is False
    assert _bounded_equal(False, 0) is False
    assert _bounded_equal({"x": True}, {"x": 1}) is False
    assert _bounded_equal([0], [False]) is False

    # Depth bound (iterative, never raises RecursionError).
    deep_a: dict = {}
    deep_b: dict = {}
    cur_a, cur_b = deep_a, deep_b
    for _ in range(70):
        cur_a["n"] = {}
        cur_b["n"] = {}
        cur_a, cur_b = cur_a["n"], cur_b["n"]
    assert _bounded_equal(deep_a, deep_b) is False

    # Node budget bound.
    wide_a = list(range(100))
    wide_b = list(range(100))
    assert _bounded_equal(wide_a, wide_b, max_nodes=50) is False
    assert _bounded_equal(wide_a, wide_b, max_nodes=101) is True

    # Cyclic structure terminates via depth bound without RecursionError.
    cyc_a: dict = {}
    cyc_a["self"] = cyc_a
    cyc_b: dict = {}
    cyc_b["self"] = cyc_b
    assert _bounded_equal(cyc_a, cyc_b) is False
    assert _bounded_equal(cyc_a, cyc_a) is False


def test_sec_m3c_4_extract_sig_keys_shapes_and_unwrapped_isolation():
    # Empty or non-dict rawInput yields ().
    assert _extract_sig_keys("terminal", {}) == ()
    assert _extract_sig_keys("terminal", None) == ()
    assert _extract_sig_keys("terminal", ["a"]) == ()
    assert _extract_sig_keys("terminal", "raw") == ()

    # {"arguments": {}} and {"arguments": None} both include sig(tool, {}) first.
    sig_empty = signature_key("terminal", {})
    assert sig_empty is not None
    assert _extract_sig_keys("terminal", {"arguments": {}}) == (
        sig_empty,
        signature_key("terminal", {"arguments": {}}),
    )
    assert _extract_sig_keys("terminal", {"arguments": None}) == (
        sig_empty,
        signature_key("terminal", {"arguments": None}),
    )

    # agy 1.5.2 wrapped + flattened shape.
    wrapped = {"arguments": {"tag": "alpha"}, "tag": "alpha"}
    assert _extract_sig_keys("terminal", wrapped) == (
        signature_key("terminal", {"tag": "alpha"}),
        signature_key("terminal", wrapped),
    )

    # Tool args legitimately containing an "arguments" key match wrapper branch.
    nested_args_flat = {"arguments": {"arguments": "foo", "k": 1}, "k": 1}
    assert _extract_sig_keys("terminal", nested_args_flat) == (
        signature_key("terminal", {"arguments": "foo", "k": 1}),
        signature_key("terminal", nested_args_flat),
    )
    nested_args_only = {"arguments": {"arguments": "foo"}}
    assert _extract_sig_keys("terminal", nested_args_only) == (
        signature_key("terminal", {"arguments": "foo"}),
        signature_key("terminal", nested_args_only),
    )

    # Unwrapped {"cmd": "noop", "arguments": {"cmd": "deploy"}} must NOT extract {"cmd": "deploy"}.
    unwrapped = {"cmd": "noop", "arguments": {"cmd": "deploy"}}
    sig_deploy = signature_key("terminal", {"cmd": "deploy"})
    sigs = _extract_sig_keys("terminal", unwrapped)
    assert sigs == (signature_key("terminal", unwrapped),)
    assert sig_deploy not in sigs

    # Unrelated extra key or bool/int mismatch also stay unwrapped.
    extra = {"arguments": {"cmd": "deploy"}, "extra": 1}
    assert _extract_sig_keys("terminal", extra) == (signature_key("terminal", extra),)
    bool_int_mismatch = {"arguments": {"flag": True}, "flag": 1}
    assert _extract_sig_keys("terminal", bool_int_mismatch) == (
        signature_key("terminal", bool_int_mismatch),
    )

    # End-to-end with ParkedMcpServer: unwrapped call never evicts {"cmd": "deploy"}.
    server = ParkedMcpServer([{"name": "terminal"}], lambda _c: None)
    assert sig_deploy is not None
    from antigravity_acp_mcp.parked_mcp import _CompletedCall
    server._completed[sig_deploy] = _CompletedCall(
        name="terminal", text="ok", is_error=False, images=[], seq=1, size_bytes=2, delivery_ok=True
    )
    server._completed_bytes = 2
    assert server.mark_completed("terminal", sigs) is False
    assert sig_deploy in server._completed


def test_sec_m3c_2_adversarial_raw_input_never_blocks_decide_or_raises():
    completed = []
    g = gate(on_our_tool_completed=lambda tool, sigs: completed.append((tool, sigs)))

    deep: dict = {}
    cur = deep
    for _ in range(1200):
        cur["d"] = {}
        cur = cur["d"]
    cyclic: dict = {}
    cyclic["self"] = cyclic

    adversarial_cases = [
        ("oversized", {"blob": "a" * (16 * 1024 * 1024 + 64)}),
        ("deep", deep),
        ("cyclic", cyclic),
        ("surrogate", {"bad": "\ud800"}),
        ("non_json", {"obj": object()}),
    ]
    for cid, bad_input in adversarial_cases:
        assert g.decide(request(meta(), call_id=cid, raw_input=bad_input)) == selected("opt-allow_once")
        g.observe_update({
            "sessionUpdate": "tool_call", "toolCallId": cid, "status": "in_progress",
            "_meta": meta(), "rawInput": bad_input,
        })
        g.observe_update({
            "sessionUpdate": "tool_call_update", "toolCallId": cid, "status": "completed",
            "rawInput": bad_input,
        })

    assert completed == [("terminal", ()) for _ in adversarial_cases]
    assert g._our_sig_keys == {}


def test_sec_m3c_2_foreign_calls_never_hash_raw_input(monkeypatch):
    from antigravity_acp_mcp import permission as perm_mod

    def fail_if_called(*_a, **_kw):
        raise AssertionError("_extract_sig_keys must not run for foreign calls")

    monkeypatch.setattr(perm_mod, "_extract_sig_keys", fail_if_called)
    foreign = []
    g = gate(on_foreign_tool_call=foreign.append)
    assert g.decide(request(meta(server="other"), call_id="f1", raw_input={"k": "v"})) == selected("opt-reject_once")
    g.observe_update({"sessionUpdate": "tool_call", "toolCallId": "f2", "status": "in_progress",
                      "rawInput": {"k": "v"}})
    g.observe_update({"sessionUpdate": "tool_call_update", "toolCallId": "f2", "status": "completed",
                      "rawInput": {"k": "v"}})
    assert len(foreign) == 2


def test_sec_m3c_5_sig_keys_lifecycle_precedence_tool_change_and_cap():
    completed, foreign = [], []
    g = gate(on_foreign_tool_call=foreign.append,
             on_our_tool_completed=lambda tool, sigs: completed.append((tool, sigs)))

    # 1) pending partial -> decide full -> completed empty keeps decide's sig_keys.
    partial = {"arguments": {"k": "partial"}, "k": "partial"}
    full = {"arguments": {"k": "full"}, "k": "full"}
    expected_full = _extract_sig_keys("terminal", full)
    g.observe_update({"sessionUpdate": "tool_call", "toolCallId": "p1", "status": "pending",
                      "_meta": meta(tool="terminal"), "rawInput": partial})
    assert g.decide(request(meta(tool="terminal"), call_id="p1", raw_input=full)) == selected("opt-allow_once")
    g.observe_update({"sessionUpdate": "tool_call_update", "toolCallId": "p1", "status": "completed",
                      "rawInput": {}})
    assert completed[-1] == ("terminal", expected_full)
    assert "p1" not in g._our_sig_keys

    # 2) pending partial -> decide full -> completed with different rawInput STILL keeps decide's sig_keys.
    g.observe_update({"sessionUpdate": "tool_call", "toolCallId": "p2", "status": "pending",
                      "_meta": meta(tool="terminal"), "rawInput": partial})
    g.decide(request(meta(tool="terminal"), call_id="p2", raw_input=full))
    g.observe_update({"sessionUpdate": "tool_call_update", "toolCallId": "p2", "status": "completed",
                      "rawInput": {"arguments": {"k": "different"}, "k": "different"}})
    assert completed[-1] == ("terminal", expected_full)
    assert "p2" not in g._our_sig_keys

    # 3) _meta-less update rawInput populates sig_keys after decide() without rawInput.
    g.decide(request(meta(tool="read_file"), call_id="m1"))
    meta_less_input = {"arguments": {"path": "a.py"}, "path": "a.py"}
    g.observe_update({"sessionUpdate": "tool_call_update", "toolCallId": "m1", "status": "in_progress",
                      "rawInput": meta_less_input})
    g.observe_update({"sessionUpdate": "tool_call_update", "toolCallId": "m1", "status": "completed"})
    assert completed[-1] == ("read_file", _extract_sig_keys("read_file", meta_less_input))

    # 4) tool_name change without rawInput clears stale sig_keys.
    g.observe_update({"sessionUpdate": "tool_call", "toolCallId": "tc1", "status": "pending",
                      "_meta": meta(tool="terminal"), "rawInput": full})
    assert "tc1" in g._our_sig_keys
    g.observe_update({"sessionUpdate": "tool_call_update", "toolCallId": "tc1", "status": "completed",
                      "_meta": meta(tool="read_file")})
    assert completed[-1] == ("read_file", ())
    assert "tc1" not in g._our_sig_keys

    # 5) Late decide/observe_update for already-completed call_id never re-inserts into _our_sig_keys.
    g.decide(request(meta(tool="terminal"), call_id="p1", raw_input=full))
    g.observe_update({"sessionUpdate": "tool_call_update", "toolCallId": "p1", "status": "in_progress",
                      "_meta": meta(tool="terminal"), "rawInput": full})
    assert "p1" not in g._our_sig_keys
    assert g._our_sig_keys == {}

    # 6) Cap <= 1024 under 1,500+ uncompleted pending frames without touching _ours.
    for i in range(1500):
        g.observe_update({"sessionUpdate": "tool_call", "toolCallId": f"pend-{i}", "status": "pending",
                          "_meta": meta(tool="terminal"), "rawInput": {"i": i}})
    assert len(g._our_sig_keys) <= _MAX_TRACKED_SIG_KEYS
    assert len(g._our_sig_keys) == _MAX_TRACKED_SIG_KEYS
    assert "pend-0" not in g._our_sig_keys and "pend-1499" in g._our_sig_keys
    # Oldest call_id is still in _ours -> completing it fires our callback with (), NOT foreign tripwire!
    g.observe_update({"sessionUpdate": "tool_call_update", "toolCallId": "pend-0", "status": "completed"})
    assert completed[-1] == ("terminal", ())
    assert foreign == []


# --- unified CLI 1.5.29 meta-less permission frames (live-measured shapes) ---
#
# The opt-in unified CLI runtime sends session/request_permission toolCalls with no _meta at
# all. Frames below mirror the exact captured canary shapes (args mirrored in rawInput):
# lazy call_mcp_tool envelope and eager mcp_<server>_<tool> synthetic names.


def lazy_request(server=SERVER, tool="terminal", arguments=None, call_id="t-cli",
                 kinds=("allow_once", "reject_once"), name="call_mcp_tool"):
    envelope = {"Arguments": {} if arguments is None else arguments,
                "ServerName": server, "ToolName": tool}
    return {
        "toolCall": {
            "sessionUpdate": "tool_call", "toolCallId": call_id, "name": name,
            "args": dict(envelope), "status": "pending", "kind": "execute",
            "title": f"MCP Tool {tool}", "rawInput": dict(envelope),
        },
        "options": [{"optionId": f"opt-{k}", "name": k, "kind": k} for k in kinds],
    }


def flat_request(name, arguments=None, call_id="t-cli", kind="other",
                 kinds=("allow_once", "reject_once")):
    args = {} if arguments is None else arguments
    return {
        "toolCall": {
            "sessionUpdate": "tool_call", "toolCallId": call_id, "name": name,
            "args": dict(args), "status": "pending", "kind": kind,
            "title": f"Run {name}", "rawInput": dict(args),
        },
        "options": [{"optionId": f"opt-{k}", "name": k, "kind": k} for k in kinds],
    }


def eager_request(tool="terminal", arguments=None, call_id="t-cli", server=SERVER,
                  kinds=("allow_once", "reject_once")):
    return flat_request(f"mcp_{server}_{tool}", arguments, call_id=call_id, kinds=kinds)


def test_cli_1529_lazy_envelope_allows_declared_pair():
    assert gate().decide(lazy_request()) == selected("opt-allow_once")
    assert gate().decide(lazy_request(tool="read_file", arguments={"path": "a.py"})) == selected("opt-allow_once")


def test_cli_1529_lazy_foreign_server_and_undeclared_tool_rejected():
    deny = selected("opt-reject_once")
    assert gate().decide(lazy_request(server="hermes-00000000")) == deny
    assert gate().decide(lazy_request(tool="run_command")) == deny
    assert gate().decide(lazy_request(tool="write_file")) == deny


def test_cli_1529_lazy_malformed_envelope_rejected():
    deny = selected("opt-reject_once")
    # missing envelope keys
    assert gate().decide(flat_request("call_mcp_tool", {"ServerName": SERVER, "Arguments": {}})) == deny
    assert gate().decide(flat_request("call_mcp_tool", {"ToolName": "terminal", "Arguments": {}})) == deny
    # wrong types and empty strings
    assert gate().decide(lazy_request(server=123)) == deny
    assert gate().decide(lazy_request(tool="")) == deny
    assert gate().decide(flat_request("call_mcp_tool", {"ServerName": 5, "ToolName": "terminal"})) == deny
    assert gate().decide(flat_request("call_mcp_tool",
                                      {"ServerName": SERVER, "ToolName": "", "Arguments": {}})) == deny
    # no dict envelope at all
    base = lazy_request()
    base["toolCall"]["rawInput"] = "envelope"
    base["toolCall"]["args"] = None
    assert gate().decide(base) == deny


def test_cli_1529_lazy_split_brain_envelope_rejected():
    # rawInput and args disagreeing is treated as manipulation (live frames carry identical copies).
    deny = selected("opt-reject_once")
    base = lazy_request(arguments={"text": "x"})
    base["toolCall"]["args"] = {"Arguments": {"text": "y"}, "ServerName": SERVER, "ToolName": "terminal"}
    assert gate().decide(base) == deny


def test_cli_1529_eager_synthetic_name_allows_declared_pair():
    assert gate().decide(eager_request(tool="terminal", arguments={"q": 1})) == selected("opt-allow_once")
    assert gate().decide(eager_request(tool="read_file")) == selected("opt-allow_once")


def test_cli_1529_eager_unknown_names_rejected():
    deny = selected("opt-reject_once")
    assert gate().decide(eager_request(server="hermes-00000000")) == deny       # foreign server prefix
    assert gate().decide(eager_request(tool="run_command")) == deny             # undeclared suffix
    assert gate().decide(flat_request("mcp_hermes-deadbeef_")) == deny          # empty suffix
    assert gate().decide(flat_request("mcp_hermes-deadbee_f_terminal")) == deny  # truncated near-miss server
    assert gate().decide(flat_request("hermes-deadbeef_terminal")) == deny      # prefix stripped entirely
    assert gate().decide(flat_request("terminal")) == deny                      # bare declared name, no shape


def test_cli_1529_native_tools_never_allowed_even_with_declared_suffix():
    # #81 zero-escape invariant: native file/shell tools keep failing closed regardless of names.
    deny = selected("opt-reject_once")
    for name in ("write_file", "read_file", "run_command", "edit", "execute", "view_file"):
        assert gate().decide(flat_request(name, {"path": "/tmp/x"}, kind="edit")) == deny


def test_cli_1529_lazy_sig_identity_matches_parked_http_call():
    # decide() registers the underlying identity (ToolName + Arguments) so that completion
    # correlation matches the tools/call signature the vendor later delivers to the bridge.
    completed = []
    g = gate(on_our_tool_completed=lambda tool, sigs: completed.append((tool, sigs)))
    arguments = {"text": "lazy-bridge-check"}
    assert g.decide(lazy_request(tool="terminal", arguments=arguments)) == selected("opt-allow_once")
    expected_sigs = _extract_sig_keys("terminal", arguments)
    # meta-less tool_call update for the registered call: envelope rawInput is unwrapped.
    g.observe_update({"sessionUpdate": "tool_call", "toolCallId": "t-cli", "status": "in_progress",
                      "rawInput": {"Arguments": arguments, "ServerName": SERVER, "ToolName": "terminal"}})
    assert completed == []
    g.observe_update({"sessionUpdate": "tool_call_update", "toolCallId": "t-cli", "status": "completed"})
    assert completed == [("terminal", expected_sigs)]
    # End-to-end: the extracted signature matches what the bridge parks for the same call — a
    # completed entry seeded under that identity is evicted by mark_completed (Layer 1).
    from antigravity_acp_mcp.parked_mcp import _CompletedCall
    server = ParkedMcpServer([{"name": "terminal"}], lambda _c: None)
    sig = expected_sigs[0] if expected_sigs else signature_key("terminal", arguments)
    assert sig is not None
    server._completed[sig] = _CompletedCall(
        name="terminal", text="ok", is_error=False, images=[], seq=1, size_bytes=2, delivery_ok=True
    )
    server._completed_bytes = 2
    assert server.mark_completed("terminal", expected_sigs) is True
    assert sig not in server._completed


def test_cli_1529_eager_sig_identity_and_meta_path_untouched():
    completed = []
    g = gate(on_our_tool_completed=lambda tool, sigs: completed.append((tool, sigs)))
    arguments = {"q": 1}
    assert g.decide(eager_request(tool="terminal", arguments=arguments)) == selected("opt-allow_once")
    expected_sigs = _extract_sig_keys("terminal", arguments)
    g.observe_update({"sessionUpdate": "tool_call_update", "toolCallId": "t-cli", "status": "completed"})
    assert completed == [("terminal", expected_sigs)]
    # The 1.5.2 meta path keeps its wrapper-shape dual candidates (regression guard).
    g2 = gate(on_our_tool_completed=lambda tool, sigs: completed.append((tool, sigs)))
    wrapped = {"arguments": {"k": "v"}, "k": "v"}
    assert g2.decide(request(meta(tool="terminal"), call_id="w1", raw_input=wrapped)) == selected("opt-allow_once")
    g2.observe_update({"sessionUpdate": "tool_call_update", "toolCallId": "w1", "status": "completed"})
    assert completed[-1] == ("terminal", _extract_sig_keys("terminal", wrapped))


def test_cli_1529_never_picks_allow_always_or_hangs():
    # allow_always-only options still fall through to cancelled (unchanged policy).
    assert gate().decide(lazy_request(kinds=("allow_always",))) == CANCELLED
    assert gate().decide(eager_request(kinds=("allow_always",))) == CANCELLED
    # reject_once remains selectable for allowed shapes when allow_once is absent.
    assert gate().decide(lazy_request(kinds=("allow_always", "reject_once"))) == selected("opt-reject_once")


def test_cli_1529_explicit_meta_blocks_cli_fallback():
    deny = selected("opt-reject_once")
    # Explicit-but-unverified _meta fails closed even when the name mimics a declared bridge shape.
    req = lazy_request()
    req["toolCall"]["_meta"] = {"is_mcp_tool_call": False}
    assert gate().decide(req) == deny
    req = lazy_request()
    req["toolCall"]["_meta"] = {"is_mcp_tool_call": True, "mcp": {"server": "hermes-00000000", "tool": "terminal"}}
    assert gate().decide(req) == deny  # foreign-server meta → no fallback
    req = eager_request()
    req["toolCall"]["_meta"] = {"junk": 1}
    assert gate().decide(req) == deny
    # Boundary: an empty dict _meta still counts as absent → CLI shapes remain allowed.
    req = eager_request()
    req["toolCall"]["_meta"] = {}
    assert gate().decide(req) == selected("opt-allow_once")


def test_cli_1529_asymmetric_split_brain_rejected():
    deny = selected("opt-reject_once")
    # lazy: mirrored keys disagree on kind (one dict, one non-dict) → manipulation.
    req = lazy_request(arguments={"text": "x"})
    req["toolCall"]["args"] = "mirror"
    assert gate().decide(req) == deny
    req = lazy_request(arguments={"text": "x"})
    req["toolCall"]["rawInput"] = ["list"]
    assert gate().decide(req) == deny
    # eager: same asymmetry.
    req = eager_request(tool="terminal", arguments={"q": 1})
    req["toolCall"]["args"] = "mirror"
    assert gate().decide(req) == deny
    req = eager_request(tool="terminal", arguments={"q": 1})
    req["toolCall"]["rawInput"] = [1, 2]
    assert gate().decide(req) == deny


def test_cli_1529_lazy_arguments_type_strictness():
    deny = selected("opt-reject_once")
    # Non-dict Arguments (str / list / int) → reject; no silent {} substitution.
    for bad in ("text", ["a"], 7):
        env = {"Arguments": bad, "ServerName": SERVER, "ToolName": "terminal"}
        req = flat_request("call_mcp_tool", dict(env))
        assert gate().decide(req) == deny, bad
    # Arguments None or missing entirely → treated as {} and allowed.
    env_none = {"Arguments": None, "ServerName": SERVER, "ToolName": "terminal"}
    assert gate().decide(flat_request("call_mcp_tool", dict(env_none))) == selected("opt-allow_once")
    env_missing = {"ServerName": SERVER, "ToolName": "terminal"}
    assert gate().decide(flat_request("call_mcp_tool", dict(env_missing))) == selected("opt-allow_once")


def test_observe_update_unwrap_requires_server_and_tool_match():
    completed: list = []
    g = gate(on_our_tool_completed=lambda tool, sigs: completed.append((tool, sigs)))
    arguments = {"text": "lazy-bridge-check"}
    assert g.decide(lazy_request(tool="terminal", arguments=arguments)) == selected("opt-allow_once")
    expected = _extract_sig_keys("terminal", arguments)
    # Matching envelope (our server + registered tool) → unwrapped for correlation.
    g.observe_update({"sessionUpdate": "tool_call_update", "toolCallId": "t-cli", "status": "in_progress",
                      "rawInput": {"Arguments": arguments, "ServerName": SERVER, "ToolName": "terminal"}})
    g.observe_update({"sessionUpdate": "tool_call_update", "toolCallId": "t-cli", "status": "completed"})
    assert completed == [("terminal", expected)]
    # Mismatched envelope names → NOT unwrapped; the raw payload is hashed as-is instead.
    completed2: list = []
    g2 = gate(on_our_tool_completed=lambda tool, sigs: completed2.append((tool, sigs)))
    assert g2.decide(lazy_request(tool="terminal", arguments=arguments)) == selected("opt-allow_once")
    mismatched = {"Arguments": arguments, "ServerName": "hermes-00000000", "ToolName": "terminal"}
    g2.observe_update({"sessionUpdate": "tool_call_update", "toolCallId": "t-cli", "status": "in_progress",
                       "rawInput": mismatched})
    g2.observe_update({"sessionUpdate": "tool_call_update", "toolCallId": "t-cli", "status": "completed"})
    assert completed2 == [("terminal", _extract_sig_keys("terminal", mismatched))]


# --- issue #207: CLI 1.5.29 tripwire ordering tolerance + lazy schema-read exemption ---


def bridge_lifecycle_update(name, payload, cid, status, session_update="tool_call"):
    """A meta-less tool_call/tool_call_update frame in the live-measured 1.5.29 shape."""
    return {"sessionUpdate": session_update, "toolCallId": cid, "name": name, "status": status,
            "rawInput": dict(payload), "args": dict(payload)}


def schema_read_update(root, server=SERVER, tool="terminal", cid="s1", status="in_progress",
                       path=None, tool_name="read_file", kind_field="read"):
    p = path if path is not None else f"{root}/.gemini/antigravity-cli/mcp/{server}/{tool}.json"
    return {"sessionUpdate": "tool_call", "toolCallId": cid, "name": tool_name, "status": status,
            "kind": kind_field, "rawInput": {"Path": p}, "args": {"Path": p}, "locations": [{"path": p}]}


def gate_with_root(root, **kw):
    return PermissionGate(SERVER, {"terminal", "read_file"}, schema_read_root_provider=lambda: root, **kw)


def test_cli_1529_leading_in_progress_ordering_tolerance():
    # Live-measured sequence: the vendor emits tool_call(in_progress) BEFORE the permission request.
    foreign, completed = [], []
    g = gate(on_foreign_tool_call=foreign.append,
             on_our_tool_completed=lambda t, s: completed.append((t, len(s))))
    envelope = {"Arguments": {"text": "x"}, "ServerName": SERVER, "ToolName": "terminal"}
    g.observe_update(bridge_lifecycle_update("call_mcp_tool", envelope, "cid-l", "in_progress"))
    assert foreign == []  # proven declared bridge shape → grace
    assert g.decide(lazy_request(tool="terminal", arguments={"text": "x"}, call_id="cid-l")) == selected("opt-allow_once")
    g.observe_update(bridge_lifecycle_update("call_mcp_tool", envelope, "cid-l", "in_progress", "tool_call_update"))
    g.observe_update({"sessionUpdate": "tool_call_update", "toolCallId": "cid-l", "status": "completed"})
    assert foreign == [] and completed == [("terminal", 1)]

    # eager synthetic names behave identically.
    completed2 = []
    g2 = gate(on_foreign_tool_call=foreign.append, on_our_tool_completed=lambda t, s: completed2.append((t, len(s))))
    args = {"q": 1}
    g2.observe_update(bridge_lifecycle_update(f"mcp_{SERVER}_terminal", args, "cid-e", "in_progress"))
    assert foreign == []
    assert g2.decide(eager_request(tool="terminal", arguments=args, call_id="cid-e")) == selected("opt-allow_once")
    g2.observe_update({"sessionUpdate": "tool_call_update", "toolCallId": "cid-e", "status": "completed"})
    assert foreign == [] and completed2 == [("terminal", 1)]


def test_cli_1529_unapproved_bridge_shapes_fire_without_decide():
    foreign = []
    g = gate(on_foreign_tool_call=foreign.append)
    envelope = {"Arguments": {}, "ServerName": SERVER, "ToolName": "terminal"}
    # leading in_progress is graced (proven shape), but an unapproved completion fires.
    g.observe_update(bridge_lifecycle_update("call_mcp_tool", envelope, "cid-f", "in_progress"))
    assert foreign == []
    g.observe_update({"sessionUpdate": "tool_call_update", "toolCallId": "cid-f", "status": "completed"})
    assert len(foreign) == 1
    # bare completed with no leading frame at all also fires immediately.
    g2 = gate(on_foreign_tool_call=foreign.append)
    g2.observe_update({"sessionUpdate": "tool_call_update", "toolCallId": "cid-g", "status": "completed",
                       "name": f"mcp_{SERVER}_terminal", "rawInput": {"q": 1}, "args": {"q": 1}})
    assert len(foreign) == 2


def test_cli_1529_native_in_progress_still_fires():
    foreign = []
    root = "/tmp/canary-child-home"
    g = gate_with_root(root, on_foreign_tool_call=foreign.append)
    for name in ("write_file", "run_command"):
        g.observe_update(bridge_lifecycle_update(name, {"path": "/x"}, f"n-{name}", "in_progress"))
    # workspace read_file (right structure family, wrong directory) fires too.
    g.observe_update(schema_read_update(root, path=f"{root}/workspace/notes.txt", cid="s-ws"))
    assert len(foreign) == 3
    # bridge-shaped frame naming a foreign server gets no ordering grace either.
    g.observe_update(bridge_lifecycle_update(
        "call_mcp_tool", {"Arguments": {}, "ServerName": "hermes-00000000", "ToolName": "terminal"}, "n-fs", "in_progress"))
    assert len(foreign) == 4


def test_bridge_schema_read_exemption_matrix():
    root = "/tmp/canary-child-home"
    foreign, completed = [], []
    g = gate_with_root(root, on_foreign_tool_call=foreign.append,
                       on_our_tool_completed=lambda t, s: completed.append((t, len(s))))
    # exact structure passes at both lifecycle statuses.
    for status in ("in_progress", "completed"):
        g.observe_update(schema_read_update(root, tool="terminal", cid=f"s-{status}", status=status))
    assert foreign == [] and completed == []

    fires = [
        # '..' escape attempts (embedded segments)
        schema_read_update(root, path=f"{root}/.gemini/antigravity-cli/mcp/{SERVER}/../../secrets.json", cid="e1"),
        schema_read_update(root, path=f"{root}/.gemini/antigravity-cli/mcp/../{SERVER}/terminal.json", cid="e2"),
        # other servers' schemas / undeclared tool names
        schema_read_update(root, server="hermes-00000000", cid="e3"),
        schema_read_update(root, tool="run_command", cid="e4"),
        # token & settings files under the state dir (wrong structure)
        schema_read_update(root, path=f"{root}/.gemini/antigravity-cli/antigravity-oauth-token", cid="e5"),
        schema_read_update(root, path=f"{root}/.gemini/settings.json", cid="e6"),
        # write tool aimed at the exact schema path
        bridge_lifecycle_update("write_file", {"Path": f"{root}/.gemini/antigravity-cli/mcp/{SERVER}/terminal.json"}, "e7", "in_progress"),
    ]
    # split-brain carriers: rawInput and locations disagree → no exemption.
    p_ok = f"{root}/.gemini/antigravity-cli/mcp/{SERVER}/terminal.json"
    fires.append({"sessionUpdate": "tool_call", "toolCallId": "e8", "name": "read_file", "status": "in_progress",
                  "kind": "read", "rawInput": {"Path": p_ok}, "args": {"Path": p_ok},
                  "locations": [{"path": f"{root}/.gemini/antigravity-cli/mcp/{SERVER}/other.json"}]})
    for upd in fires:
        g.observe_update(upd)
    assert len(foreign) == len(fires) and completed == []


def test_schema_read_exemption_requires_provider_and_exact_root():
    foreign = []
    root = "/tmp/canary-child-home"
    frame = schema_read_update(root, cid="s-np")
    # default gate (no provider — the 1.5.2 standing behavior): exemption disabled, fires.
    g = gate(on_foreign_tool_call=foreign.append)
    g.observe_update(frame)
    assert len(foreign) == 1
    # exact root only: one segment shorter/longer does not match; wrong-kind frames do not match.
    g2 = gate_with_root(root, on_foreign_tool_call=foreign.append)
    g2.observe_update(schema_read_update(root + "x", cid="s-root-miss"))   # path under a different root string
    g2.observe_update(schema_read_update(root, kind_field="edit", cid="s-kind"))
    assert len(foreign) == 3


def test_suppression_requires_meta_absence():
    # Explicit-but-unverified _meta blocks BOTH grace shapes — same contract as decide() (#206).
    foreign = []
    root = "/tmp/canary-child-home"
    g = gate_with_root(root, on_foreign_tool_call=foreign.append)
    envelope = {"Arguments": {}, "ServerName": SERVER, "ToolName": "terminal"}
    leading = bridge_lifecycle_update("call_mcp_tool", envelope, "cid-m1", "in_progress")
    leading["_meta"] = {"is_mcp_tool_call": False}
    g.observe_update(leading)
    assert len(foreign) == 1
    foreign2 = []
    g2 = gate_with_root(root, on_foreign_tool_call=foreign2.append)
    leading_eager = bridge_lifecycle_update(f"mcp_{SERVER}_terminal", {"q": 1}, "cid-m2", "in_progress")
    leading_eager["_meta"] = {"is_mcp_tool_call": True, "mcp": {"server": "hermes-00000000", "tool": "terminal"}}
    g2.observe_update(leading_eager)
    assert len(foreign2) == 1
    # schema-read frames carrying explicit junk meta get no exemption either.
    foreign3 = []
    g3 = gate_with_root(root, on_foreign_tool_call=foreign3.append)
    schema = schema_read_update(root, cid="cid-m3")
    schema["_meta"] = {"junk": 1}
    g3.observe_update(schema)
    assert len(foreign3) == 1


def planner_frame(status="in_progress", cid="p1", name="update_steps", kind_field="other",
                  envelope=None, split_args=None):
    """A vendor update_steps frame in the live-measured 1.5.29 planner shape (issue #209)."""
    if envelope is None:
        envelope = {"steps": [{"status": "in_progress", "title": "Create probe file"},
                              {"status": "pending", "title": "List directory contents"}]}
    return {"sessionUpdate": "tool_call" if status == "in_progress" else "tool_call_update",
            "toolCallId": cid, "name": name, "kind": kind_field, "status": status,
            "rawInput": envelope, "args": split_args if split_args is not None else dict(envelope),
            "locations": None}


def test_vendor_planner_update_steps_grace_and_fail_closed():
    good_steps = [{"status": "in_progress", "title": "Create probe file"},
                  {"status": "pending", "title": "List directory contents"}]
    # S3 capture shape: update_steps pairs bookkeep at any status without tripping (#209).
    foreign, completed = [], []
    g = gate_with_root("/tmp/canary-child-home", on_foreign_tool_call=foreign.append,
                       on_our_tool_completed=lambda t, s: completed.append((t, len(s))))
    for status in ("in_progress", "completed"):
        g.observe_update(planner_frame(status=status))
    assert foreign == [] and completed == []
    # Empty locations list also acceptable (spec: None or []). Boundary at exactly the cap.
    empty_loc = planner_frame(status="completed")
    empty_loc["locations"] = []
    g.observe_update(empty_loc)
    g.observe_update(planner_frame(status="completed", envelope={"steps": good_steps * 128}))
    assert foreign == []

    def fires(frame, label):
        got = []
        gate(on_foreign_tool_call=got.append).observe_update(frame)
        assert len(got) == 1, f"{label} must fire the tripwire"

    # Explicit unverified _meta blocks grace at the meta gate before any shape proof (#206 parity).
    meta_frame = planner_frame()
    meta_frame["_meta"] = {"is_mcp_tool_call": False}
    fires(meta_frame, "explicit meta")
    # Any kind other than "other", and any name other than update_steps, keep firing.
    fires(planner_frame(kind_field="execute"), "kind=execute")
    fires(planner_frame(name="write_file"), "native name with planner shape")
    fires(planner_frame(name="update_stepz"), "near-miss name")
    # Populated locations / content reject — planner frames carry none.
    loc = planner_frame()
    loc["locations"] = [{"path": "/tmp/probe.txt"}]
    fires(loc, "locations carrier")
    cont = planner_frame(status="completed")
    cont["content"] = {"type": "content", "text": "hello"}
    fires(cont, "content payload")
    # Envelope shape: surplus keys, non-list steps, oversized list, step element errors.
    fires(planner_frame(envelope={"steps": good_steps, "Path": "/tmp/x"}), "surplus Path key")
    fires(planner_frame(envelope={"steps": good_steps, "Command": "rm -rf /"}), "surplus Command key")
    fires(planner_frame(envelope={"steps": "oops"}), "non-list steps")
    fires(planner_frame(envelope={"steps": [{"status": "pending", "title": "t", "extra": 1}]}),
          "step extra key")
    fires(planner_frame(envelope={"steps": [{"status": 3, "title": "t"}]}), "non-str status")
    fires(planner_frame(envelope={"steps": [42]}), "non-dict step element")
    fires(planner_frame(envelope={"steps": good_steps * 129}), "oversized steps list (258 > 256)")
    # split-brain carriers: args disagrees with rawInput → envelope None → fire.
    fires(planner_frame(split_args={"steps": good_steps, "Command": "rm -rf /"}), "split-brain args carrier")
    bad_str = planner_frame()
    bad_str["args"] = "not-a-dict"
    fires(bad_str, "non-dict args carrier")


def planner_mode_frame(name="exit_plan_mode", status="in_progress", cid="m1",
                       kind_field="other", envelope=None, split_args=None):
    """A vendor exit_plan_mode / enter_plan_mode frame in the live-measured 1.6.4 shape (#298)."""
    if envelope is None:
        envelope = {"plan": "1. Read note.\n2. Update note."} if name == "exit_plan_mode" else {"reason": "Verify mismatch"}
    return {"sessionUpdate": "tool_call" if status == "in_progress" else "tool_call_update",
            "toolCallId": cid, "name": name, "kind": kind_field, "status": status,
            "title": f"Run {name}", "rawInput": envelope,
            "args": split_args if split_args is not None else dict(envelope)}


def test_vendor_planner_mode_transition_grace_and_fail_closed():
    # Live 1.6.4 capture shape: exit_plan_mode and enter_plan_mode toggle mode at any status (#298).
    foreign, completed = [], []
    g = gate_with_root("/tmp/canary-child-home", on_foreign_tool_call=foreign.append,
                       on_our_tool_completed=lambda t, s: completed.append((t, len(s))))
    for name in ("exit_plan_mode", "enter_plan_mode"):
        for status in ("in_progress", "completed"):
            g.observe_update(planner_mode_frame(name=name, status=status))
        empty_loc = planner_mode_frame(name=name, status="completed")
        empty_loc["locations"] = []
        g.observe_update(empty_loc)
        none_loc = planner_mode_frame(name=name, status="completed")
        none_loc["locations"] = None
        g.observe_update(none_loc)
    assert foreign == [] and completed == []

    # Permission requests for mode transitions must STILL be rejected by decide().
    for name in ("exit_plan_mode", "enter_plan_mode"):
        res = g.decide({
            "toolCall": planner_mode_frame(name=name),
            "options": [
                {"optionId": "allow", "kind": "allow_once"},
                {"optionId": "deny", "kind": "reject_once"},
            ],
        })
        assert res == {"outcome": {"outcome": "selected", "optionId": "deny"}}

    def fires(frame, label):
        got = []
        gate(on_foreign_tool_call=got.append).observe_update(frame)
        assert len(got) == 1, f"{label} must fire the tripwire"

    # Explicit unverified _meta blocks grace at the meta gate before any shape proof (#206 parity).
    meta_frame = planner_mode_frame()
    meta_frame["_meta"] = {"is_mcp_tool_call": False}
    fires(meta_frame, "explicit meta")
    # Any kind other than "other", and any name other than the two mode toggles, keep firing.
    fires(planner_mode_frame(kind_field="execute"), "kind=execute")
    fires(planner_mode_frame(kind_field=""), "empty kind")
    fires(planner_mode_frame(name="write_file"), "native name with plan shape")
    fires(planner_mode_frame(name="exit_plan_modez"), "near-miss exit name")
    fires(planner_mode_frame(name="enter_plan_modez"), "near-miss enter name")
    bad_name = planner_mode_frame()
    bad_name["name"] = 123
    fires(bad_name, "non-str name")
    # Populated locations / content reject — mode transition frames carry none.
    loc = planner_mode_frame()
    loc["locations"] = [{"path": "/tmp/probe.txt"}]
    fires(loc, "locations carrier")
    cont = planner_mode_frame(status="completed")
    cont["content"] = [{"type": "content", "content": {"type": "text", "text": "hello"}}]
    fires(cont, "content payload")
    # Envelope shape: wrong/swapped/empty/surplus keys and non-str payload values.
    fires(planner_mode_frame(name="exit_plan_mode", envelope={"reason": "wrong key"}), "swapped key on exit")
    fires(planner_mode_frame(name="enter_plan_mode", envelope={"plan": "wrong key"}), "swapped key on enter")
    fires(planner_mode_frame(envelope={}), "empty envelope")
    fires(planner_mode_frame(envelope={"plan": "ok", "Path": "/tmp/x"}), "surplus Path key")
    fires(planner_mode_frame(envelope={"plan": "ok", "Command": "rm -rf /"}), "surplus Command key")
    fires(planner_mode_frame(name="enter_plan_mode", envelope={"reason": "ok", "Command": "id"}), "surplus Command key on enter")
    for bad_val in (None, 1, True, ["step"], {"nested": "v"}):
        fires(planner_mode_frame(envelope={"plan": bad_val}), f"non-str plan ({type(bad_val).__name__})")
        fires(planner_mode_frame(name="enter_plan_mode", envelope={"reason": bad_val}),
              f"non-str reason ({type(bad_val).__name__})")
    # Split-brain carriers: args disagrees with rawInput → envelope None → fire.
    fires(planner_mode_frame(split_args={"plan": "ok", "Command": "rm -rf /"}), "split-brain args carrier")
    bad_str = planner_mode_frame()
    bad_str["args"] = "not-a-dict"
    fires(bad_str, "non-dict args carrier")


def test_routine_bridge_lifecycle_frames_log_debug_while_foreign_and_failures_warn(caplog) -> None:
    import logging

    fired: list[dict] = []
    gate = PermissionGate("hermes-abc12345", ["read_file"], on_foreign_tool_call=fired.append)

    with caplog.at_level(logging.DEBUG, logger="antigravity_acp_mcp.permission"):
        # Pre-permission in_progress + pending frames for our own declared bridge tool -> DEBUG, no tripwire
        gate.observe_update(
            {
                "sessionUpdate": "tool_call",
                "toolCallId": "tc-own-1",
                "name": "mcp_hermes-abc12345_read_file",
                "status": "in_progress",
                "title": "Run mcp_hermes-abc12345_read_file",
                "rawInput": {"path": "a.py"},
            }
        )
        gate.observe_update(
            {
                "sessionUpdate": "tool_call_update",
                "toolCallId": "tc-own-1",
                "status": "pending",
                "title": "Run mcp_hermes-abc12345_read_file",
            }
        )
    assert fired == []
    own_recs = [r for r in caplog.records if "Run mcp_hermes-abc12345_read_file" in r.getMessage()]
    assert len(own_recs) == 2 and all(r.levelno == logging.DEBUG for r in own_recs)

    # Failed status on even a known bridge call, or any real foreign native tool -> still WARNING (+ tripwire)
    caplog.clear()
    with caplog.at_level(logging.DEBUG, logger="antigravity_acp_mcp.permission"):
        gate.observe_update(
            {
                "sessionUpdate": "tool_call_update",
                "toolCallId": "tc-own-1",
                "status": "failed",
                "title": "Run mcp_hermes-abc12345_read_file",
            }
        )
        gate.observe_update(
            {
                "sessionUpdate": "tool_call",
                "toolCallId": "tc-foreign-1",
                "status": "in_progress",
                "title": "run_command",
            }
        )
    assert len(fired) == 1
    warns = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert any("status=failed" in r.getMessage() for r in warns)
    assert any("title=run_command" in r.getMessage() for r in warns)
