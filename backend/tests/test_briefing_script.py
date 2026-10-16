"""Unit tests for briefing script hygiene (radar/briefing_audio.py).

Plain asserts, no pytest needed:

    cd backend && PYTHONPATH=. python tests/test_briefing_script.py

The defect these lock down (2026-10-12): MiniMax M3 answers with a `<think>`
reasoning block before the answer, and `render_host_script` never stripped it.
The mp3 therefore opened with the model's own English planning notes —
"GitSpawn - 保留英文 … Let me draft the script now" — read aloud by a Chinese
voice, and `max_tokens=1800` ran out inside the reasoning, cutting the real
script off mid-sentence. `classifier.py` had stripped `<think>` for months; the
briefing path had not.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
os.environ.setdefault("DB_NAME", "unused")
os.environ.setdefault("SQLITE_PATH", "/tmp/radar-briefing-script-test.db")

from radar.briefing_audio import (  # noqa: E402
    HOST_SCRIPT_MIN_CJK_RATIO,
    TTS_BITRATE_KBPS,
    _BYTES_PER_SEC,
    cjk_ratio,
    patch_first_xing,
    prepare_script,
    script_problem,
    strip_id3v2,
    strip_think,
    strip_xing_from_chunk,
)

# The literal opening of the broken 2026-10-12 answer.
_BROKEN_HEAD = (
    "<think>The user wants a Chinese broadcast script for a daily briefing. "
    "Let me think about how to handle English titles:\n"
    "- GitSpawn - 保留英文\n- Claude Code, Cursor, Codex, goose - keep abbreviations\n"
    "Let me draft the script now. I need to keep it under 4500 characters."
)


def test_think_block_is_dropped_and_the_answer_kept():
    raw = "<think>planning, in English</think>各位早，欢迎收听今天的雷达早报，今天共十二条。"
    out = prepare_script(raw)
    assert out.startswith("各位早"), out
    assert "think" not in out and "planning" not in out


def test_truncated_think_only_answer_becomes_empty():
    """The real failure: reasoning never closed, so there is no script at all."""
    assert strip_think(_BROKEN_HEAD) == ""
    assert prepare_script(_BROKEN_HEAD) == ""
    assert script_problem(prepare_script(_BROKEN_HEAD)) is not None


def test_no_think_block_is_left_untouched():
    assert strip_think("各位早，今天共十二条。") == "各位早，今天共十二条。"


def test_urls_are_removed_so_they_are_never_read_aloud():
    out = prepare_script("第一条，详见 https://example.com/a?b=1 这篇文章，重点是检索。")
    assert "http" not in out
    assert "第一条" in out and "重点是检索" in out


def test_prefixes_and_list_markers_are_stripped():
    out = prepare_script("播报稿：\n- 各位早，今天共十二条。\n- 第一条讲的是 SAP 的向量检索。")
    assert out.startswith("各位早"), out
    assert not out.lstrip().startswith("-")


def test_fences_are_stripped():
    out = prepare_script("```text\n各位早，今天共十二条。\n```")
    assert out.startswith("各位早") and "```" not in out


def test_cjk_ratio_counts_chinese_against_latin():
    assert cjk_ratio("各位早，今天共十二条。") == 1.0
    assert cjk_ratio("Hello world") == 0.0
    assert 0.0 < cjk_ratio("SAP 的 HANA 向量检索") < 1.0
    assert cjk_ratio("") == 0.0


def test_script_problem_passes_a_normal_chinese_script():
    script = (
        "各位早，欢迎收听今天的雷达早报，今天共十二条。"
        "第一条讲的是 SAP 的 HANA 向量检索，重点是三种文档接入方式的取舍。"
        "以上就是今天的早报，祝顺利。"
    )
    assert script_problem(script) is None


def test_script_problem_flags_mostly_english_text():
    assert script_problem("This is the briefing script, entirely in English.") is not None


def test_script_problem_tolerates_product_names():
    """Acronyms and product names are normal in a Chinese tech broadcast."""
    script = (
        "第一条讲的是 GitSpawn：一行 .git/config 就能把 CLI agent 变成执行器，"
        "涉及 Claude Code、Codex 等七款工具。"
    )
    assert cjk_ratio(script) > HOST_SCRIPT_MIN_CJK_RATIO
    assert script_problem(script) is None


# ----- mp3 assembly (each TTS chunk is a standalone mp3, not bare frames) -----

def _id3(body: bytes, size_field: int | None = None) -> bytes:
    """Minimal ID3v2 blob with a syncsafe size field."""
    n = len(body) if size_field is None else size_field
    size = bytes([(n >> 21) & 0x7F, (n >> 14) & 0x7F, (n >> 7) & 0x7F, n & 0x7F])
    return b"ID3\x04\x00\x00" + size + body


def test_strip_id3v2_removes_a_leading_tag():
    frames = b"\xff\xfb\x98\xc0" + b"\x00" * 100
    blob = _id3(b"AIGC" + b"\x00" * 36, size_field=40) + frames
    assert strip_id3v2(blob) == frames


def test_strip_id3v2_leaves_a_tagless_blob_alone():
    frames = b"\xff\xfb\x98\xc0" + b"\x00" * 100
    assert strip_id3v2(frames) == frames


def test_strip_id3v2_keeps_an_id3_sequence_inside_frame_data():
    """`ID3` in audio is sound, not a tag — only the leading one is removed."""
    frames = b"\xff\xfb\x98\xc0" + b"ID3" + b"\x11" * 50
    assert strip_id3v2(frames) == frames


def test_strip_id3v2_ignores_a_tag_longer_than_the_blob():
    blob = _id3(b"\x00" * 10, size_field=9999)
    assert strip_id3v2(blob) == blob


def test_two_chunks_leave_exactly_one_id3_tag():
    """The shipped defect: 5 chunks → 5 embedded ID3 tags, and iOS Safari
    stopped after chunk 1. After assembly there must be one tag, at offset 0."""
    frames = b"\xff\xfb\x98\xc0" + b"\xab" * 400
    chunk1 = _id3(b"AIGC" + b"\x00" * 36, size_field=40) + frames
    chunk2 = _id3(b"AIGC" + b"\x00" * 36, size_field=40) + frames
    assembled = chunk1 + strip_id3v2(chunk2)
    assert assembled.count(b"ID3") == 1
    assert assembled.startswith(b"ID3")
    assert assembled.endswith(frames)


def test_duration_constant_matches_the_actual_mp3_bitrate():
    """128 kbps, not 32 — the old value made every card read 4× too long."""
    assert TTS_BITRATE_KBPS == 128
    assert _BYTES_PER_SEC == 128 * 1024 / 8
    # 10-12's file: 6,024,900 bytes ≈ 6.3 min, not the 24.5 min the 32 kbps
    # constant reported.
    assert 350 < 6024900 / _BYTES_PER_SEC < 400


def _info_header(frames: int, nbytes: int, flags: int = 0x0F) -> bytes:
    """Build a minimal CBR Xing header for tests (after `Info` marker)."""
    body = flags.to_bytes(4, "big")
    body += frames.to_bytes(4, "big")
    body += nbytes.to_bytes(4, "big")
    body += b"\x00" * 100  # TOC
    body += b"\x00" * 4    # VBR scale
    return b"Info" + body


def test_strip_xing_zeros_chunk_frame_counts():
    """Each TTS chunk has its own Xing header; only chunk 0's is authoritative.

    Without this fix iOS Safari reads chunk 0's `frames` field and reports
    `duration ≈ chunk_0_frames × 1152 / 32000` — about 1/5 of the real
    length, which is why the timeline used to stop at 1:14.
    """
    chunk = _info_header(2083, 1200384) + b"\xab" * 100
    out = strip_xing_from_chunk(chunk)
    # Marker and frame count cleared; rest of the body (bytes/TOC/VBR-scale)
    # left alone because players only trust the frame count for duration.
    assert out.startswith(b"Info")
    assert out[8:12] == b"\x00\x00\x00\x00"
    assert out[12:16] == chunk[12:16]


def test_patch_first_xing_rewrites_total_to_describe_whole_stream():
    """The first Xing header must describe the concatenated file, not chunk 0.

    After assembly the demuxer reads it before any other marker, so its
    `frames` is the number Safari displays. The bytes field is advisory
    (TOC lookup), but if it lies too badly some players skip the seek table
    entirely — write the true audio-stream size.

    Layout: ID3v2 header (10) + 'Info' marker (4) + flags (4) + frames (4)
    + bytes (4) + TOC (100) + VBR scale (4). Frames field lives at
    offset 18; bytes field at offset 22.
    """
    head = b"ID3\x04\x00\x00\x00\x00\x00\x00" + _info_header(2083, 0xFFFFFF)
    head += b"\xab" * 100
    new_head = patch_first_xing(head, total_frames=11255, total_bytes=6482304)
    frames = int.from_bytes(new_head[18:22], "big")
    nbytes = int.from_bytes(new_head[22:26], "big")
    assert frames == 11255
    assert nbytes == 6482304


def test_assembled_mp3_has_one_authoritative_xing_header():
    """The first Xing header survives with correct totals; the rest are nulled.

    `synth_script` keeps chunk 0's Xing (so the file is still a valid CBR
    mp3) and rewrites its counts to describe the whole stream. Subsequent
    chunks lose their `frames` value so a buggy demuxer that walks past the
    first header can never be tricked by an old per-chunk count.
    """
    chunk0 = b"ID3\x04\x00\x00\x00\x00\x00\x00" + _info_header(2083, 1200384)
    chunk0 += b"\xff\xfb\x98\xc0" + b"\x00" * 572        # one frame
    chunk1 = b"ID3\x04\x00\x00\x00\x00\x00\x00" + _info_header(2083, 1200384)
    chunk1 += b"\xff\xfb\x98\xc0" + b"\x00" * 1144        # two frames

    head = chunk0
    tail = strip_id3v2(chunk1)
    tail = strip_xing_from_chunk(tail)

    # Tail's Info marker (if any) must have frames zeroed. Stripping the ID3v2
    # already dropped the header frame, so `tail` starts at the mp3 frames.
    # The chunk-1 marker shows up inside audio bytes; its frames count is 0.
    if b"Info" in tail:
        idx = tail.find(b"Info")
        assert tail[idx + 8:idx + 12] == b"\x00\x00\x00\x00"

    # Patching the head's totals to the full stream.
    frame_bytes = (144 * TTS_BITRATE_KBPS * 1000 // 32000)
    total_frames = (len(head) + len(tail)) // frame_bytes
    audio_bytes = len(head) + len(tail) - 10
    new_head = patch_first_xing(head, total_frames, audio_bytes)

    # First Xing header now reflects the full stream (3 frames total).
    assert new_head[18:22] == (3).to_bytes(4, "big")


if __name__ == "__main__":
    failures = 0
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            try:
                fn()
                print(f"  ok   {name}")
            except AssertionError as e:
                failures += 1
                print(f"  FAIL {name}: {e}")
            except Exception as e:
                failures += 1
                print(f"  ERR  {name}: {type(e).__name__}: {e}")
    print(f"{'FAILED' if failures else 'PASSED'} ({failures} failure(s))")
    sys.exit(1 if failures else 0)
