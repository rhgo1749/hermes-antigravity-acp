"""Vendor failure-digest classifier shared by BOTH engines (issue #201).

The unified-CLI runtime renders some account-level failures as a successful prompt
response whose ENTIRE text is a vendor digest — most importantly the quota-exhaustion
wall ("Usage Limit Reached…"), which arrives on the wire with stop reason ``refusal``.
The Replay engine classified these digests since contract doc D3; Parked mapped every
refusal to OpenAI's ``content_filter``, so a quota wall reached the host as a
content-policy refusal and ``max_failovers`` never engaged on the one failure it exists
for (issue #201).

ONE source of truth: both engines import these names — replay keeps its historical
private aliases for monkeypatch seams, parked consults the digest before its stop-reason
mapping.  Matching is STRICTLY PREFIX-ANCHORED after whitespace normalization: every
whitespace run (including ``\\r\\n`` and blank lines) collapses to a single space on both
sides, so the observed wire variants of each digest always classify while an ordinary
answer that merely mentions the wording mid-text can never match.  Non-string or empty
input classifies nothing — callers keep their previous behaviour.
"""

from __future__ import annotations

import re

# 1.2.1 renders some provider failures as an assistant-message digest followed by a
# successful prompt response (contract doc D3). Anchored at the very start of the turn
# text, these signatures are vendor digests, not answers.
VENDOR_QUOTA_SIGNATURE = (
    "Usage Limit Reached\n\n"
    "You have reached your current quota for this period."
)
VENDOR_CONNECTION_PREFIX = (
    "Agent connection was lost and could not be re-established:"
)

_WS_RUN_RE = re.compile(r"\s+")


def _normalize(text: str) -> str:
    return _WS_RUN_RE.sub(" ", text.strip())


_QUOTA_NORM = _normalize(VENDOR_QUOTA_SIGNATURE)
_CONNECTION_NORM = _normalize(VENDOR_CONNECTION_PREFIX)


def vendor_turn_digest(answer: object) -> str | None:
    """Classify a turn whose LEADING text is a vendor failure digest, or ``None``.

    Returns ``"quota"`` / ``"connection-lost"``.  Strictly anchored at the start of the
    text after whitespace normalization; anything else (mid-text mentions, near-miss
    word order, case differences, non-string input) classifies nothing.
    """
    if not isinstance(answer, str):
        return None
    norm = _normalize(answer)
    if norm.startswith(_QUOTA_NORM):
        return "quota"
    if norm.startswith(_CONNECTION_NORM):
        return "connection-lost"
    return None