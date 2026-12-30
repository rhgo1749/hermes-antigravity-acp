"""Issue #201 unit contract: the shared vendor failure-digest classifier.

Loader pattern mirrors tests/test_cache_ratio_projection.py (path-loaded single owner) plus a
package-bootstrap parity block proving BOTH engines bind the SAME objects — replay keeps its
historical private seam names as aliases, parked consults the digest before stop-reason mapping.
All texts are synthetic fixtures shaped like the observed wire variants; no vendor account data.
"""

from __future__ import annotations

import importlib
import importlib.util
import sys
import types
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PLUGIN_DIR = ROOT / "hermes-plugin" / "antigravity-acp"
MODULE_PATH = PLUGIN_DIR / "parked" / "vendor_digest.py"


def _load_path_module():
    spec = importlib.util.spec_from_file_location("_vq201_unit", MODULE_PATH)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load vendor quota module from {MODULE_PATH}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


VQ = _load_path_module()

QUOTA = VQ.VENDOR_QUOTA_SIGNATURE
CONNECTION = VQ.VENDOR_CONNECTION_PREFIX
# The production-observed shape appends a reset-time line after the digest head.
QUOTA_WITH_TAIL = QUOTA + "\nYour limit will reset in 6 days, 2 hours."


# ---- canonical + normalized matching --------------------------------------------------------------------------------

def test_canonical_signature_classifies_quota():
    assert VQ.vendor_turn_digest(QUOTA) == "quota"
    assert VQ.vendor_turn_digest(QUOTA_WITH_TAIL) == "quota"


def test_whitespace_variants_still_classify():
    variants = [
        QUOTA.replace("\n\n", "\n"),                       # single newline instead of blank line
        QUOTA.replace("\n", "\r\n"),                        # CRLF wire shape
        "   " + QUOTA + "   \n",                            # leading/trailing padding
        QUOTA.replace("period.", "period.   \n  Extra spacing everywhere."),
    ]
    for text in variants:
        assert VQ.vendor_turn_digest(text) == "quota", text[:40]


def test_connection_prefix_classifies_and_normalizes():
    assert VQ.vendor_turn_digest(CONNECTION) == "connection-lost"
    assert VQ.vendor_turn_digest(CONNECTION.replace("\n", "  \n")) == "connection-lost"
    # The two signatures never cross-classify.
    assert VQ.vendor_turn_digest(QUOTA) != "connection-lost"


# ---- strict anchoring: ordinary answers never classify ---------------------------------------------------------------

def test_mid_text_mentions_never_classify():
    mentions = [
        "The vendor said: " + QUOTA,                        # wording present, anchor moved
        "I checked my quota. " + QUOTA_WITH_TAIL,
        "Regarding Usage Limit Reached\n\nYou have reached your current quota for this period.",
    ]
    for text in mentions:
        assert VQ.vendor_turn_digest(text) is None, text[:40]


def test_near_miss_shapes_never_classify():
    real_misses = [
        QUOTA.lower(),                                      # case-sensitive anchor
        "Usage Limits Reached\n\nYou have reached your current quota for this period.",  # plural drift
        "Usage Limit Reached\n\nYou have reached your current quotas for this period.",
        "Agent connection was lost and could not be re-established",                     # missing colon body
    ]
    for text in real_misses:
        assert VQ.vendor_turn_digest(text) is None, text[:40]


def test_empty_and_non_string_inputs_classify_nothing():
    for value in ("", "   ", None, 7, [], {}, object()):
        assert VQ.vendor_turn_digest(value) is None


# ---- issue #241: unified-CLI in-band quota digest variants ------------------------------------------------------------

UNIFIED_WIRED = (
    "\u26a0 Individual quota reached. Please upgrade your subscription"
    " to increase your limits. Resets in 44m55s."
)
UNIFIED_VS16_WIRED = (
    "\u26a0\ufe0f Individual quota reached. Please upgrade your subscription"
    " to increase your limits. Resets in 1h 2m."
)
UNIFIED_BARE_HEAD = "Individual quota reached."


def test_unified_cli_variants_classify_quota():
    for text in (
        UNIFIED_WIRED,
        UNIFIED_VS16_WIRED,
        UNIFIED_BARE_HEAD,
        "   \n" + UNIFIED_WIRED + "\n",          # leading padding collapses away
        UNIFIED_WIRED.replace("Resets", "resets"),  # tail casing is irrelevant past the anchor
    ):
        assert VQ.vendor_turn_digest(text) == "quota", text[:40]


def test_unified_variants_never_false_positive():
    misses = [
        "Note:\n\n" + UNIFIED_WIRED,                          # mid-text mention
        "```text\n" + UNIFIED_VS16_WIRED + "\n```",           # code block
        "\"Quoted: " + UNIFIED_BARE_HEAD + "\"",              # quoted answer text
        "\u26a0\ufe0f Individual Quota Reached.",             # case drift on the anchor
        "individual quota reached.",                          # lowercase head
        "Individual quotas reached.",                         # plural near-miss
        "Individual quota reached",                           # missing anchor period
    ]
    for text in misses:
        assert VQ.vendor_turn_digest(text) is None, text[:40]


# ---- issue #307: third-party (server-side model) quota digest variants ----

THIRD_PARTY_WIRED = (
    "\u26a0 Third-party quota reached. Please switch to Gemini models or upgrade"
    " your subscription to increase your limits. Resets in 121h57m12s."
)
THIRD_PARTY_VS16_WIRED = (
    "\u26a0\ufe0f Third-party quota reached. Please switch to Gemini models or upgrade"
    " your subscription to increase your limits. Resets in 3h 4m."
)
THIRD_PARTY_BARE_HEAD = "Third-party quota reached."


def test_third_party_quota_variants_classify_quota():
    for text in (
        THIRD_PARTY_WIRED,
        THIRD_PARTY_VS16_WIRED,
        THIRD_PARTY_BARE_HEAD,
        "   \n" + THIRD_PARTY_WIRED + "\n",
        THIRD_PARTY_WIRED.replace("Resets", "resets"),  # tail casing is irrelevant past the anchor
    ):
        assert VQ.vendor_turn_digest(text) == "quota", text[:40]


def test_third_party_variants_never_false_positive():
    misses = [
        "Note:\n\n" + THIRD_PARTY_WIRED,                          # mid-text mention
        "```text\n" + THIRD_PARTY_VS16_WIRED + "\n```",           # code block
        "\u26a0\ufe0f Third-Party Quota Reached.",                 # case drift on the anchor
        "third-party quota reached.",                             # lowercase head
        "Third-party quotas reached.",                            # plural near-miss
        "Third-party quota reached",                              # missing anchor period
        "\u26a0 Third-party quota reached .",                     # space before the period
    ]
    for text in misses:
        assert VQ.vendor_turn_digest(text) is None, text[:40]


def test_historical_signature_seam_stays_byte_exact():
    # Import/monkeypatch seams (replay aliases, client re-exports) bind the legacy wall.
    assert VQ.VENDOR_QUOTA_SIGNATURE == (
        "Usage Limit Reached\n\n"
        "You have reached your current quota for this period."
    )


# ---- single-source parity: both engines bind the SAME objects ---------------------------------------------------------

def _load_package():
    name = "antigravity_acp_vq201"
    for key in list(sys.modules):
        if key == name or key.startswith(name + "."):
            del sys.modules[key]
    saved = {k: sys.modules.get(k) for k in ("providers", "providers.base")}

    class FakeProviderProfile:
        def __init__(self, **kwargs):
            self.__dict__.update(kwargs)

    providers = types.ModuleType("providers")
    providers.register_provider = lambda *a, **k: None
    providers_base = types.ModuleType("providers.base")
    providers_base.ProviderProfile = FakeProviderProfile
    sys.modules["providers"] = providers
    sys.modules["providers.base"] = providers_base

    spec = importlib.util.spec_from_file_location(
        name, PLUGIN_DIR / "__init__.py", submodule_search_locations=[str(PLUGIN_DIR)])
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    try:
        spec.loader.exec_module(module)
        vq = importlib.import_module(name + ".parked.vendor_digest")
        conversation = importlib.import_module(name + ".parked.conversation")
        transport = importlib.import_module(name + ".replay.acp_transport")
    finally:
        for key, value in saved.items():
            if value is None:
                sys.modules.pop(key, None)
            else:
                sys.modules[key] = value
    return vq, conversation, transport


def test_both_engines_share_one_digest_source():
    vq, conversation, transport = _load_package()
    # Replay's historical private seam names ARE the shared objects (monkeypatch seams intact).
    assert transport._vendor_turn_digest is vq.vendor_turn_digest
    assert transport._VENDOR_QUOTA_SIGNATURE == vq.VENDOR_QUOTA_SIGNATURE
    # Parked consults the same classifier before its stop-reason mapping.
    assert conversation.vendor_turn_digest is vq.vendor_turn_digest