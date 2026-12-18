"""Inline audio blocks (#249 Link-3): ``input_audio`` parts become ordered ``[audio #n]`` markers with the ACP
``audio`` block placed right after each marker — inline data only, never ``resource_link``, never raw base64 in text."""

import base64
import re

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
    seen_markers = []
    for i, t in enumerate(types):  # every clip block sits right after its marker's text chunk
        if t == "audio":
            assert types[i - 1] == "text"
            m = re.search(r"\[audio #(\d+)\]$", blocks[i - 1]["text"])
            assert m, blocks[i - 1]["text"][-40:]
            seen_markers.append(int(m.group(1)))
    assert seen_markers == [1, 2]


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
    text = text_of(blocks)
    assert "\x1e" not in text and "[audio" not in text and "(audio" not in text  # no sentinel or marker leaks
    assert all(b["type"] == "text" for b in blocks)  # an audio-free turn attaches nothing, exactly as before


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


def test_audio_numbering_is_independent_of_the_image_start_offset():
    sink = _Images(start_number=3)
    img = {"type": "image_url", "image_url": {"url": "data:image/png;base64,QUJDREVG"}}
    text = sink.text([img, aud(WAV_A)])
    blocks = sink.blocks(text)
    joined_text = "".join(b["text"] for b in blocks if b["type"] == "text")
    assert "[image #4]" in joined_text and "[audio #1]" in joined_text
    assert [(b["mimeType"], b["data"]) for b in blocks if b["type"] == "image"] == [("image/png", "QUJDREVG")]
    assert audio_blocks(blocks) == [("audio/wav", WAV_A)]  # offset separation: audio attaches despite start_number=3
    assert sink.aud_total_count == 1 and sink.total_count == 4  # image numbers keep the offset; audio does not


def test_trim_preserves_audio_sentinels_and_blocks_beside_truncated_text():
    from antigravity_acp_mcp.conversation import _trim_content_with_images

    long_text = "x" * 300
    content = [{"type": "text", "text": long_text}, aud(WAV_A)]
    sink = _Images()
    trimmed = _trim_content_with_images(content, sink, cap=200, label="user message")
    assert re.search(r"\x1eAUD[0-9a-f]{12}:1\x1f", trimmed), "sentinel must survive the trim intact, not truncated"
    assert len(trimmed.encode("utf-8")) <= 200 + 64  # text got cut; marker_block overhead is the only slack
    blocks = sink.blocks(trimmed)
    assert audio_blocks(blocks) == [("audio/wav", WAV_A)]  # clip survived the trim intact
    assert "[audio #1]" in "".join(b["text"] for b in blocks if b["type"] == "text")
    assert "x" * 300 not in trimmed and trimmed.count("xxxx") >= 1  # the text itself was trimmed, not the media
