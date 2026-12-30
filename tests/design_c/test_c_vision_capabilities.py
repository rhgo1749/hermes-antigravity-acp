"""Issue #304: per-model ``supports_vision`` via the Hermes ``model_capabilities``
seam (present with the same canonical schema at floor v0.21.6 and on main).

Capability patches are derived only from live-discovered model ids, never a
curated static list, so retired ids cannot rot in the shipped source.
"""

from __future__ import annotations

import sys
import types


class _StubProviderProfile:
    def __init__(self, **kwargs):
        for key, value in kwargs.items():
            setattr(self, key, value)
        if getattr(self, "model_capabilities", None) is None:
            self.model_capabilities = {}


def _load_entry(monkeypatch):
    providers = types.ModuleType("providers")
    providers.register_provider = lambda *_a, **_k: None
    providers_base = types.ModuleType("providers.base")
    providers_base.ProviderProfile = _StubProviderProfile
    monkeypatch.setitem(sys.modules, "providers", providers)
    monkeypatch.setitem(sys.modules, "providers.base", providers_base)
    # Re-import against this test's stub: an earlier test may already have
    # imported _plugin_entry bound to a different providers stub.
    sys.modules.pop("antigravity_acp_mcp._plugin_entry", None)
    import antigravity_acp_mcp._plugin_entry as entry

    return entry


def _profile(entry, monkeypatch):
    profile = entry.AntigravityAcpMcpProfile(
        name="antigravity-acp",
        display_name="Antigravity ACP",
        description="test",
        api_mode="chat_completions",
        base_url="acp://antigravity",
        auth_type="external_process",
        process_command="agy",
        process_args=(),
    )
    return profile


def test_discovery_declares_vision_for_live_vision_families(monkeypatch):
    entry = _load_entry(monkeypatch)
    profile = _profile(entry, monkeypatch)
    monkeypatch.setattr(profile, "_server_model_rows", lambda: [
        {"id": "gemini-fakevision"},
        {"id": "claude-opus-fake"},
        {"id": "fake-model-a"},
        {"id": "claude-legacy-fake"},
    ])
    rows = profile.discover_models()
    assert [r["id"] for r in rows] == [
        "gemini-fakevision", "claude-opus-fake",
        "fake-model-a", "claude-legacy-fake",
    ]
    assert profile.model_capabilities == {
        "gemini-fakevision": {"supports_vision": True},
        "claude-opus-fake": {"supports_vision": True},
    }


def test_discovery_failure_declares_nothing(monkeypatch):
    entry = _load_entry(monkeypatch)
    profile = _profile(entry, monkeypatch)
    monkeypatch.setattr(profile, "_server_model_rows", lambda: None)
    assert profile.discover_models() is None
    assert profile.model_capabilities == {}


def test_discovery_declares_vision_for_collapsed_base_id(monkeypatch):
    # With collapse on, effort siblings collapse to one base-id row; the
    # base id Hermes actually resolves must be declared too, not only the
    # raw sibling ids. Synthetic ids mirror the real shape
    # (base-low/base-high -> base) without using a real vendor model id.
    monkeypatch.setenv("HERMES_ANTIGRAVITY_ACP_MCP_COLLAPSE_EFFORT_MODELS", "1")
    entry = _load_entry(monkeypatch)
    profile = _profile(entry, monkeypatch)
    monkeypatch.setattr(profile, "_server_model_rows", lambda: [
        {"id": "gemini-fake-low"},
        {"id": "gemini-fake-high"},
        {"id": "fake-model-a"},
    ])
    rows = profile.discover_models()
    assert [r["id"] for r in rows] == ["gemini-fake", "fake-model-a"]
    assert profile.model_capabilities == {
        "gemini-fake-low": {"supports_vision": True},
        "gemini-fake-high": {"supports_vision": True},
        "gemini-fake": {"supports_vision": True},
    }


def test_discovery_preserves_existing_capability_patch(monkeypatch):
    entry = _load_entry(monkeypatch)
    profile = _profile(entry, monkeypatch)
    profile.model_capabilities = {"gemini-fakevision": {"supports_vision": False}}
    monkeypatch.setattr(profile, "_server_model_rows", lambda: [{"id": "gemini-fakevision"}])
    profile.discover_models()
    assert profile.model_capabilities == {"gemini-fakevision": {"supports_vision": False}}
