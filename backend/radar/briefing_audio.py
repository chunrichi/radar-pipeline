"""Generate the daily briefing audio (主持人文稿 → TTS → mp3 cache).

Two cooperating reporters:
- A "host script" call to the chat LLM (same client as the classify stage):
  given today's picks, produce a connected spoken Chinese script.
- MiniMax T2A v2 (`speech-01-turbo`) per-chunk-to-speech: synchronous POST,
  returns **hex-encoded** MP3 in `data.audio` (not base64 — see below).

The pipeline:
  1. Pick a date (default today in Asia/Shanghai).
  2. Pick today's items (up to N, default 12): ingested in the last 24h and
     already classified, best rank_score first, backfilled with rows the
     briefing has not read yet. See `pick_feed` — this is what makes the
     daily briefing actually daily.
  3. Render each item as a compact fact line (title, category, attention,
     audience, summary_zh) and ask the chat LLM for a connected host script.
  4. Split the script into chunks under TTS_PER_CHUNK_CHARS and synthesize
     each chunk in parallel (small thread pool — TTS is RPM-bounded, see
     MiniMax T2A limits: 20 RPM on paid).
  5. Concatenate the chunks (mp3 frames join back-to-back) and write
     `<date>.mp3` next to the source markdown cache.

Caching:
  - Same-date re-run overwrites (the timer is daily and "today's briefing"
    may shift as the feed re-ranks). A sidecar `<date>.json` holds the meta
    (count, generated_at, model, voice, total_chars, chunk_count) so the UI
    can show "音频生成于 06:23" and the operator can verify. `<date>.txt`
    holds the script itself, so what the mp3 says can be read and checked —
    without it a script full of the model's own reasoning shipped unnoticed.
  - Different-date runs coexist.

The one non-obvious detail: `data.audio` looks like base64 but is **hex**.
Decoding it with `base64.b64decode` yields garbage whose head is `0xE3`
instead of `ID3`/`0xFFFB`, and the browser then fails with
`MEDIA_ERR_SRC_NOT_SUPPORTED`. Use `bytes.fromhex(...)`. See §11 #31.

Quota / failure handling:
  - Chat LLM uses the same client as the classify stage → `_detect_quota_error`
    already wired. TTS quota is separate (counts against T2A character quota);
    T2A doesn't return the same (NNNN) envelope we match for chat, so a TTS
    402/429 is handled inline (log + raise a typed exception).
  - The script writes `data/briefings/<date>.mp3` atomically (write to .tmp,
    rename). A half-written file is never visible to the API.
"""
from __future__ import annotations

import base64
import json
import os
import re
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import requests
from openai import OpenAI
from sqlalchemy import text

from . import clock
from .config import settings
from .db import mysql_session
from .personalize import source_family
from .schema import capabilities, eligible


# ----- Config -----

BRIEFING_DIR: Path = Path(settings.content_dir.parent / "briefings")
# Any OpenAI-compatible TTS that accepts POST {input, voice_setting} and answers
# a JSON envelope with `data.audio` (hex) — MiniMax T2A is the default.
TTS_BASE_URL = os.getenv("TTS_BASE_URL", "https://api.minimaxi.com/v1/t2a_v2")
TTS_MODEL = os.getenv("TTS_MODEL", "speech-01-turbo")
TTS_VOICE_ID = os.getenv("TTS_VOICE_ID", "male-qn-jingying")  # 中文青年男声，中性语速
TTS_SPEED = float(os.getenv("TTS_SPEED", "1.0"))
TTS_AUDIO_FORMAT = "mp3"
TTS_SAMPLE_RATE = 32000
# T2A v2 的输出码率是固定的 128 kbps（实测帧头 fffb98c0 → bitrate index 9）。
# 用来把字节数换算成"大概几分钟"；写错会 4 倍高估时长（曾写 32）。
TTS_BITRATE_KBPS = 128
_BYTES_PER_SEC = TTS_BITRATE_KBPS * 1024 / 8

# 主持稿 → TTS: V2 同步接口单次 text 上限 10,000 字符，但长文合成节奏差。
# 按 ~500 字符/片断切断，按句子优先切（中文标点）。
TTS_PER_CHUNK_CHARS = 500
TTS_PARALLEL = 3  # MiniMax 付费账户 T2A v2 RPM=20，3 路并发留足余量
TTS_RETRY = 2

CHAT_MODEL = settings.llm_model  # 沿用 classify 阶段模型，确保 prompt-cache 命中率
HOST_SCRIPT_MAX_CHARS = 4500     # 限制主持稿长度，避免 RSS 越界
# MiniMax-M3.1-Flash 的思考深度默认拉到 max（LLM_THINKING_EFFORT），思考 token
# 和正文共用 max_tokens：M3 时代 1800 会被 <think> 推理吃光、正文半句截断；
# 现在按「4500 字中文正文 + 更深的思考过程」留足余量（12000）。
HOST_SCRIPT_MAX_TOKENS = 12000
# 正文里中文字符占「中文+拉丁」的比例下限：只用来抓「整篇没转成中文」。
# 定得低是故意的 —— SAP、HANA、BTP、Claude Code、CLI 这类产品名在正常播报里
# 占三四成很常见，阈值太高会误杀正常稿，而误杀的代价是当天没有早报。
# 真正危险的 `<think>` 外泄由 script_problem 的标签检查硬拦。
HOST_SCRIPT_MIN_CJK_RATIO = 0.30
HOST_SCRIPT_ATTEMPTS = 2         # 不合格重生成一次，再不合格就报错（宁可不生成也不念垃圾）


# ----- Errors -----

class BriefingAudioError(Exception):
    pass


class TTSQuotaError(BriefingAudioError):
    """TTS 字符额度耗尽。"""


# ----- Feed selection -----
#
# 「今日早报」= 过去 24 小时**新入库**且已分类的文章，按 rank_score 取前 N；
# 不足时用近 7 天里还没播报过的补齐。
#
# 以前这里不筛时间：docstring 自认「the briefing is today's ranking of all
# eligible articles」，`date` 参数拿了不用，于是每天播的是同一份全库
# top12 —— 实测 2026-10-11 与 10-12 两天，12 条里有 10 条完全相同，且
# 榜首是 7 月的老文。现在按 created_at 开 24 小时窗：每天内容会变，也不
# 会因为某天新增少而空。

BRIEFING_WINDOW_HOURS = 24
BRIEFING_ANCHOR_HOUR = 7        # radar-briefing-audio.timer 在 07:05 触发
BRIEFING_BACKFILL_DAYS = 7      # 24h 内不够时，用近 7 天未播报过的补齐
BRIEFING_EXCLUDE_DAYS = 7       # 回看几天 meta 来排除已播报的文章
BRIEFING_MAX_SHARE = 0.5        # 单一来源最多占几成席位（12 条 → 最多 6 条）
BRIEFING_FETCH_CAP = 1000       # 一次取多少候选进池（窗口内实际 ~130 条/天）
SELECTION_RULE = "recent-created-24h+briefed-backfill-7d+source-balanced"

_FEED_COLUMNS = """id, source, title, link, summary, tags, summary_zh,
       category, attention_score, novelty_signal, topic_heat,
       recommendation, usefulness, audience_tags, rank_score,
       cluster_hint, pub_date, created_at"""

_FEED_ORDER = """COALESCE(rank_score, 0) DESC,
       COALESCE(attention_score, 0) DESC,
       COALESCE(recommendation, 0) DESC,
       COALESCE(pub_date, NOW()) DESC,
       id DESC"""

# 推荐早报也吃个人偏好：personal_score 不存在或为空时自动退回 rank_score。
# 收藏偏好只是软倾向，单一来源 50% 的硬上限仍由 balance_by_source 执行。
_PERSONAL_FEED_ORDER = """COALESCE(personal_score, rank_score, 0) DESC,
       COALESCE(attention_score, 0) DESC,
       COALESCE(recommendation, 0) DESC,
       COALESCE(pub_date, NOW()) DESC,
       id DESC"""


def window_bounds(day: datetime) -> tuple[datetime, datetime]:
    """The window a briefing for `day` covers: [前一天 07:00, 当天 07:00)。

    返回 naive 北京时间，与 `articles.created_at` 的存储口径一致，可以直接
    绑进 SQL 比较。
    """
    anchor = clock.as_local_naive(
        day.replace(hour=BRIEFING_ANCHOR_HOUR, minute=0, second=0, microsecond=0)
    )
    return anchor - timedelta(hours=BRIEFING_WINDOW_HOURS), anchor


def _fetch(cap: int, since: datetime, until: datetime | None = None) -> list[dict]:
    """Candidates newer than `since` (and older than `until`), best-ranked first."""
    where = [eligible(), "category IS NOT NULL AND category <> ''",
             "created_at >= :since"]
    params: dict[str, Any] = {"since": since, "cap": cap}
    if until is not None:
        where.append("created_at < :until")
        params["until"] = until
    # The preview/audio selection is one snapshot; ranking it by the learned
    # preference is what makes 今日 follow the reader without a second pipeline.
    # Column presence is checked, not assumed: a freshly deployed API can run
    # one briefing before the v7 migration lands, and that must not 500.
    has_personal = "personal_score" in capabilities()
    cols = _FEED_COLUMNS + (", personal_score" if has_personal else "")
    order = _PERSONAL_FEED_ORDER if has_personal else _FEED_ORDER
    sql = (f"SELECT {cols} FROM articles\n"
           f"WHERE {' AND '.join(where)}\n"
           f"ORDER BY {order}\nLIMIT :cap")
    with mysql_session() as s:
        rows = s.execute(text(sql), params).fetchall()
    return [dict(r._mapping) for r in rows]


def briefed_ids_before(day: datetime, days: int = BRIEFING_EXCLUDE_DAYS) -> set[int]:
    """Articles already read out in the previous `days` briefings.

    Only days strictly before `day`: a same-day `--force` rebuild must be
    reproducible, and excluding today's own meta would make it pick different
    items than the morning run did.
    """
    briefed: set[int] = set()
    for back in range(1, days + 1):
        meta = load_meta((day - timedelta(days=back)).date().isoformat())
        if meta:
            briefed.update(int(i) for i in meta.feed_ids)
    return briefed


def merge_picks(primary: list[dict], backfill: list[dict],
                briefed: set[int], limit: int) -> list[dict]:
    """Keep input order, drop duplicates and already-briefed rows, stop at `limit`.

    Pure function so the rule can be tested without a database. Primary-window
    candidates always outrank backfill: backfill exists to reach `limit`, not
    to take today's place.
    """
    picked: list[dict] = []
    seen = {int(i) for i in briefed}
    for row in list(primary) + list(backfill):
        rid = int(row["id"])
        if rid in seen:
            continue
        seen.add(rid)
        picked.append(row)
        if len(picked) >= limit:
            break
    return picked


def balance_by_source(pool: list[dict], limit: int,
                      max_share: float = BRIEFING_MAX_SHARE,
                      family_of=None) -> tuple[list[dict], bool]:
    """Spread the seats across sources; return them in the pool's own rank order.

    Why this exists: the window is fed unevenly. On 2026-10-12 the last 24h held
    119 classified Vibe-Coding rows against 10 SAP-RSS ones, and Vibe-Coding's
    12th-best outranked SAP-RSS's best — so a pure top-N-by-rank briefing read
    out one source only, while SAP (the reason this radar exists) never
    appeared. Also, the SQL LIMIT was global, so a small source's rows could
    fall outside the fetched pool entirely.

    Rule: every source with a candidate gets one seat first (coverage), then
    the remaining seats go in rank order, with no source above `max_share` of
    the briefing. The cap is soft: if the other sources run out of candidates
    before the briefing is full, the remaining seats go back to whoever has
    them (a quiet day with one source must still produce a full briefing).

    `family_of` groups source names before counting. The live briefing passes
    `personalize.source_family`, because `Vibe-Coding` and
    `Vibe-Coding-Daily` are one dev.to pipeline: counting them separately let
    the two names take 10 of 12 seats while SAP got 2, which is both lopsided
    and at odds with the reader's favorites. Pure function — testable without
    a database.

    Returns ``(picked_rows, cap_broken)``: the second value tells the caller
    whether the soft `max_share` cap was violated (one source filled more
    than its share because the others had nothing left). The UI uses that
    to surface a one-line note when the briefing ended up lopsided.
    """
    if limit <= 0 or not pool:
        return [], False
    per_source_cap = max(1, int(limit * max_share))
    index = {int(r["id"]): i for i, r in enumerate(pool)}
    picked: list[dict] = []
    picked_ids: set[int] = set()
    counts: dict[str, int] = {}

    def bucket(row: dict) -> str:
        src = row.get("source") or ""
        return family_of(src) if family_of else src

    def take(row: dict) -> None:
        key = bucket(row)
        counts[key] = counts.get(key, 0) + 1
        picked.append(row)
        picked_ids.add(int(row["id"]))

    cap_broken = False
    for row in pool:                      # 覆盖：每个来源先拿一席
        if len(picked) >= limit:
            break
        if bucket(row) in counts:
            continue
        take(row)

    for row in pool:                      # 质量：剩下按名次填空，受上限约束
        if len(picked) >= limit:
            break
        if int(row["id"]) in picked_ids:
            continue
        if counts.get(bucket(row), 0) >= per_source_cap:
            continue
        take(row)

    for row in pool:                      # 兜底：别的来源没货了，就把席位用满
        if len(picked) >= limit:
            break
        if int(row["id"]) in picked_ids:
            continue
        if counts.get(bucket(row), 0) >= per_source_cap:
            cap_broken = True  # 软上限被打破 —— 让前端看到这次选集失衡
        take(row)

    picked.sort(key=lambda r: index[int(r["id"])])
    return picked[:limit], cap_broken


def pick_feed(date: datetime, limit: int = 12) -> list[dict]:
    """What today's briefing should actually read out.

    Primary: articles ingested in the last 24h and already classified, best
    rank_score first. Backfill: recent rows the briefing has not read yet, so
    a quiet ingestion day still produces a full briefing. Then the seats are
    spread across sources, so one busy fetcher cannot fill the whole briefing.
    """
    since, until = window_bounds(date)
    briefed = briefed_ids_before(date)
    cap = max(BRIEFING_FETCH_CAP, limit)
    primary = _fetch(cap=cap, since=since, until=until)
    backfill: list[dict] = []
    if len(primary) < cap:
        # 显式把窗口下限定到 primary 的起点：两池子真不重叠，merge 阶段
        # 才不会因重复计数把「单一来源上限 0.5」悄悄放宽。
        backfill = _fetch(cap=cap,
                          since=until - timedelta(days=BRIEFING_BACKFILL_DAYS),
                          until=since)
    pool = merge_picks(primary, backfill, briefed, cap)
    # 按来源家族均衡：两个 dev.to source 名不能合起来吃掉 10/12 个席位。
    out, cap_broken = balance_by_source(pool, limit, family_of=source_family)
    # 软上限被打破 → 把 0.5 这条约定的不守，在 UI 上明确告知读者。
    if cap_broken:
        for r in out:
            r["_cap_broken"] = True
    return out


# ----- Host script (chat LLM) -----

_HOST_SYSTEM = """你是「雷达早报」的中文播报主持人。用户给你一份今日精选文章列表（已按推荐度排序），请写一段连贯的中文播报稿，适合朗读。

【风格】记者播报，参考新华社科技频道播音：
- 开头一句打招呼 + 今日条数，不要过度客套；不写"亲爱的听众朋友们"。
- 每篇文章用「第一条 / 第二条 ……」或「第一条，标题是……重点是……（一句话）」，避免长描述。
- 顺序与输入一致，不要重新挑选。
- **整篇必须是中文朗读稿**：标题若是英文，用中文转述它的意思，不要照读英文标题、不要整句英文；
  产品名与通用缩写（SAP、HANA、BTP、JSON、CLI 等）可以保留原文，其余一律用中文表达。
- 不读 URL、不读文件路径、不读代码片段（如 .git/config、mcp__lab、SKILL.md 这类写法请改用中文说明）。
- 不引用未在输入中出现的数字、版本号、价格。
- 不要评论输入材料是否完整、是否被截断、摘要是否太短；只按给到的信息播报。
- 结尾一句简短的收束（"以上就是今天的早报，祝顺利"），不要总结、不要建议。

【输出】只输出播报稿正文本身。不要输出思考过程、不要解释你的取舍、不要任何英文规划文字。
不要 markdown、不要条目符号、不要"播报稿："这类前缀。

【长度】中文约 {max_chars} 字以内，过长会被打断。"""


_HOST_RETRY = """上一次的输出不合格（可能只有思考过程，或混入了英文整句 / URL / markdown）。
请重新输出，直接给中文播报稿正文：不要思考过程，不要英文整句，不要 URL，不要条目符号。"""


_HOST_USER_TMPL = """今天的精选（{n} 条，按推荐度排序）：

{items}

请输出播报稿正文（纯中文文本，不要 JSON、不要 markdown 标题）："""


def _item_line(it: dict, idx: int) -> str:
    title = (it.get("title") or "").strip()
    cat = (it.get("category") or "").strip()
    aud = it.get("audience_tags") or []
    if isinstance(aud, str):
        try:
            aud = json.loads(aud)
        except Exception:
            aud = [aud]
    aud_str = "、".join([a for a in aud if a]) if aud else ""
    summary_zh = (it.get("summary_zh") or it.get("summary") or "").strip()
    summary_zh = re.sub(r"\s+", " ", summary_zh)[:280]
    pieces = [f"[{idx}] {title}", f"    类别: {cat or '未分类'}"]
    if aud_str:
        pieces.append(f"    受众: {aud_str}")
    if summary_zh:
        pieces.append(f"    摘要: {summary_zh}")
    return "\n".join(pieces)


def strip_think(raw: str) -> str:
    """Return only the answer part of a MiniMax response.

    Legacy MiniMax-M3 answers inlined a `<think>` reasoning block before the
    answer; MiniMax-M3.1-Flash instead returns reasoning separately from the
    chat-completions `content`, so this is now a defensive guard. It still
    matters for the legacy shape: an unclosed block means `max_tokens` ran out
    inside the reasoning and there is no answer at all — return "" so the
    caller retries instead of reading the reasoning out loud (which is exactly
    what shipped on 2026-10-12: the mp3 opened with the model's English
    planning notes).
    """
    text = raw or ""
    if "<think>" not in text:
        return text.strip()
    if "</think>" in text:
        return text.rsplit("</think>", 1)[1].strip()
    return ""


def cjk_ratio(text: str) -> float:
    """Share of Chinese among Chinese + Latin letters (1.0 = all Chinese)."""
    cjk = len(re.findall(r"[\u4e00-\u9fff]", text or ""))
    latin = len(re.findall(r"[A-Za-z]", text or ""))
    total = cjk + latin
    return cjk / total if total else 0.0


def prepare_script(raw: str) -> str:
    """Turn a raw model answer into the text that will be read aloud."""
    text = strip_think(raw)
    text = re.sub(r"<think[^>]*>|</think>", "", text)          # 残留标签
    text = re.sub(r"https?://\S+", "", text)                   # URL 不朗读
    text = re.sub(r"^\s*(?:播报稿|主持稿)\s*[:：]\s*", "", text)
    text = re.sub(r"^```[A-Za-z]*\s*|\s*```$", "", text)
    text = re.sub(r"^\s*[-*•]\s*", "", text, flags=re.MULTILINE)  # 条目符号
    text = re.sub(r"[ \t]+", " ", text)
    return text.strip()


def script_problem(text: str) -> str | None:
    """Why this script must not be read aloud, or None when it is fine.

    Hard failures only. A script that merely ends without punctuation is
    truncated, not wrong — that is logged as a warning rather than failing the
    day's briefing.
    """
    body = (text or "").strip()
    if not body:
        return "空文稿（只有思考过程，或模型没给正文）"
    if "<think" in body or "think>" in body:
        return "仍残留 think 标签"
    ratio = cjk_ratio(body)
    if ratio < HOST_SCRIPT_MIN_CJK_RATIO:
        return f"中文占比过低（{ratio:.0%}），像是没转成中文"
    return None


def render_host_script(feed: list[dict]) -> str:
    """Ask the chat LLM to compose a connected spoken script from the feed.

    Uses the same OpenAI client + model as the classify stage so any prompt-
    cache (Anthropic-compat path) keeps warming. The thinking depth comes from
    `LLM_THINKING_EFFORT` (default max); the answer is still stripped of a
    legacy `<think>` block and checked for Chinese-ness; a script that fails is
    regenerated once and then raises, so a broken mp3 never ships.
    """
    if not feed:
        raise BriefingAudioError("feed 为空，无内容可生成")
    items_block = "\n\n".join(_item_line(it, i + 1) for i, it in enumerate(feed))
    client = OpenAI(base_url=settings.llm_base_url, api_key=settings.llm_api_key)

    problem: str | None = None
    for attempt in range(1, HOST_SCRIPT_ATTEMPTS + 1):
        messages = [
            {"role": "system",
             "content": _HOST_SYSTEM.format(max_chars=HOST_SCRIPT_MAX_CHARS)},
            {"role": "user",
             "content": _HOST_USER_TMPL.format(n=len(feed), items=items_block)},
        ]
        if attempt > 1:
            messages.append({"role": "user", "content": _HOST_RETRY})
        resp = client.chat.completions.create(
            model=CHAT_MODEL,
            messages=messages,
            temperature=0.4,
            max_tokens=HOST_SCRIPT_MAX_TOKENS,
            # Thinking depth ("思考深度"); thinking tokens count toward max_tokens.
            **settings.openai_reasoning_extra_body(),
        )
        raw = resp.choices[0].message.content or ""
        text = prepare_script(raw)
        problem = script_problem(text)
        if problem is None:
            if not text.endswith(("。", "！", "？", "…", "”", ")")):
                print(f"[briefing-audio] 警告：文稿疑似被截断（结尾 {text[-12:]!r}）",
                      file=sys.stderr, flush=True)
            print(f"[briefing-audio] 文稿 OK：{len(text)} 字，中文占比 {cjk_ratio(text):.0%}",
                  file=sys.stderr, flush=True)
            return text
        print(f"[briefing-audio] 文稿不合格（第 {attempt}/{HOST_SCRIPT_ATTEMPTS} 次）：{problem}",
              file=sys.stderr, flush=True)
    raise BriefingAudioError(f"文稿生成不合格：{problem}")


# ----- TTS -----

def _chunk_script(script: str, max_chars: int = TTS_PER_CHUNK_CHARS) -> list[str]:
    """按中文标点优先切分长文，确保每片不超过 max_chars。

    切点优先级：句号 > 逗号 > 顿号 > 空格 > 硬切。优先保留断句完整。
    """
    s = re.sub(r"\s+", " ", script).strip()
    if not s:
        return []
    if len(s) <= max_chars:
        return [s]
    chunks: list[str] = []
    buf = ""
    i = 0
    while i < len(s):
        c = s[i]
        buf += c
        if len(buf) >= max_chars:
            # 在当前 buf 中找最近的优先标点回退；中文稿里"全角逗号"才是主力，
            # 半角逗号永远找不到 → 退化成硬切，TTS 念出来断句生硬。
            cut = max(buf.rfind("。"), buf.rfind("！"), buf.rfind("？"),
                      buf.rfind("；"), buf.rfind("，"), buf.rfind(","))
            if cut < max_chars // 2:
                # 没有合适句末标点 → 用顿号 / 空格
                cut = max(buf.rfind("、"), buf.rfind(" "))
            if cut <= 0:
                cut = len(buf)  # 硬切
            chunks.append(buf[:cut + 1].strip())
            buf = buf[cut + 1:]
        i += 1
    if buf.strip():
        chunks.append(buf.strip())
    return [c for c in chunks if c]


def _tts_one_chunk(chunk: str, idx: int) -> bytes:
    """同步合成单段音频。失败抛 TTS_quotaError 或其他。

    走非流式 (`stream: false`)。**`data.audio` 字段是 hex 编码的 mp3 字节流**
    （不是 base64！）—— 第一段 head 是 `ID3\\x04...` + 完整 ID3v2 标签 + 帧
    流。同样的 chunk 拼接后用 `b"".join()` 即可被 FFmpegDemuxer 解析（已验证：
    `MediaError.code=4` 错误就是这里，hex 替换 base64 后立刻可播）。

    TTS v2 单次 text 上限 10000 字符，主持稿限 4500 字，单片断 500 字远低于上限。
    """
    payload = {
        "model": TTS_MODEL,
        "text": chunk,
        "stream": False,
        "voice_setting": {
            "voice_id": TTS_VOICE_ID,
            "speed": TTS_SPEED,
            "vol": 1.0,
            "pitch": 0,
        },
        "audio_setting": {
            "format": TTS_AUDIO_FORMAT,
            "sample_rate": TTS_SAMPLE_RATE,
        },
    }
    last_exc: Exception | None = None
    for attempt in range(TTS_RETRY + 1):
        try:
            r = requests.post(
                TTS_BASE_URL,
                headers={
                    "Authorization": f"Bearer {settings.llm_api_key}",
                    "Content-Type": "application/json",
                },
                json=payload,
                timeout=120,
            )
            if r.status_code == 402:
                raise TTSQuotaError(f"TTS 402: {r.text[:200]}")
            if r.status_code == 429:
                if attempt < TTS_RETRY:
                    time.sleep(2 + attempt * 2)
                    continue
                raise BriefingAudioError(f"TTS 429: {r.text[:200]}")
            r.raise_for_status()
            data = r.json()
            audio_hex = (data.get("data") or {}).get("audio") or ""
            if not audio_hex:
                raise BriefingAudioError(f"TTS 返回无 audio 字段: {r.text[:200]}")
            try:
                return bytes.fromhex(audio_hex)
            except ValueError as e:
                # 兜底：万一服务端切到 base64
                try:
                    return base64.b64decode(audio_hex)
                except Exception:
                    raise BriefingAudioError(f"TTS chunk {idx} 解码失败: {e}") from e
        except (requests.RequestException, ValueError) as e:
            last_exc = e
            if attempt < TTS_RETRY:
                time.sleep(2 + attempt * 2)
                continue
            raise BriefingAudioError(f"TTS chunk {idx} 失败: {e}") from e
    raise BriefingAudioError(f"TTS chunk {idx} 失败: {last_exc}")


def strip_id3v2(blob: bytes) -> bytes:
    """Drop a leading ID3v2 tag, return the bare mp3 frame stream.

    Each T2A v2 chunk is a **complete mp3 file** — 10-byte ID3v2 header +
    syncsafe size + tag body (MiniMax puts an `AIGC` watermark in there) +
    frames. Concatenating them raw leaves an ID3 tag in the middle of the
    finished file, and players that treat an embedded ID3 as a new stream
    (iOS Safari most visibly) stop after the first chunk. So keep exactly one
    tag — chunk 1's — and strip the rest.

    Only the *leading* tag is removed: an `ID3` byte sequence inside frame
    data is audio, not a tag.
    """
    if len(blob) < 10 or blob[:3] != b"ID3":
        return blob
    # Syncsafe integer: 4 × 7 bits, high bit of each byte must be 0.
    size = ((blob[6] & 0x7F) << 21) | ((blob[7] & 0x7F) << 14) \
         | ((blob[8] & 0x7F) << 7) | (blob[9] & 0x7F)
    end = 10 + size
    if end >= len(blob):
        return blob  # malformed / tag-only blob: better to keep it than to empty it
    return blob[end:]


def strip_xing_from_chunk(blob: bytes) -> bytes:
    """Zero the `frames` field of any Xing VBR header embedded in `blob`.

    FFmpeg (used by T2A v2 to wrap its mp3) writes a Xing header at the start
    of each chunk's audio stream declaring that chunk's own frame count.
    Concatenating chunks raw keeps six of these headers — iOS Safari, Android
    WebView and macOS QuickTime trust the **first** Xing header and report
    `duration ≈ chunk_0_frames × 1152 / 32000`. The actual file is fine
    (~405 s for today's 12-item briefing), but the user-facing timeline
    shows "1:14" and the player stops at that point. Desktop Chromium scans
    every frame and reports the real duration, which is why this only
    surfaced on phones.

    We don't *delete* the Xing bytes — the side info + LAME extension after
    them are real audio data and we can't tell them apart from the Xing tag
    itself without parsing the flag bits. The `frames` field is 4 bytes big
    endian at offset 8 from the marker, and zeroing it forces every common
    mp3 demuxer to fall back to scanning the actual frames. The other Xing
    fields — bytes, TOC, VBR scale — are advisory and harmless when wrong.
    """
    marker = b"Info"  # CBR chunks from T2A v2 use "Info"; VBR uses "Xing"
    needle = b"Xing"  # both markers share the same body layout
    for m in (marker, needle):
        idx = blob.find(m)
        if idx < 0:
            continue
        # Marker (4) + flags (4) + frames (4). Length is fixed; zero frames.
        # We never touch bytes/TOC/VBR-scale because the player only trusts
        # the frame count for duration.
        frames_field = idx + 8
        if frames_field + 4 <= len(blob):
            blob = blob[:frames_field] + b"\x00\x00\x00\x00" + blob[frames_field + 4:]
    return blob


def patch_first_xing(blob: bytes, total_frames: int, total_bytes: int) -> bytes:
    """Rewrite the first Xing header's `frames` and `bytes` fields.

    The leading Xing header is what demuxers read first; rewriting it to
    describe the whole concatenated stream keeps the CBR hint intact while
    giving the correct duration. `total_bytes` is the audio stream size
    (excluding the ID3v2 tag).
    """
    for m in (b"Info", b"Xing"):
        idx = blob.find(m)
        if idx < 0:
            continue
        flags = int.from_bytes(blob[idx + 4:idx + 8], "big")
        ofs = idx + 8
        if flags & 1:  # FRAMES field present
            blob = (blob[:ofs]
                    + total_frames.to_bytes(4, "big")
                    + blob[ofs + 4:])
            ofs += 4
        if flags & 2:  # BYTES field present
            blob = (blob[:ofs]
                    + total_bytes.to_bytes(4, "big")
                    + blob[ofs + 4:])
        return blob
    return blob


def synth_script(script: str) -> tuple[bytes, int]:
    """Return (mp3_bytes, chunk_count).

    Every chunk comes back from T2A v2 as a standalone mp3 (own ID3v2 tag +
    Xing header + frames). Concatenating them raw leaves six Xing headers
    lying about the duration, and iOS Safari trusts the first one and stops
    at chunk 0 (~1/5 of the file). So:
      1. Keep chunk 0's ID3v2 + Xing header (the demuxer reads it first).
      2. Rewrite that Xing header's `frames`/`bytes` fields to describe the
         whole stream, so the reported duration matches reality.
      3. Strip every other chunk's ID3v2 and zero the rest of the Xing
         headers' `frames` field (defensive — `strip_id3v2` already kills
         their tag frames, but the markers survive inside side-info bytes).

    Frames are the same bitrate/sample rate by construction, so a plain
    `b"".join` of the resulting frame streams is a valid mp3.
    """
    chunks = _chunk_script(script)
    if not chunks:
        raise BriefingAudioError("主持稿为空，无法合成")
    blobs: dict[int, bytes] = {}
    with ThreadPoolExecutor(max_workers=TTS_PARALLEL,
                            thread_name_prefix="briefing-tts") as ex:
        futs = {ex.submit(_tts_one_chunk, c, i): i for i, c in enumerate(chunks)}
        for fut in as_completed(futs):
            i = futs[fut]
            blobs[i] = fut.result()
    ordered = [blobs[i] for i in range(len(chunks))]

    # Strip the embedded ID3v2 from chunks 1..N and kill any leftover Xing
    # markers inside their audio bytes. Chunk 0 keeps its ID3 + Xing; we'll
    # patch the Xing totals below.
    head = ordered[0]
    tail_parts = [strip_id3v2(b) for b in ordered[1:]]
    tail_parts = [strip_xing_from_chunk(b) for b in tail_parts]
    tail = b"".join(tail_parts)

    # 128 kbps / 32 kHz / mono → every frame is exactly 576 bytes.
    frame_bytes = (144 * TTS_BITRATE_KBPS * 1000 // TTS_SAMPLE_RATE)
    total_frames = (len(head) + len(tail)) // frame_bytes
    audio_bytes = len(head) + len(tail) - 10  # leading ID3v2 header
    head = patch_first_xing(head, total_frames, audio_bytes)

    return head + tail, len(chunks)


# ----- Cache file I/O -----

def briefing_paths(date_str: str) -> tuple[Path, Path, Path]:
    """Return (mp3_path, meta_path, tmp_path) for a date string (YYYY-MM-DD)."""
    BRIEFING_DIR.mkdir(parents=True, exist_ok=True)
    mp3 = BRIEFING_DIR / f"{date_str}.mp3"
    meta = BRIEFING_DIR / f"{date_str}.json"
    tmp = BRIEFING_DIR / f"{date_str}.mp3.tmp"
    return mp3, meta, tmp


def script_path(date_str: str) -> Path:
    """`<date>.txt` — the spoken script, kept so the text can be read/checked.

    Before this existed the only trace of what the mp3 said was a character
    count, so a script full of the model's own `<think>` reasoning could ship
    unnoticed (it did, on 2026-10-12).
    """
    BRIEFING_DIR.mkdir(parents=True, exist_ok=True)
    return BRIEFING_DIR / f"{date_str}.txt"


def script_text(date_str: str) -> dict:
    """The script as text: what the audio actually says, in Chinese."""
    path = script_path(date_str)
    if not path.exists():
        return {"date": date_str, "available": False, "chars": 0, "text": ""}
    text = path.read_text(encoding="utf-8")
    return {"date": date_str, "available": True, "chars": len(text), "text": text}


@dataclass
class BriefingMeta:
    date: str
    generated_at: str
    feed_count: int
    model: str
    voice_id: str
    speed: float
    total_chars: int
    chunk_count: int
    audio_bytes: int
    host_script_chars: int
    feed_ids: list[int]
    # 选集规则标识。旧 meta 没有这个键 —— 必须带默认值，否则 load_meta 的
    # BriefingMeta(**json) 会在历史文件上抛 TypeError，音频会被判成「不存在」。
    selection: str = ""

    def to_dict(self) -> dict:
        return {
            "date": self.date,
            "generated_at": self.generated_at,
            "feed_count": self.feed_count,
            "model": self.model,
            "voice_id": self.voice_id,
            "speed": self.speed,
            "total_chars": self.total_chars,
            "chunk_count": self.chunk_count,
            "audio_bytes": self.audio_bytes,
            "host_script_chars": self.host_script_chars,
            "feed_ids": self.feed_ids,
            "selection": self.selection,
        }


def write_outputs(date_str: str, mp3: bytes, script: str,
                  feed: list[dict], chunk_count: int) -> BriefingMeta:
    mp3_path, meta_path, tmp_path = briefing_paths(date_str)
    tmp_path.write_bytes(mp3)
    tmp_path.replace(mp3_path)  # atomic
    # 文稿也落盘：音频说了什么，必须能读出来核对（而不是只有字数）。
    txt_path = script_path(date_str)
    txt_tmp = txt_path.with_suffix(".txt.tmp")
    txt_tmp.write_text(script, encoding="utf-8")
    txt_tmp.replace(txt_path)
    meta = BriefingMeta(
        date=date_str,
        generated_at=clock.iso(clock.now()),
        feed_count=len(feed),
        model=CHAT_MODEL,
        voice_id=TTS_VOICE_ID,
        speed=TTS_SPEED,
        total_chars=len(script),
        chunk_count=chunk_count,
        audio_bytes=len(mp3),
        host_script_chars=len(script),
        feed_ids=[int(it["id"]) for it in feed],
        selection=SELECTION_RULE,
    )
    meta_path.write_text(json.dumps(meta.to_dict(), ensure_ascii=False, indent=2))
    return meta


def load_meta(date_str: str) -> BriefingMeta | None:
    _, meta_path, _ = briefing_paths(date_str)
    if not meta_path.exists():
        return None
    try:
        return BriefingMeta(**json.loads(meta_path.read_text()))
    except Exception:
        return None


# ----- Top-level orchestration -----

def build_briefing_audio(date_str: str | None = None,
                         limit: int = 12,
                         force: bool = False) -> BriefingMeta | None:
    """Build (or rebuild) the briefing audio for `date_str`.

    If a meta+mp3 pair already exists and `force` is False, returns the
    existing meta (idempotent). Otherwise rebuilds from scratch and overwrites.
    """
    if date_str is None:
        date_str = clock.now().date().isoformat()

    mp3_path, _, _ = briefing_paths(date_str)
    if mp3_path.exists() and not force:
        existing = load_meta(date_str)
        if existing:
            return existing

    feed = pick_feed(clock.as_local(datetime.fromisoformat(date_str + "T00:00:00")),
                     limit=limit)
    if not feed:
        # 写一个空 meta，API 端返 200 + duration=0，前端展示「今日无内容可播」
        meta = BriefingMeta(
            date=date_str,
            generated_at=clock.iso(clock.now()),
            feed_count=0, model=CHAT_MODEL, voice_id=TTS_VOICE_ID,
            speed=TTS_SPEED, total_chars=0, chunk_count=0, audio_bytes=0,
            host_script_chars=0, feed_ids=[], selection=SELECTION_RULE,
        )
        _, meta_path, _ = briefing_paths(date_str)
        meta_path.write_text(json.dumps(meta.to_dict(), ensure_ascii=False, indent=2))
        return meta

    script = render_host_script(feed)
    audio_bytes, chunk_count = synth_script(script)
    return write_outputs(date_str, audio_bytes, script, feed, chunk_count)


def audio_status(date_str: str) -> dict | None:
    """Return meta if audio exists for the date, else None.

    The API uses this to decide between serving the MP3 and returning 404
    (which the UI treats as "音频未生成" — not a 5xx error).
    """
    mp3_path, _, _ = briefing_paths(date_str)
    if not mp3_path.exists():
        return None
    meta = load_meta(date_str)
    if meta is None:
        return None
    return {
        "available": True,
        "date": meta.date,
        "generated_at": meta.generated_at,
        "feed_count": meta.feed_count,
        "voice_id": meta.voice_id,
        "chunk_count": meta.chunk_count,
        "audio_bytes": meta.audio_bytes,
        "audio_path": str(mp3_path),
        "selection": meta.selection,
    }


# rough_duration_seconds = audio_bytes / _BYTES_PER_SEC，见文件顶部
# TTS_BITRATE_KBPS 的说明；粗一点够用，列表只用来读"大概几分钟"。


def list_history(limit: int = 60) -> list[dict]:
    """List cached briefings on disk, newest first.

    Source of truth is `<date>.mp3` existence under BRIEFING_DIR — a meta JSON
    without its mp3 (or vice versa) is skipped so the UI never links to audio
    it cannot serve. Each entry is the lightweight status payload the
    archive page needs (date, size, voice, ids); per-archive detail is on
    demand via `audio_status` + the archive-detail endpoint.
    """
    BRIEFING_DIR.mkdir(parents=True, exist_ok=True)
    items: list[dict] = []
    for meta_path in BRIEFING_DIR.glob("*.json"):
        date_str = meta_path.stem
        mp3_path = meta_path.with_suffix(".mp3")
        if not mp3_path.exists():
            continue
        try:
            meta = json.loads(meta_path.read_text())
        except Exception:
            continue
        size = mp3_path.stat().st_size
        items.append({
            "date": date_str,
            "generated_at": meta.get("generated_at"),
            "feed_count": int(meta.get("feed_count") or 0),
            "voice_id": meta.get("voice_id") or TTS_VOICE_ID,
            "model": meta.get("model") or CHAT_MODEL,
            "chunk_count": int(meta.get("chunk_count") or 0),
            "audio_bytes": size,
            "duration_seconds": int(round(size / _BYTES_PER_SEC)) if size else 0,
            "feed_ids": list(meta.get("feed_ids") or []),
        })
    items.sort(key=lambda x: x["date"], reverse=True)
    return items[:limit]


def feed_titles(feed_ids: list[int], limit: int | None = None) -> list[dict]:
    """Resolve feed_ids → [{id, title, source, category}] for the archive UI.

    Reads only articles that are still eligible — an archived briefing that
    cites a since-soft-deleted article still surfaces the title (the row is
    still in MySQL, just excluded from new views). The query is keyed on the
    PK so it stays cheap; caller is the archive page, which calls it once
    per cached briefing.

    `limit` is None by default: a 早报 is ≤12 条, and cutting it to 5 in the
    name of saving bytes meant the opening tab of a 12-item briefing could
    never be read.
    """
    if not feed_ids:
        return []
    ids = [int(i) for i in feed_ids if i is not None]
    if not ids:
        return []
    rows = []
    with mysql_session() as s:
        from sqlalchemy import bindparam
        stmt = text(
            "SELECT id, title, source, category "
            "FROM articles WHERE id IN :ids"
        ).bindparams(bindparam("ids", expanding=True))
        result = s.execute(stmt, {"ids": ids}).fetchall()
        for r in result:
            rows.append({
                "id": int(r.id),
                "title": r.title,
                "source": r.source,
                "category": r.category,
            })
    # Preserve the briefing's authored order so the UI shows the actual播报顺序
    by_id = {row["id"]: row for row in rows}
    ordered = [by_id[i] for i in ids if i in by_id]
    return ordered if limit is None else ordered[:limit]