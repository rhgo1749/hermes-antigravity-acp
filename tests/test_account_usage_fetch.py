"""Issue #220 hook units: active-backend gate, schema mapping, multi-lane fail-open,
TTL cache, lane-tag sanitization and the mux env-replica contract.

Pure owner-module tests loaded straight from ``parked/account_usage_fetch.py`` by path
— no engine, no wire, no credentials, no vendor CLI (the single spawn seam is replaced
per test).  The installed-Core assembly/rendering parity rides the upstream-compat job
file; the profile wiring itself stays covered by the plugin-load seams.

Measured basis: unified CLI 1.5.29 ``usage --json`` envelope on an authenticated lane —
status/conversation_id/response/turn-accounting envelope plus command.data.groups[].buckets[]
with remaining_fraction (0–1 float), ISO-Z reset_time and human descriptions; two windows
per group ('gemini-weekly', 'gemini-5h').
"""

from __future__ import annotations

import importlib.util
import json
import os
import sys
from datetime import timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MODULE_PATH = ROOT / "hermes-plugin" / "antigravity-acp" / "parked" / "account_usage_fetch.py"


def _load():
    spec = importlib.util.spec_from_file_location("_aaf220_unit", MODULE_PATH)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["_aaf220_unit"] = mod
    spec.loader.exec_module(mod)
    return mod


AAF = _load()


def _fake_envelope(frac_weekly: float = 0.8, frac_5h: float = 0.9, group: str = "Gemini Models") -> str:
    return json.dumps({
        "status": "SUCCESS",
        "conversation_id": "",
        "response": "x\ty\t20%\t2099-12-20T02:12:56Z\n",
        "usage": {"input_tokens": 0, "output_tokens": 0},
        "duration_seconds": 0,
        "num_turns": 0,
        "command": {"name": "usage", "data": {
            "description": "Within each group, models share a weekly limit and a 5-hour limit.",
            "groups": [{
                "name": group,
                "description": f"Models within this group: {group} family",
                # Fixture hygiene: synthetic window ids here; the measured 1.5.29 payload used
                # quota window ids gemini-weekly / gemini-5h (quota windows, not catalog models).
                "buckets": [
                    {"id": "weekly-window", "name": "Weekly Limit Remaining", "window": "weekly",
                     "remaining_fraction": frac_weekly, "reset_time": "2099-12-20T02:12:56Z",
                     "description": "fully refresh in 5 days"},
                    {"id": "five-hour-window", "name": "Five Hour Limit Remaining", "window": "5h",
                     "remaining_fraction": frac_5h, "reset_time": "not-a-timestamp",
                     "description": "refreshes soon"},
                ],
            }],
        }},
    })


class _FakeProc:
    def __init__(self, rc: int = 0, stdout: str = "", stderr: str = "") -> None:
        self.returncode = rc
        self.stdout = stdout
        self.stderr = stderr


def _fixture(tmp_path, lanes=(("lane-a",), ("lane-b",)), runtime: str = "cli"):
    """Versioned install root + PAR anchor + registry homes; returns declared env dict.

    The declared ``HERMES_HOME`` is the active profile's home (declared wins over
    any ambient ``HERMES_HOME`` / Core resolver, so tests stay hermetic even where
    Hermes Core is importable); the default managed isolated home under it is
    deliberately NOT created unless a test creates it explicitly.
    """
    profile_home = tmp_path / "hermes-home"
    profile_home.mkdir(parents=True, exist_ok=True)
    root = tmp_path / "install"
    ver = root / "1.5.29"
    ver.mkdir(parents=True)
    cli = ver / "antigravity"
    cli.write_text("#!/bin/sh\nexit 0\n")
    cli.chmod(0o755)
    par = ver / "pinned-launcher"  # PAR anchors <root>/<ver> via parent(.ver).parent(<root>)
    par.write_text("x")
    homes = []
    for label, in ((name,) for (name,) in lanes):
        home = tmp_path / "homes" / label.replace("@", "-at-").replace(".", "-")
        home.mkdir(parents=True, exist_ok=True)
        homes.append((home, label))
    reg = tmp_path / "acp-accounts.json"
    reg.write_text(json.dumps({"strategy": "lru", "accounts": [
        {"home": str(h), "label": lbl, "priority": i} for i, (h, lbl) in enumerate(homes)]}))
    return {
        "HERMES_HOME": str(profile_home),
        "ACP_MUX_RUNTIME": runtime,
        "ACP_MUX_PAR": str(par),
        "ACP_MUX_ACCOUNTS": str(reg),
    }, [h for h, _ in homes], cli


class _SpawnRecorder:
    """Replaces the module's single spawn seam; records env per call and serves canned results."""

    def __init__(self, responder) -> None:
        self.calls: list[dict] = []
        self._responder = responder

    def __call__(self, cli, env, cwd, timeout):
        self.calls.append({"cli": cli, "env": dict(env), "cwd": cwd, "timeout": timeout})
        return self._responder(len(self.calls), env)


def _default_responder(n: int, env):
    return _FakeProc(0, _fake_envelope())


def test_multi_lane_windows_tags_and_raw_shape(tmp_path, monkeypatch):
    declared, homes, cli = _fixture(tmp_path)
    rec = _SpawnRecorder(_default_responder)
    monkeypatch.setattr(AAF, "_spawn_usage", rec)
    AAF.clear_usage_cache()
    prepared = AAF.prepare_usage_payload(declared)
    assert prepared is not None
    labels = [w["label"] for w in prepared["windows"]]
    assert labels == ["lane-a (Gemini) 5h 90% / 7d", "lane-b (Gemini) 5h 90% / 7d"]
    assert prepared["details"] == ()            # healthy fetch: no boilerplate detail rows
    first = prepared["windows"][0]
    assert first["used_percent"] == 20.0        # bottleneck is 7d: (1 - 0.8) * 100
    assert first["reset_at"] is not None            # primary reset remains structured
    assert all(w["scope"] == "model" for w in prepared["windows"])
    assert set(prepared["raw"]["lanes"]) == {"lane-a", "lane-b"}
    # raw carries ONLY command.data — never envelope identifiers or the legacy display string
    blob = json.dumps(prepared["raw"], default=str)
    assert "conversation_id" not in blob and "response" not in blob
    assert len(rec.calls) == 2                     # parallel lanes, one spawn each


def _fake_envelope_two_groups() -> str:
    """One lane serving TWO synthetic groups with two buckets each — the duplicate-label shape."""

    def _buckets():
        return [
            {"id": "weekly-window", "name": "Weekly Limit Remaining", "window": "weekly",
             "remaining_fraction": 0.8, "reset_time": "2099-12-20T02:12:56Z",
             "description": "synthetic"},
            {"id": "five-hour-window", "name": "Five Hour Limit Remaining", "window": "5h",
             "remaining_fraction": 0.9, "reset_time": "not-a-timestamp",
             "description": "synthetic"},
        ]

    return json.dumps({
        "status": "SUCCESS",
        "conversation_id": "",
        "response": "x\ty\t20%\n",
        "usage": {"input_tokens": 0, "output_tokens": 0},
        "duration_seconds": 0,
        "num_turns": 0,
        "command": {"name": "usage", "data": {
            "description": "Within each group, models share a weekly limit and a 5-hour limit.",
            "groups": [
                {"name": "Group A", "description": "synthetic group a", "buckets": _buckets()},
                {"name": "Group B", "description": "synthetic group b", "buckets": _buckets()},
            ]}}})


def test_multi_group_same_lane_labels_stay_distinct(tmp_path, monkeypatch):
    """A tagged lane whose payload carries several groups keeps every window label distinct:
    the tag alone used to swallow the group name and duplicate sibling labels."""
    declared, _homes, _cli = _fixture(tmp_path, lanes=(("lane-a",),))
    rec = _SpawnRecorder(lambda n, env: _FakeProc(0, _fake_envelope_two_groups()))
    monkeypatch.setattr(AAF, "_spawn_usage", rec)
    AAF.clear_usage_cache()
    prepared = AAF.prepare_usage_payload(declared)
    assert prepared is not None
    labels = [w["label"] for w in prepared["windows"]]
    assert labels == ["lane-a (Group A) 5h 90% / 7d", "lane-a (Group B) 5h 90% / 7d"]
    assert len(set(labels)) == 2                     # each group stays distinct on one line
    assert len(rec.calls) == 1                       # one lane query, both groups ride along


def test_expired_sibling_and_primary_are_filtered_before_merge():
    from datetime import datetime, timedelta, timezone

    now = datetime.now(timezone.utc)
    def bucket(name, fraction, delta):
        return {"window": name, "remaining_fraction": fraction,
                "reset_time": (now + timedelta(seconds=delta)).isoformat()}

    for expired, active in (("5h", "weekly"), ("weekly", "5h")):
        row = AAF._merge_group_window(None, "Group", [bucket(expired, 0.1, -5), bucket(active, 0.8, 300)])
        assert row["label"] == f"Group {'7d' if active == 'weekly' else active}"
        assert row["used_percent"] == 20.0


def test_nonfinite_fractions_are_rejected():
    for value in (float('nan'), float('inf'), float('-inf')):
        assert AAF._lane_windows(None, "G", {"remaining_fraction": value}) is None


def test_cache_refetches_when_any_cached_window_resets(tmp_path, monkeypatch):
    from datetime import datetime, timedelta, timezone
    from types import SimpleNamespace

    declared, _, _ = _fixture(tmp_path, lanes=(("lane-a",),))
    clock = [100.0]
    monkeypatch.setattr(AAF, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    parse_reset = AAF._parse_reset
    def shifted_parse(value):
        parsed = parse_reset(value)
        return parsed - timedelta(seconds=clock[0] - 100) if parsed else None
    monkeypatch.setattr(AAF, "_parse_reset", shifted_parse)
    now = datetime.now(timezone.utc)
    for reset_indexes in ((0,), (1,), (0, 1)):
        clock[0] = 100.0
        envelope = json.loads(_fake_envelope())
        buckets = envelope["command"]["data"]["groups"][0]["buckets"]
        for i, bucket in enumerate(buckets):
            bucket["reset_time"] = (now + timedelta(seconds=10 if i in reset_indexes else 120)).isoformat()
        rec = _SpawnRecorder(lambda n, env: _FakeProc(
            0, json.dumps(envelope) if n == 1 else _fake_envelope(0.4, 0.9)))
        monkeypatch.setattr(AAF, "_spawn_usage", rec)
        AAF.clear_usage_cache()
        assert AAF.prepare_usage_payload(declared) is not None
        clock[0] += 5
        assert AAF.prepare_usage_payload(declared) is not None
        assert len(rec.calls) == 1
        clock[0] += 6
        refreshed = AAF.prepare_usage_payload(declared)
        assert refreshed["windows"][0]["used_percent"] == 60.0
        assert len(rec.calls) == 2  # reset, not the 90-second TTL, caused a fetch


def test_reset_during_lane_fetch_forces_next_request_to_refetch(tmp_path, monkeypatch):
    import datetime as datetime_module
    from concurrent.futures import Future
    from types import SimpleNamespace

    real_datetime = datetime_module.datetime
    start = real_datetime(2030, 1, 1, tzinfo=timezone.utc)
    clock = [0.0]

    class FakeDatetime(real_datetime):
        @classmethod
        def now(cls, tz=None):
            current = start + datetime_module.timedelta(seconds=clock[0])
            if clock[0] == 0:
                clock[0] = 2.0  # time passes after sampling the wall clock
            return current

    class SequentialExecutor:
        def __init__(self, max_workers):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def submit(self, fn, *args):
            future = Future()
            future.set_result(fn(*args))
            return future

    monkeypatch.setattr(datetime_module, "datetime", FakeDatetime)
    monkeypatch.setattr(AAF, "time", SimpleNamespace(monotonic=lambda: 100.0 + clock[0]))
    monkeypatch.setattr(AAF, "ThreadPoolExecutor", SequentialExecutor)
    declared, _, _ = _fixture(tmp_path)
    envelope = json.loads(_fake_envelope())
    envelope["command"]["data"]["groups"][0]["buckets"][0]["reset_time"] = (
        start + datetime_module.timedelta(seconds=5)).isoformat()

    def respond(n, env):
        if n == 2:
            clock[0] = 6.0  # first lane already parsed, second lane finishes after reset
        return _FakeProc(0, json.dumps(envelope))

    rec = _SpawnRecorder(respond)
    monkeypatch.setattr(AAF, "_spawn_usage", rec)
    AAF.clear_usage_cache()
    first = AAF.prepare_usage_payload(declared)
    assert first["windows"][0]["reset_at"] is not None
    assert len(rec.calls) == 2
    assert AAF.prepare_usage_payload(declared) is not None
    assert len(rec.calls) == 4


def test_already_expired_vendor_windows_do_not_cause_respawn_loop(tmp_path, monkeypatch):
    from types import SimpleNamespace

    declared, _, _ = _fixture(tmp_path, lanes=(("lane-a",),))
    clock = [100.0]
    monkeypatch.setattr(AAF, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    envelope = json.loads(_fake_envelope())
    for bucket in envelope["command"]["data"]["groups"][0]["buckets"]:
        bucket["reset_time"] = "2000-01-01T00:00:00Z"
    rec = _SpawnRecorder(lambda n, env: _FakeProc(0, json.dumps(envelope)))
    monkeypatch.setattr(AAF, "_spawn_usage", rec)
    AAF.clear_usage_cache()
    assert AAF.prepare_usage_payload(declared)["windows"] == []
    clock[0] += 1
    assert AAF.prepare_usage_payload(declared)["windows"] == []
    assert len(rec.calls) == 1
    clock[0] += AAF.USAGE_CACHE_TTL_S
    assert AAF.prepare_usage_payload(declared)["windows"] == []
    assert len(rec.calls) == 2


def test_reset_refetch_failure_remains_silent_and_retries(tmp_path, monkeypatch):
    from datetime import datetime, timedelta, timezone
    from types import SimpleNamespace

    declared, _, _ = _fixture(tmp_path, lanes=(("lane-a",),))
    clock = [100.0]
    monkeypatch.setattr(AAF, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    envelope = json.loads(_fake_envelope())
    envelope["command"]["data"]["groups"][0]["buckets"][0]["reset_time"] = (
        datetime.now(timezone.utc) + timedelta(seconds=10)).isoformat()
    rec = _SpawnRecorder(lambda n, env: _FakeProc(1) if n == 2 else _FakeProc(0, json.dumps(envelope)))
    monkeypatch.setattr(AAF, "_spawn_usage", rec)
    AAF.clear_usage_cache()
    assert AAF.prepare_usage_payload(declared) is not None
    clock[0] += 11
    assert AAF.prepare_usage_payload(declared) is None
    assert AAF.prepare_usage_payload(declared) is not None
    assert len(rec.calls) == 3


def test_inline_percentage_uses_desktop_half_up_rounding():
    row = AAF._merge_group_window(None, "G", [
        {"window": "5h", "remaining_fraction": 0.005},
        {"window": "1d", "remaining_fraction": 0.001},
    ])
    assert row is not None
    assert "5h 1%" in row["label"]


def test_weekly_rounding_zero_and_missing_reset():
    for fraction, hidden in ((0.0049, True), (0.005, False), (0.0051, False)):
        row = AAF._merge_group_window(None, "G", [
            {"window": "weekly", "remaining_fraction": fraction},
            {"window": "5h", "remaining_fraction": 0.8},
        ])
        assert ("5h" not in row["label"]) == hidden
        assert row["reset_at"] is None


def test_lane_window_label_combination_matrix():
    b = {"name": "N", "remaining_fraction": 0.5}
    assert AAF._lane_windows("lane-a", "Group A", b)["label"] == "lane-a (Group A) N"   # combined
    assert AAF._lane_windows("lane-a", "", b)["label"] == "lane-a N"                    # group absent
    assert AAF._lane_windows(None, "Group B", b)["label"] == "Group B N"                # single lane
    assert AAF._lane_windows(None, "", b)["label"] == "N"                               # bare name


def test_lane_window_display_prefers_window_token():
    base = {"remaining_fraction": 0.5}
    assert AAF._lane_windows("lane-a", "Group A", {**base, "window": "5h", "name": "N"})["label"] == "lane-a (Group A) 5h"   # window wins
    assert AAF._lane_windows("lane-a", "Group A", {**base, "window": "weekly", "name": "N"})["label"] == "lane-a (Group A) 7d"  # weekly → 7d
    assert AAF._lane_windows("lane-a", "Group A", {"name": "N", **base})["label"] == "lane-a (Group A) N"                    # name fallback
    assert AAF._lane_windows("lane-a", "Group A", {"id": "lim-1", **base})["label"] == "lane-a (Group A) lim-1"              # id fallback
    assert AAF._lane_windows("lane-a", "Group A", {**base})["label"] == "lane-a (Group A) limit"                             # last resort
    assert AAF._lane_windows(None, "", {"window": "  ", "name": "N", **base})["label"] == "N"                                # blank window → name


def test_group_label_trims_models_suffix():
    b = {"name": "N", "remaining_fraction": 0.5}
    assert AAF._lane_windows(None, "Gemini Models", b)["label"] == "Gemini N"              # suffix trimmed
    assert AAF._lane_windows(None, "Claude and GPT models", b)["label"] == "Claude and GPT N"  # case-insensitive, vendor group kept verbatim
    assert AAF._lane_windows("lane-a", "GEMINI MODELS", b)["label"] == "lane-a (GEMINI) N"   # mid-label kept
    assert AAF._lane_windows(None, "models", b)["label"] == "models N"                      # empty result keeps original
    assert AAF._short_group("Group A") == "Group A"                                         # no suffix untouched


def test_primary_reset_preserved_and_5h_hidden_when_7d_exhausted(tmp_path, monkeypatch):
    declared, _homes, _cli = _fixture(tmp_path, lanes=(("lane-a",),))
    # Gemini 7d is exhausted (0.0) → 5h hidden and 7d keeps reset_at.
    # Claude and GPT 7d has quota left (0.5) → single merged row with 5h inline and primary reset_at retained.
    # Group C has tighter 5h (12% left vs 7d 60% left) → 5h becomes bottleneck at end.
    envelope = json.dumps({
        "status": "SUCCESS",
        "command": {"name": "usage", "data": {
            "groups": [
                {
                    "name": "Gemini Models",
                    "buckets": [
                        {"id": "weekly", "window": "weekly", "remaining_fraction": 0.0,
                         "reset_time": "2099-12-20T02:12:56Z"},
                        {"id": "five-hour", "window": "5h", "remaining_fraction": 0.73,
                         "reset_time": "2099-12-20T09:36:00Z"},
                    ],
                },
                {
                    "name": "Claude and GPT models",
                    "buckets": [
                        {"id": "weekly", "window": "weekly", "remaining_fraction": 0.5,
                         "reset_time": "2099-12-24T02:12:56Z"},
                        {"id": "five-hour", "window": "5h", "remaining_fraction": 1.0,
                         "reset_time": "2099-12-20T09:36:00Z"},
                    ],
                },
                {
                    "name": "Group C",
                    "buckets": [
                        {"id": "weekly", "window": "weekly", "remaining_fraction": 0.6,
                         "reset_time": "2099-12-24T02:12:56Z"},
                        {"id": "five-hour", "window": "5h", "remaining_fraction": 0.12,
                         "reset_time": "2099-12-20T09:36:00Z"},
                    ],
                },
            ],
        }},
    })
    rec = _SpawnRecorder(lambda n, env: _FakeProc(0, envelope))
    monkeypatch.setattr(AAF, "_spawn_usage", rec)
    AAF.clear_usage_cache()
    prepared = AAF.prepare_usage_payload(declared)
    assert prepared is not None
    assert [w["label"] for w in prepared["windows"]] == [
        "lane-a (Gemini) 7d",
        "lane-a (Claude and GPT) 5h 100% / 7d",
        "lane-a (Group C) 7d 60% / 5h",
    ]
    assert prepared["windows"][0]["used_percent"] == 100.0
    assert prepared["windows"][0]["reset_at"] is not None
    assert prepared["windows"][0]["reset_at"].tzinfo is timezone.utc
    assert prepared["windows"][1]["used_percent"] == 50.0
    assert prepared["windows"][1]["reset_at"] == AAF._parse_reset("2099-12-24T02:12:56Z")
    assert prepared["windows"][2]["used_percent"] == 88.0
    assert prepared["windows"][2]["reset_at"] == AAF._parse_reset("2099-12-20T09:36:00Z")
    # A near-zero reading and a non-exhausted reading both preserve their actual reset time.
    near_zero = AAF._lane_windows("lane-a", "Gemini", {
        "window": "weekly", "remaining_fraction": 0.0042, "reset_time": "2099-12-20T02:12:56Z",
    })
    assert near_zero is not None and near_zero["reset_at"] is not None
    one_pct = AAF._lane_windows("lane-a", "Gemini", {
        "window": "weekly", "remaining_fraction": 0.005, "reset_time": "2099-12-20T02:12:56Z",
    })
    assert one_pct is not None and one_pct["reset_at"] is not None


def test_partial_failure_renders_successful_lanes_only(tmp_path, monkeypatch):
    declared, _homes, _cli = _fixture(tmp_path)

    def responder(n, env):
        if env.get("HOME", "").endswith("lane-b"):
            return _FakeProc(1, "", "opaque vendor stderr with token=*** values")
        return _FakeProc(0, _fake_envelope())

    rec = _SpawnRecorder(responder)
    monkeypatch.setattr(AAF, "_spawn_usage", rec)
    AAF.clear_usage_cache()
    prepared = AAF.prepare_usage_payload(declared)
    assert prepared is not None
    assert all(w["label"].startswith("lane-a") for w in prepared["windows"])
    # partial failure: cause rows only — never the payload's boilerplate description
    assert tuple(prepared["details"]) == ("lane-b: unavailable (rc=1)",)
    blob = json.dumps(prepared, default=str)
    # cause tokens only — vendor stderr text never rides along anywhere
    assert "token=***" not in blob and "opaque" not in blob


def test_all_lanes_failed_is_silent_none(tmp_path, monkeypatch):
    declared, _homes, _cli = _fixture(tmp_path)
    rec = _SpawnRecorder(lambda n, env: _FakeProc(2, "", "boom"))
    monkeypatch.setattr(AAF, "_spawn_usage", rec)
    AAF.clear_usage_cache()
    assert AAF.prepare_usage_payload(declared) is None


def test_standalone_gate_zero_spawns(tmp_path, monkeypatch):
    declared, _homes, _cli = _fixture(tmp_path, runtime="standalone")
    rec = _SpawnRecorder(_default_responder)
    monkeypatch.setattr(AAF, "_spawn_usage", rec)
    AAF.clear_usage_cache()
    assert AAF.prepare_usage_payload(declared) is None
    assert rec.calls == []                          # explicit opt-out lane: byte-for-bit historical shape


def test_unresolved_cli_fails_closed(tmp_path, monkeypatch):
    rec = _SpawnRecorder(_default_responder)
    monkeypatch.setattr(AAF, "_spawn_usage", rec)
    AAF.clear_usage_cache()
    assert AAF.prepare_usage_payload({"ACP_MUX_RUNTIME": "cli"}) is None            # no PAR
    empty_root = tmp_path / "empty"
    empty_root.mkdir()
    par = empty_root / "1.5.29" / "launcher"
    par.parent.mkdir(parents=True)
    par.write_text("x")
    declared = {"ACP_MUX_RUNTIME": "cli", "ACP_MUX_PAR": str(par)}                   # no exe sibling
    assert AAF.prepare_usage_payload(declared) is None
    assert rec.calls == []


def test_missing_registry_without_managed_isolated_home_spawns_zero(tmp_path, monkeypatch):
    """No declared registry + no managed isolated home for the active profile:
    return None with ZERO subprocesses — an ambient other-profile home, ambient
    launch pins, and the ambient ``HERMES_HOME`` must never leak into the read."""
    declared, _homes, _cli = _fixture(tmp_path)
    del declared["ACP_MUX_ACCOUNTS"]              # single-account shape
    # A *different* profile has a perfectly good isolated home, and ambient
    # launch env points at it — all of it must be ignored.
    other_profile = tmp_path / "other-profile"
    other_isolated = other_profile / "plugin-data" / "antigravity-acp" / "isolated-home"
    other_isolated.mkdir(parents=True)
    monkeypatch.setenv("HERMES_HOME", str(other_profile))
    monkeypatch.setenv("ACP_MUX_PAR", declared["ACP_MUX_PAR"])
    monkeypatch.setenv("HERMES_ANTIGRAVITY_ACP_PAR", declared["ACP_MUX_PAR"])
    monkeypatch.setenv("HERMES_ANTIGRAVITY_ACP_ISOLATED_HOME", str(other_isolated))
    monkeypatch.setenv("HOME", str(other_isolated))
    rec = _SpawnRecorder(_default_responder)
    monkeypatch.setattr(AAF, "_spawn_usage", rec)
    AAF.clear_usage_cache()
    # The active (declared) profile's default isolated home was never created.
    assert AAF.prepare_usage_payload(declared) is None
    assert rec.calls == []                          # no wrong-account leakage


def test_single_account_uses_only_active_profile_managed_isolated_home(tmp_path, monkeypatch):
    """No registry: one query, pinned to the active profile's managed isolated
    home — never the ambient ``HERMES_HOME``/``HOME`` other profile's home."""
    declared, _homes, _cli = _fixture(tmp_path)
    del declared["ACP_MUX_ACCOUNTS"]
    profile_home = Path(declared["HERMES_HOME"])
    isolated = profile_home / "plugin-data" / "antigravity-acp" / "isolated-home"
    isolated.mkdir(parents=True)
    other_profile = tmp_path / "other-profile"
    other_isolated = other_profile / "plugin-data" / "antigravity-acp" / "isolated-home"
    other_isolated.mkdir(parents=True)
    monkeypatch.setenv("HERMES_HOME", str(other_profile))
    monkeypatch.setenv("HOME", str(other_isolated))
    monkeypatch.setenv("ACP_MUX_ACCOUNTS", str(tmp_path / "stale-registry.json"))
    rec = _SpawnRecorder(_default_responder)
    monkeypatch.setattr(AAF, "_spawn_usage", rec)
    AAF.clear_usage_cache()
    prepared = AAF.prepare_usage_payload(declared)
    assert prepared is not None and len(rec.calls) == 1
    env = rec.calls[0]["env"]
    assert env["HOME"] == str(isolated)             # active profile only…
    assert env["GEMINI_HOME"] == os.path.join(str(isolated), ".gemini")
    assert env["HERMES_HOME"] == str(profile_home)  # …declared profile, not ambient
    assert not any(k.startswith("ACP_MUX_") for k in env)
    assert prepared["raw"]["groups"][0]["name"] == "Gemini Models"
    assert prepared["windows"][0]["label"].startswith("Gemini ")


def test_ambient_launch_pins_are_never_used(tmp_path, monkeypatch):
    """Ambient ACP_MUX_PAR / ACP_MUX_ACCOUNTS / HERMES_ANTIGRAVITY_ACP_PAR cannot
    supply the CLI or the lanes: with no declared PAR the read stays silent."""
    declared, _homes, _cli = _fixture(tmp_path)
    del declared["ACP_MUX_PAR"]
    del declared["ACP_MUX_ACCOUNTS"]
    monkeypatch.setenv("ACP_MUX_PAR", str(tmp_path / "install" / "1.5.29" / "pinned-launcher"))
    monkeypatch.setenv("HERMES_ANTIGRAVITY_ACP_PAR", str(tmp_path / "install" / "1.5.29" / "pinned-launcher"))
    monkeypatch.setenv("ACP_MUX_ACCOUNTS", str(tmp_path / "acp-accounts.json"))
    # Even a resolvable active-profile isolated home must not rescue a CLI
    # that only exists in ambient launch env.
    isolated = Path(declared["HERMES_HOME"]) / "plugin-data" / "antigravity-acp" / "isolated-home"
    isolated.mkdir(parents=True)
    rec = _SpawnRecorder(_default_responder)
    monkeypatch.setattr(AAF, "_spawn_usage", rec)
    AAF.clear_usage_cache()
    assert AAF.prepare_usage_payload(declared) is None
    assert rec.calls == []


def test_declared_registry_without_usable_lane_skips_instead_of_falling_back(tmp_path, monkeypatch):
    """A declared-but-broken registry fails closed: no single-account or ambient
    substitute query is spawned even when an isolated home exists."""
    declared, _homes, _cli = _fixture(tmp_path)
    declared["ACP_MUX_ACCOUNTS"] = str(tmp_path / "missing-registry.json")
    isolated = Path(declared["HERMES_HOME"]) / "plugin-data" / "antigravity-acp" / "isolated-home"
    isolated.mkdir(parents=True)
    rec = _SpawnRecorder(_default_responder)
    monkeypatch.setattr(AAF, "_spawn_usage", rec)
    AAF.clear_usage_cache()
    assert AAF.prepare_usage_payload(declared) is None
    assert rec.calls == []


def test_cache_keys_isolated_per_active_profile(tmp_path, monkeypatch):
    """Identical CLI + lanes under two different active profile homes must not
    share a TTL entry: the second profile re-spawns, the first then hits cache."""
    declared, _homes, _cli = _fixture(tmp_path)
    other_declared = {**declared, "HERMES_HOME": str(tmp_path / "other-profile")}
    (tmp_path / "other-profile").mkdir()
    rec = _SpawnRecorder(_default_responder)
    monkeypatch.setattr(AAF, "_spawn_usage", rec)
    AAF.clear_usage_cache()
    assert AAF.prepare_usage_payload(declared) is not None
    assert len(rec.calls) == 2
    assert AAF.prepare_usage_payload(other_declared) is not None
    assert len(rec.calls) == 4                      # profile-scoped key → cold again
    assert AAF.prepare_usage_payload(declared) is not None
    assert len(rec.calls) == 4                      # first profile still cached


def test_lane_env_replica_pins(tmp_path, monkeypatch):
    declared, homes, _cli = _fixture(tmp_path)
    rec = _SpawnRecorder(_default_responder)
    monkeypatch.setattr(AAF, "_spawn_usage", rec)
    AAF.clear_usage_cache()
    AAF.prepare_usage_payload(declared)
    seen_homes = {call["env"].get("HOME") for call in rec.calls}
    assert seen_homes == {str(h) for h in homes}
    for call in rec.calls:
        env = call["env"]
        assert not any(k.startswith("ACP_MUX_") for k in env)     # declared mux keys stripped
        assert env.get("GEMINI_HOME") == os.path.join(env["HOME"], ".gemini")


def test_ttl_cache_serves_without_respawning(tmp_path, monkeypatch):
    from types import SimpleNamespace

    declared, _homes, _cli = _fixture(tmp_path)
    clock = [100.0]
    monkeypatch.setattr(AAF, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    rec = _SpawnRecorder(_default_responder)
    monkeypatch.setattr(AAF, "_spawn_usage", rec)
    AAF.clear_usage_cache()
    first = AAF.prepare_usage_payload(declared)
    second = AAF.prepare_usage_payload(declared)
    assert len(rec.calls) == 2                      # one spawn per lane on the cold path…
    third = AAF.prepare_usage_payload(declared)     # …and none while the TTL window holds
    assert len(rec.calls) == 2
    assert first is not None and second is not None and third is not None
    clock[0] += AAF.USAGE_CACHE_TTL_S               # fixed at store time
    AAF.prepare_usage_payload(declared)
    assert len(rec.calls) == 4


def test_lane_tag_sanitization_and_dedupe():
    seen: set[str] = set()
    assert AAF.lane_tag("user@example.com", 0, seen) == "lane-1"        # email excluded
    assert AAF.lane_tag("a" * 30, 1, seen) == "lane-2"                  # token-shaped excluded
    assert AAF.lane_tag("designer-lane", 2, seen) == "designer-lane"    # plain label kept
    assert AAF.lane_tag("designer-lane", 3, seen) == "designer-lane-2"  # collision suffixed
    assert len(AAF.lane_tag("x" * 40, 4, set())) <= AAF._LANE_TAG_MAX   # truncated


def test_used_percent_clamp_and_reset_variants():
    w = AAF._lane_windows(None, "G", {"name": "N", "remaining_fraction": 0.0})
    assert w["used_percent"] == 100.0
    w = AAF._lane_windows(None, "G", {"name": "N", "remaining_fraction": 1.0})
    assert w["used_percent"] == 0.0
    w = AAF._lane_windows(None, "G", {"name": "N", "remaining_fraction": -0.5})
    assert w["used_percent"] == 100.0                                    # clamp both ways
    w = AAF._lane_windows(None, "G", {"name": "N", "remaining_fraction": True})
    assert w is None                                                     # bool rejected
    assert AAF._parse_reset("2099-12-20T02:12:56+00:00").tzinfo is timezone.utc
    naive = AAF._parse_reset("2099-12-20T02:12:56")
    assert naive.tzinfo is timezone.utc                                  # naive → UTC aware
    assert AAF._parse_reset("") is None and AAF._parse_reset(None) is None


def test_importerror_guard_returns_none(tmp_path, monkeypatch):
    """Core below the account-usage floor: assembly stays inert, hook returns None."""
    declared, _homes, _cli = _fixture(tmp_path)
    rec = _SpawnRecorder(_default_responder)
    monkeypatch.setattr(AAF, "_spawn_usage", rec)
    monkeypatch.setitem(sys.modules, "agent.account_usage", None)        # forces ImportError
    AAF.clear_usage_cache()
    assert AAF.prepare_usage_payload(declared) is not None               # prepared payload unaffected…
    assert AAF.plugin_usage_snapshot(declared) is None                   # …assembly fails open


def test_profile_wiring_slugs_and_policy():
    """Both engine profiles expose the hook with matching base signatures and an on-demand policy."""
    entry_spec = importlib.util.spec_from_file_location(
        "_aaf220_entry", ROOT / "hermes-plugin" / "antigravity-acp" / "parked" / "_plugin_entry.py")
    assert entry_spec is not None and entry_spec.loader
    src = (ROOT / "hermes-plugin" / "antigravity-acp" / "parked" / "_plugin_entry.py").read_text()
    init_src = (ROOT / "hermes-plugin" / "antigravity-acp" / "__init__.py").read_text()
    for text in (src, init_src):
        assert "def fetch_account_usage(self, *, base_url: str | None = None, api_key: str | None = None)" in text
        assert "plugin_usage_snapshot(" in text
        assert '{"fetch_mode": "on_demand", "display_mode": "low_only"}' in text


def test_unset_runtime_matches_cli_default(tmp_path, monkeypatch):
    """Issue #211 sync: mux reads empty ACP_MUX_RUNTIME as unset — and since the
    v0.13.0 default flip that resolves to the cli runtime, so the fetch gate must
    agree: unset/empty passes (lanes spawn like any other cli declaration), while
    an explicit ``standalone`` opt-out and unknown values keep zero subprocesses."""
    declared, _homes, _cli = _fixture(tmp_path)
    for key in ("ACP_MUX_RUNTIME", "ACP_MUX_PAR", "ACP_MUX_ACCOUNTS"):
        monkeypatch.delenv(key, raising=False)   # isolate from ambient pins too
    rec = _SpawnRecorder(_default_responder)
    monkeypatch.setattr(AAF, "_spawn_usage", rec)
    AAF.clear_usage_cache()
    unset = {k: v for k, v in declared.items() if k != "ACP_MUX_RUNTIME"}
    before = len(rec.calls)
    assert AAF.prepare_usage_payload(unset) is not None                         # key absent → merged sees "" → cli default passes
    assert len(rec.calls) > before
    AAF.clear_usage_cache()
    before = len(rec.calls)
    assert AAF.prepare_usage_payload({**declared, "ACP_MUX_RUNTIME": ""}) is not None  # explicit empty passes too
    assert len(rec.calls) > before
    AAF.clear_usage_cache()
    before = len(rec.calls)
    assert AAF.prepare_usage_payload({**declared, "ACP_MUX_RUNTIME": "unified"}) is None  # unknown fails closed
    assert len(rec.calls) == before                                             # zero subprocesses for the fail-closed variant


def test_version_sibling_semver_tuple_order(tmp_path):
    """Three-segment version dirs resolve as siblings and compare as (major, minor, patch)
    tuples: 1.5.29 beats 1.5.9 numerically; two-segment dirs keep participating."""
    root = tmp_path / "install"
    anchor = root / "anchor"
    anchor.mkdir(parents=True)
    par = anchor / "launcher.par"   # no executable beside the PAR → sibling scan decides
    par.write_text("x")

    def _mk(version: str):
        d = root / version
        d.mkdir()
        exe = d / "antigravity"
        exe.write_text("#!/bin/sh\nexit 0\n")
        exe.chmod(0o755)

    _mk("1.5.9")
    _mk("1.5.29")
    chosen = AAF.resolve_usage_cli({"ACP_MUX_PAR": str(par)})
    assert chosen is not None and chosen.endswith(f"1.5.29{os.sep}antigravity")  # tuple order, never lexicographic

    _mk("1.6")
    chosen = AAF.resolve_usage_cli({"ACP_MUX_PAR": str(par)})
    assert chosen is not None and chosen.endswith(f"1.6{os.sep}antigravity")     # (1,6,0) > (1,5,29)


def test_fetch_lane_child_env_receives_merged_base(tmp_path, monkeypatch):
    """The lane child env derives from the merged declared-pin environment, not raw ambient."""
    declared, _homes, _cli = _fixture(tmp_path)
    rec = _SpawnRecorder(_default_responder)
    monkeypatch.setattr(AAF, "_spawn_usage", rec)
    real_child_env = AAF._child_env
    seen_bases: list[dict] = []

    def spy(home, base=None):
        seen_bases.append(dict(base or {}))
        return real_child_env(home, base=base)

    monkeypatch.setattr(AAF, "_child_env", spy)
    AAF.clear_usage_cache()
    prepared = AAF.prepare_usage_payload(declared)
    assert prepared is not None and len(seen_bases) == 2
    for base in seen_bases:
        assert base.get("ACP_MUX_PAR") == declared["ACP_MUX_PAR"]   # declared pins ride the base…
        assert base.get("ACP_MUX_RUNTIME") == "cli"                 # …child env itself strips them (pinned above)


def test_resolve_usage_cli_unwraps_managed_launcher_and_process_command_sibling(tmp_path):
    ver = tmp_path / "opt" / "9.9.9"
    ver.mkdir(parents=True)
    cli = ver / "antigravity"
    cli.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    cli.chmod(0o755)

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    managed = bin_dir / "antigravity-acp-cli"
    managed.write_text(
        f"#!/bin/sh\n# managed by hermes-antigravity-acp\nexec '{cli}' 'acp' '--process-per-session' \"$@\"\n",
        encoding="utf-8",
    )
    managed.chmod(0o755)
    mux = bin_dir / "antigravity-acp-mux"
    mux.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    mux.chmod(0o755)

    assert AAF.resolve_usage_cli({"ACP_MUX_PAR": str(managed)}) == str(cli)
    assert AAF.resolve_usage_cli({}, process_command=str(mux)) == str(cli)
    assert AAF.prepare_usage_payload({"ACP_MUX_RUNTIME": "cli"}) is None