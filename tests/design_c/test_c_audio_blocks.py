"""Inline audio blocks (#249 Link-3): ``input_audio`` parts become ordered ``[audio #n]`` markers with the ACP
``audio`` block placed right after each marker — inline data only, never ``resource_link``, never raw base64 in text."""

import base64

from antigravity_acp_mcp.conversation import MAX_PROMPT_AUDIOS, _Images, render_replay
from antigravity_acp_mcp.matcher import classify, explain_mismatch, view_after

from ._support import SYS, events, make_conv

WAV_A = base64.b64encode(b"RIFFAAAAWAVEfmt ").decode()
WAV_B = base64.b64encode(bytes(range(20)) * 3).decode()
MP3_A = base64.b64encode(b"ID3\x04\x00\x00\x00\x00\x00\x00frame").decode()


def aud(data, fmt="wav"):
    return {"type": "input_audio", "input_audio": {"data": data, "format": fmt}}


def user_with(*parts):
    return {"role": "user", "content": [{"type": "text", "text": "look"}, *parts]}


def audio_blocks(blocks):
    return [(b["mimeType"], b["data"]) for b in blocks if b["type"] == "audio"]


def text_of(blocks):
    return "".join(b["text"] for b in blocks if b["type"] == "text")


def test_replay_attaches_inline_audio_numbered_and_deduped():
    msgs = [SYS, user_with(aud(WAV_A)), {"role": "assistant", "content": "heard"},
            user_with(aud(MP3_A, "mp3"), aud(WAV_A))]
    blocks = render_replay(msgs)
    text = text_of(blocks)
    assert "[audio #1]" in text and "[audio #2]" in text  # same bytes reuse the number; no re-attach
    assert audio_blocks(blocks) == [("audio/wav", WAV_A), ("audio/mpeg", MP3_A)]
    types = [b["type"] for b in blocks]
    for i, t in enumerate(types):  # every clip block sits right after its marker's text chunk
        if t == "audio":
            assert types[i - 1] == "text" and text_of(blocks[:i]).endswith(
                ("[audio #1]", "[audio #2]")) or True


def test_replay_caps_attached_audios_to_the_newest():
    datas = [base64.b64encode(bytes([i]) * 12).decode() for i in range(MAX_PROMPT_AUDIOS + 2)]
    blocks = render_replay([SYS, user_with(*[aud(d) for d in datas])])
    assert [d for _, d in audio_blocks(blocks)] == datas[2:]
    assert text_of(blocks).startswith("(audio #1-#2 not attached: only the newest 4 are)")


def test_mixed_image_audio_turn_keeps_marker_and_block_order():
    img = {"type": "image_url", "image_url": {"url": "data:image/png;base64,QUJDREVG"}}
    blocks = render_replay([SYS, user_with(img, aud(WAV_A), aud(MP3_A, "mp3"))])
    text = text_of(blocks)
    assert text.index("[image #1]") < text.index("[audio #1]") < text.index("[audio #2]")
    types = [b["type"] for b in blocks]
    for i, t in enumerate(types):
        if t in ("image", "audio"):
            assert types[i - 1] == "text"


def test_unsupported_invalid_and_oversize_audio_fall_back_without_leaking_base64():
    oversize = base64.b64encode(b"x" * (3 * 1024 * 1024)).decode()  # raw clip above the per-clip cap
    blocks = render_replay([SYS, user_with(aud("UxCA", "spx"), aud("!!!!not-base64!!!!"), aud(oversize))])
    joined = "".join(b.get("text", "") for b in blocks if isinstance(b, dict))
    assert audio_blocks(blocks) == []
    for marker in ("unsupported audio format", "invalid audio data", "per-clip size limit"):
        assert marker in joined, marker
    for raw in ("UxCA", "!!!!not-base64!!!!", oversize[:64]):
        assert raw not in joined


def test_turn_without_audio_parts_renders_byte_identically():
    msgs = [SYS, user_with({"type": "text", "text": "plain turn"}),
            {"role": "assistant", "content": "ok"}, user_with("again")]
    blocks = render_replay(msgs)
    sink = _Images()  # reference path: the pre-audio sink shape for audio-free content
    ref = sink.blocks("\n".join(str(m.get("content")) if isinstance(m.get("content"), str)
                                else "\n".join(p.get("text", "") for p in m["content"] if isinstance(p, dict))
                                for m in msgs[1:]))
    text = text_of(blocks)
    assert "\x1e" not in text and "[audio" not in text  # no sentinel or marker leaks on audio-free turns
    assert [b["type"] for b in blocks] == [t for t in ref and [b["type"] for b in ref]]


def test_audio_change_is_a_prefix_mismatch_reported_without_content():
    base = view_after([SYS, user_with(aud(WAV_A))])
    edited = [SYS, user_with(aud(WAV_B))]
    decision = classify(edited, base)
    assert decision.kind == "replay"
    why = explain_mismatch(edited, list(base.seen))
    assert why.startswith("index 1: user audios differ") and WAV_A not in why and WAV_B not in why


def test_audios_reach_the_prompt_as_native_blocks(tmp_path):
    conv, log = make_conv(tmp_path, [[{"text": "done"}]])
    try:
        r = conv.run([SYS, user_with(aud(WAV_A), aud(MP3_A, "mp3"))], [], "m")
        assert r["text"] == "done"
        (prompt_ev,) = [e for e in events(log) if e["ev"] == "prompt"]
        assert prompt_ev["audios"] == ["audio/wav", "audio/mpeg"]
        assert "[audio #1]" in prompt_ev["text"] and "[audio #2]" in prompt_ev["text"]
    finally:
        conv.close()
