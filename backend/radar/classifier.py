"""LLM classifier with Anthropic-compat prompt-cache support.

Outputs 4 dimensions: development_value / novelty / usefulness / recommendation.
Each 0.0-1.0. Plus a short category label.

Two backends:
- Anthropic (default when LLM_USE_ANTHROPIC_CACHE=1): system prompt cached
  via cache_control:ephemeral, ~80% input cost discount on cache hits.
- OpenAI (fallback): original OpenAI-compatible path. No cache.

Cache TTL on MiniMax is 5 min — within that window, repeat calls with the
same system prompt reuse the cached prefix.

Token Plan quota: MiniMax Token Plan has a 5-hour rolling window. When the
quota is exhausted, MiniMax returns error code 2056 ("Token Plan usage window
exceeded"). We detect this, raise QuotaExhaustedError, and persist the
exhaustion to a state file so subsequent jobs / backfill scripts can refuse
to start rather than waste 5 hours retrying.
"""
from __future__ import annotations

import hashlib
import json
import re
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from pydantic import BaseModel, Field
from openai import OpenAI
from tenacity import retry, stop_after_attempt, wait_exponential, retry_if_exception_type
from .config import settings
from . import clock
from . import throttle


# MiniMax Token Plan error codes:
#   2056: 5h rolling window exhausted (long — wait full 5h)
#   2057: weekly window exhausted (long — wait days)
#   2062: RPM/TPM rate-limit on Token Plan (short — wait ~seconds)
#   2067: plan-wide usage cap reached — HTTP 402 insufficient_balance_error,
#         "当前已达到 Token Plan 用量上限 … 请升级 Token Plan 套餐，或购买积分"
#         (2026-10-11: unknown codes cost us ~40 doomed requests per timer run,
#         because nothing was persisted and /api/quota kept saying "fine")
QUOTA_ERROR_CODES = ("2056", "2057", "2062", "2067")
QUOTA_STATE_PATH = Path(settings.sqlite_path.parent / "quota_state.json")
RATE_LIMIT_BACKOFF_SECONDS = 30  # 2062: short cooldown before next request


class SuspectedThrottleError(ValueError):
    """The model answered with nothing, or with reasoning only.

    MiniMax-M3 does this under load (and when the Token Plan window is nearly
    spent) instead of returning an error: `finish_reason=stop`, empty content,
    or a `<think>…</think>` block that never reaches the JSON. It is *not* a
    property of the article, so the caller backs off and retries instead of
    recording a per-article failure — one overloaded minute used to turn into N
    failed articles and N immediate retries.
    """


class QuotaExhaustedError(Exception):
    """Raised when MiniMax Token Plan quota (5h or weekly window) is exhausted.

    Carries the reset time so callers can decide to wait, refuse, or fall back.
    """

    def __init__(self, code: str, message: str, reset_at: datetime, kind: str = "5h"):
        super().__init__(f"Quota exhausted ({kind}, code={code}): {message}; resets at {reset_at.isoformat()}")
        self.code = code
        self.kind = kind  # "5h" | "weekly" | "plan" | "rate_limit"
        self.reset_at = reset_at


def _detect_quota_error(exc: Exception) -> QuotaExhaustedError | None:
    """Inspect an OpenAI SDK exception body for a Token Plan quota/limit code.

    2056/2057 are long-window exhaustion (hours-to-days): we persist state and refuse.
    2067 is the plan-wide usage cap (402): nothing is left in the plan, and only a
    top-up or an upgraded plan lifts it — persist too, so callers stop hammering.
    2062 is a short RPM/TPM rate-limit: caller should back off briefly, not refuse.
    """
    body = getattr(exc, "body", None)
    msg = ""
    if isinstance(body, dict):
        # Error envelope: {"type":"error","error":{"type":"...","message":"...(NNNN)"},"http_code":NNN}
        err = body.get("error") if isinstance(body.get("error"), dict) else None
        msg = (err or body).get("message", "") if err else body.get("message", "")
    msg = msg or str(exc)
    m = re.search(r"\((20(56|57|62|67))\)", msg)
    if not m:
        return None
    code = m.group(1)
    if code == "2062":
        # Short rate-limit; reset_at is "now + 30s" — not a long-window exhaustion.
        reset_at = clock.now() + timedelta(seconds=RATE_LIMIT_BACKOFF_SECONDS)
        return QuotaExhaustedError(code, msg[:200], reset_at, "rate_limit")
    if code == "2067":
        # A plan cap, not a window: the next fixed boundary is only a *retry*
        # point, not a promise. read_quota_state() drops the flag there and the
        # pipeline tries again; if the plan is still capped it re-persists.
        return QuotaExhaustedError(code, msg[:200], next_quota_reset(), "plan")
    kind = "weekly" if code == "2057" else "5h"
    if kind == "5h":
        # Token Plan 5h windows reset on fixed Beijing-time boundaries.
        reset_at = next_quota_reset()
    else:
        reset_at = clock.now() + timedelta(hours=168)
    return QuotaExhaustedError(code, msg[:200], reset_at, kind)


def next_quota_reset(now: datetime | None = None) -> datetime:
    """Next Token Plan reset boundary, timezone-aware in Beijing time.

    The plan resets at 00:00 / 05:00 / 10:00 / 15:00 / 20:00 Beijing time
    (``settings.quota_reset_hours`` / ``clock.tz()``), not 5h after we happened
    to notice. Pass an aware or naive datetime as `now`; naive is read as
    Beijing wall clock.
    """
    local_now = clock.as_local(now) if now is not None else clock.now()
    hours = sorted({h % 24 for h in settings.quota_reset_hours}) or [0, 5, 10, 15, 20]
    for h in hours:
        candidate = local_now.replace(hour=h, minute=0, second=0, microsecond=0)
        if candidate > local_now:
            return candidate
    return (local_now + timedelta(days=1)).replace(
        hour=hours[0], minute=0, second=0, microsecond=0)


def read_quota_state() -> dict | None:
    """Returns the persisted quota-exhaustion state, or None if not exhausted.
    Auto-clears the state if reset_at has passed.
    """
    if not QUOTA_STATE_PATH.exists():
        return None
    try:
        data = json.loads(QUOTA_STATE_PATH.read_text())
        # Legacy files stored a naive UTC instant; clock.parse_legacy_utc
        # upgrades both shapes to an aware Beijing datetime.
        reset_at = clock.parse_legacy_utc(data["reset_at"])
        if reset_at is None or clock.now() >= reset_at:
            QUOTA_STATE_PATH.unlink(missing_ok=True)
            return None
        return data
    except Exception:
        return None


def write_quota_state(code: str, kind: str, reset_at: datetime, message: str) -> None:
    QUOTA_STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = QUOTA_STATE_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps({
        "code": code,
        "kind": kind,
        "reset_at": clock.iso(reset_at),
        "reset_at_utc": clock.as_local(reset_at).astimezone(timezone.utc).isoformat(),
        "message": message[:500],
        "detected_at": clock.iso(clock.now()),
    }, indent=2))
    tmp.replace(QUOTA_STATE_PATH)


def clear_quota_state() -> None:
    QUOTA_STATE_PATH.unlink(missing_ok=True)


def extract_balanced_json(text: str) -> str | None:
    """Return a balanced {...} substring from `text`, or None if no balanced
    object found. Handles nested braces and strings (including escaped quotes).
    Strips ```` ```json ```` style fences first if present.
    """
    if not text:
        return None

    def _balanced(start: int) -> str | None:
        if start >= len(text) or text[start] != "{":
            return None
        depth = 0
        i = start
        in_str = False
        escape = False
        while i < len(text):
            c = text[i]
            if in_str:
                if escape:
                    escape = False
                elif c == "\\":
                    escape = True
                elif c == '"':
                    in_str = False
            else:
                if c == '"':
                    in_str = True
                elif c == "{":
                    depth += 1
                elif c == "}":
                    depth -= 1
                    if depth == 0:
                        return text[start:i+1]
            i += 1
        return None

    # Try fenced ``` block first
    import re as _re
    fence_open = _re.search(r"```(?:json)?\s*\{", text, flags=_re.IGNORECASE)
    if fence_open:
        candidate = _balanced(fence_open.end() - 1)
        if candidate:
            return candidate

    # Then any balanced {...} from the first "{" onward
    i = text.find("{")
    while i >= 0:
        candidate = _balanced(i)
        if candidate:
            return candidate
        i = text.find("{", i + 1)
    return None


class ClassifyResult(BaseModel):
    # ----- Core 4-dim scores (kept for back-compat with the README/older UI)
    development_value: float = Field(ge=0, le=1, description="技术/开发参考价值")
    novelty_llm: float = Field(ge=0, le=1, description="新颖性（LLM 主观判断，与 embedding 相似度合成为 novelty_signal）")
    usefulness: float = Field(ge=0, le=1, description="实际可用性")
    recommendation: float = Field(ge=0, le=1, description="综合推荐度")

    # ----- v3 attention / audience / cluster (the new "关注度" axis)
    # attention_score: how visually + mentally engaging this piece feels.
    # Distinct from usefulness: a listicle can be low on usefulness but very
    # attention-grabbing, and a deep tutorial can be the opposite.
    attention_score: float = Field(ge=0, le=1, description="关注度，0-1，独立于 usefulness")
    # audience_tags: free-form 1-3 labels for "who would care".
    audience_tags: list[str] = Field(
        default_factory=list,
        description="1-3 个受众标签（自由文本），如 ['junior backend', 'S/4 consultant']",
    )
    # cluster_hint: a stable key that identifies the "thing this article is
    # about" so we can group siblings. LLM picks it; clusterer.py unifies it
    # into real cluster rows. Examples: 'sap-note-1234567', 'gh-issue-openai/...',
    # 'product-sap-joule'.
    cluster_hint: str = Field(default="", description="聚类提示键（同对象文章的共同 key）")

    # ----- Jev Choice primitive (unchanged)
    category: str = Field(description="短分类标签（category_options 中概率最高者）")
    # What the model literally answered, before `_normalize_fields` snapped it to
    # CATEGORY_ENUM. Label drift ("News" → "News-Update", "Invalid" → "Other") is
    # a product decision, but it cannot even be *measured* without keeping the
    # raw value — see scripts/category_drift.py.
    category_raw: str = Field(default="", description="模型原始分类标签（未做枚举映射）")
    category_options: list[dict[str, Any]] = Field(
        default_factory=list,
        description="候选类别+概率列表，shape: [{category, probability}]，按概率降序",
    )
    confidence: float = Field(
        ge=0, le=1, default=0.0,
        description="从 category_options 概率分布的熵反推的置信度：1-集中, 0-均匀",
    )

    # ----- Narrative
    rationale: str = Field(default="", description="一句话理由")
    summary: str = Field(default="", description="2-3 句中文总结，< 200 字")
    # The structured extraction of the original body. Produced by the *same*
    # call as the classification: feeding the body twice (once for a digest,
    # once for scores) doubles the Token Plan cost for identical input.
    content_summary: str = Field(
        default="",
        description="原文提取（摘要/要点/适合），正文不可用时留空；< 1200 字",
    )

    # Legacy alias
    reason: str | None = Field(default=None, exclude=True)
    novelty: float | None = Field(default=None, exclude=True,
                                  description="v2 别名：与 novelty_llm 相同")


# Stable prefix: prompt-cache friendly. Anything that changes per-call (article
# body) is appended in the user message, so the system prompt prefix stays
# identical across calls — that's what makes the cache hit.
CATEGORY_ENUM: list[str] = [
    "AI-Agent",         # AI 代理、Agent 编排
    "LLM-Foundation",   # 大模型本身、训练、评测
    "RAG-Knowledge",    # RAG、向量库、知识库
    "Integration",      # 系统集成、API、MCP
    "SAP-AI",           # SAP BTP AI、Joule、Business AI
    "SAP-ERP",          # SAP S/4HANA、FI/CO/MM 等业务模块
    "SAP-Platform",     # SAP BTP、Steampunk、技术栈
    "Vibe-Coding",      # AI 编程、Cursor/Copilot/Claude Code 工作流
    "Tutorial",         # 手把手教程、step-by-step
    "Best-Practice",    # 最佳实践、经验总结
    "News-Update",      # 产品发布、版本更新、官方公告
    "Analysis",         # 行业分析、趋势评论
    "Career-Development", # 职业发展、面试、学习路径
    "Other",             # 以上都不太合适
]


JSON_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "development_value": {"type": "number", "minimum": 0, "maximum": 1},
        "novelty_llm":      {"type": "number", "minimum": 0, "maximum": 1},
        "usefulness":        {"type": "number", "minimum": 0, "maximum": 1},
        "recommendation":    {"type": "number", "minimum": 0, "maximum": 1},
        "attention_score":   {"type": "number", "minimum": 0, "maximum": 1},
        "audience_tags": {
            "type": "array",
            "items": {"type": "string", "maxLength": 64},
            "minItems": 1, "maxItems": 3,
        },
        "cluster_hint":      {"type": "string", "maxLength": 128},
        "category":          {"type": "string", "maxLength": 64},
        "category_options": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "category": {"type": "string"},
                    "probability": {"type": "number", "minimum": 0, "maximum": 1},
                },
                "required": ["category", "probability"],
            },
        },
        "rationale": {"type": "string", "maxLength": 200},
        "summary":   {"type": "string", "maxLength": 600},
        "content_summary": {"type": "string", "maxLength": 1600},
    },
    "required": [
        "development_value", "novelty_llm", "usefulness", "recommendation",
        "attention_score", "audience_tags", "cluster_hint",
        "category", "category_options", "rationale", "summary",
        "content_summary",
    ],
    "additionalProperties": False,
}


# Keep the static header (everything before the article) identical across calls
# so the prompt cache hit rate stays high. The article body is appended to the
# user message, not the system prompt.
SYSTEM_PROMPT = f"""你是一个技术内容评估助手。对一篇文章从「读者会怎么看、值不值得读」出发，给出多维评分。

【核心 4 维评分（0-1）】
- development_value: 技术/开发参考价值（能不能拿来写代码）
- novelty_llm: 与常见内容的差异度（仅主观判断；embedding 相似度另算）
- usefulness: 实际可用性，能拿来做事的程度
- recommendation: 综合推荐度

【新增：关注度 & 受众 & 聚类】
- attention_score: 这篇文章「吸睛」的程度（0-1，独立于 usefulness）。
  列表、对比、踩坑、争议、突发新闻等题材通常高；长篇综述、API 参考手册通常低。
  重点是「读者会不会点开读完它」，而不是「它有没有用」。
- audience_tags: 1-3 个标签，描述"谁最想读"。例如 ["junior backend", "S/4 consultant", "agent builder"]。短标签、中文或英文都行，但保持简短。

- cluster_hint: 一个稳定 key，用来把"讲同一个事/同一个产品/同一个 issue/同一份 SAP note"的文章聚合到一起。
  规则：
    * 如果是某个 SAP note / KBA / GitHub issue / release tag → 用其官方 ID 或规范化 key，例如 "sap-note-1234567"、"gh-openai/gpt-4-1234"、"release-sap-joule-2026-10"
    * 如果是某个产品/主题的通用讨论 → 用 "topic-<product-or-topic>"，例如 "topic-rag"、"topic-sap-btp"
    * 如果是孤立的、没信息 → 用 "misc-<title-3-keywords-slug>"
  同一对象的不同文章应给同一个 cluster_hint。

【类别候选（必须从此 cat 列表选择一个）】
{', '.join(CATEGORY_ENUM)}

【输出格式】严格按 JSON 输出，禁止其他文字：
{{
  "development_value": 0.0-1.0,
  "novelty_llm": 0.0-1.0,
  "usefulness": 0.0-1.0,
  "recommendation": 0.0-1.0,
  "attention_score": 0.0-1.0,
  "audience_tags": ["标签1", "标签2"],
  "cluster_hint": "stable-key-here",
  "category": "概率最高的候选类别字符串",
  "category_options": [
    {{"category": "类别1", "probability": 0.0-1.0}},
    {{"category": "类别2", "probability": 0.0-1.0}},
    ...
  ],
  "rationale": "一句话理由（不超过 30 字）",
  "summary": "2-3 句中文总结，< 200 字",
  "content_summary": "原文提取：摘要：…\\n要点：\\n- …\\n- …\\n适合：…（正文不可用时填空字符串）"
}}

输出要精简：category_options 最多 3 项，rationale 一句话，content_summary 要点 2-5 条。

【重要规则】
- 不要用 markdown 代码块包裹，不要解释，不要分多行。
- category_options 数组的概率总和必须约等于 1.0（允许 ±0.05 误差）。
- 至少给出 2 个候选类别，最高概率的不应超过 0.85（除非文章非常明确属于某类）。
- summary 要写"这篇文章讲了什么、为什么值得/不值得读"，不要复述标题。
- content_summary 是对**正文**的提取，供人快速判断价值，格式固定为三行小节：
    "摘要：" 2-4 句；"要点：" 3-6 条，每条一行以 "- " 开头；"适合：" 一句话。
  只依据正文，正文里出现版本号/数字/API 名称要保留原样；不要复述标题。
  **如果消息里没有正文（只有摘要），content_summary 填空字符串** —— 不要凭摘要编造提取。
- 如果文章内容为空或不可用，category="Other"，所有分数都给 0，audience_tags=["unknown"]，cluster_hint="misc-empty"。
"""


SUMMARY_SYSTEM_PROMPT = """你是一个技术内容编辑。读者时间很少，你要从原文里提炼出「能拿来判断价值」的东西。

【输出格式】严格按下面四段，不要寒暄，不要复述标题，不要 markdown 标题：

摘要：2-4 句中文，说明这篇文章解决什么问题、关键结论/数据/步骤是什么。
要点：
- 可复用的做法、命令、配置或结论
- 明确的坑、限制条件、适用边界
- （3-6 条，每条一行）
适合：<一句话说明谁该读>

【规则】
- 只依据正文，不要编造作者没写的数据或结论。
- 正文里如果有版本号、价格、性能数字、API 名称，保留原样。
- 如果正文只是导航、登录墙、cookie 提示等没有实质内容，只输出一行：NO_CONTENT
"""


def _prompt_version() -> str:
    """Fingerprint of the classify prompt + output schema.

    Written into `articles.prompt_version` with every classification, so "which
    rows were scored by the old prompt?" is answerable without wiping the corpus
    (`reset_classification.py`) and re-spending the whole quota. Any edit to the
    system prompt or the JSON schema changes it automatically.
    """
    h = hashlib.sha1()
    h.update(SYSTEM_PROMPT.encode("utf-8"))
    h.update(json.dumps(JSON_SCHEMA, sort_keys=True, ensure_ascii=False).encode("utf-8"))
    return h.hexdigest()[:12]


PROMPT_VERSION = _prompt_version()


def build_user_message(title: str, summary: str = "", tags: str = "",
                       content: str = "", body_chars: int | None = None) -> str:
    """The per-article part of the classify prompt.

    `body_chars` is the body budget: the full 6000 characters for the normal
    pass, and a leaner one for the low-value sweeps (teaser residue /
    re-classification), where the extra input tokens buy very little. Input is
    the bulk of a classify call (~2.2k tokens/row), so this is the only lever
    that moves cost without touching the cached system prompt.
    """
    budget = int(body_chars or settings.classify_body_chars)
    body = (content or "").strip()
    user_msg = f"标题: {title}\n"
    if body:
        # Body first: it is the evidence; the teaser is only a fallback.
        user_msg += f"\n正文（markdown，可能被截断）:\n{body[:max(500, budget)]}\n"
        if summary:
            user_msg += f"\nRSS 摘要（仅供参考）: {summary[:400]}\n"
    elif summary:
        user_msg += f"摘要: {summary[:1000]}\n"
    if tags:
        user_msg += f"标签: {tags}\n"
    user_msg += "\n请按 JSON schema 输出评分与分类。"
    return user_msg


class Classifier:
    def __init__(self):
        self.client = OpenAI(
            base_url=settings.llm_base_url,
            api_key=settings.llm_api_key,
        )
        self.model = settings.llm_model
        self.use_cache = settings.llm_use_anthropic_cache
        self._anthropic = None
        if self.use_cache:
            try:
                import anthropic  # optional dependency, only for the cached path
                self._anthropic = anthropic.Anthropic(
                    base_url=settings.llm_anthropic_base_url,
                    api_key=settings.llm_api_key,
                )
            except Exception as e:
                print(f"[classifier] anthropic init failed: {e}; falling back to OpenAI", file=__import__("sys").stderr)
                self.use_cache = False

        # Process-wide cache hit counters (read by /api/stats if desired).
        self._stats_lock = threading.Lock()
        self.cache_read_tokens = 0
        self.cache_creation_tokens = 0
        self.fresh_input_tokens = 0
        self.output_tokens = 0
        self.total_cost_usd = 0.0
        self.total_calls = 0

    @retry(
        stop=stop_after_attempt(2),
        wait=wait_exponential(min=2, max=10),
        retry=retry_if_exception_type(Exception),  # retry transport errors
        reraise=True,
    )
    def _call_llm_openai(self, messages: list[dict], use_schema: bool,
                         max_tokens: int = 1400) -> str:
        """OpenAI-compatible path (no prompt cache)."""
        import sys
        kwargs: dict[str, Any] = dict(
            model=self.model, messages=messages,
            temperature=0.2, max_tokens=max_tokens,
        )
        if use_schema:
            kwargs["response_format"] = {
                "type": "json_schema",
                "json_schema": {"name": "classify", "schema": JSON_SCHEMA, "strict": True},
            }
        try:
            resp = self.client.chat.completions.create(**kwargs)
        except Exception as e:
            quota_err = _detect_quota_error(e)
            if quota_err:
                if quota_err.kind == "rate_limit":
                    # 2062: short RPM/TPM rate-limit. Don't persist state, don't
                    # permanently refuse — let tenacity's retry kick in, and tell
                    # the other classify workers to back off with us.
                    throttle.mark(RATE_LIMIT_BACKOFF_SECONDS)
                    print(f"[classifier] rate_limit (transient): {quota_err.code}", file=sys.stderr)
                else:
                    # 2056/2057: long-window exhaustion. Persist so callers stop.
                    write_quota_state(quota_err.code, quota_err.kind, quota_err.reset_at, str(quota_err))
                    print(f"[classifier] quota exhausted: {quota_err}", file=sys.stderr)
                raise quota_err from e
            raise
        # Track token usage and cost (same shape as the anthropic path).
        usage = {
            "input_tokens": getattr(resp.usage, "input_tokens", 0) or 0,
            "output_tokens": getattr(resp.usage, "output_tokens", 0) or 0,
            "cache_creation_input_tokens": getattr(resp.usage, "cache_creation_input_tokens", 0) or 0,
            "cache_read_input_tokens": getattr(resp.usage, "cache_read_input_tokens", 0) or 0,
        }
        self._record_usage(usage)
        return (resp.choices[0].message.content or "").strip()

    @retry(
        stop=stop_after_attempt(2),
        wait=wait_exponential(min=2, max=10),
        retry=retry_if_exception_type(Exception),
        reraise=True,
    )
    def _call_llm_anthropic(self, messages: list[dict],
                            max_tokens: int = 1400) -> tuple[str, dict]:
        """Anthropic-compatible path with cache_control on system prompt.
        Returns (content, usage_dict).
        """
        # Split messages: first system -> marked cacheable; rest -> user.
        # Our classify() always passes exactly one system + one user.
        system_text = ""
        user_msgs: list[dict] = []
        for m in messages:
            if m.get("role") == "system":
                system_text = m["content"]
            else:
                user_msgs.append(m)

        kwargs: dict[str, Any] = dict(
            model=self.model,
            max_tokens=max_tokens,
            system=[
                {
                    "type": "text",
                    "text": system_text,
                    "cache_control": {"type": "ephemeral"},
                }
            ],
            messages=user_msgs,
            temperature=0.2,
        )
        resp = self._anthropic.messages.create(**kwargs)
        # Extract text from content blocks
        text = ""
        for block in resp.content:
            if getattr(block, "type", None) == "text":
                text += block.text
        text = text.strip()

        # Track usage
        usage = {
            "input_tokens": getattr(resp.usage, "input_tokens", 0),
            "output_tokens": getattr(resp.usage, "output_tokens", 0),
            "cache_creation_input_tokens": getattr(resp.usage, "cache_creation_input_tokens", 0) or 0,
            "cache_read_input_tokens": getattr(resp.usage, "cache_read_input_tokens", 0) or 0,
        }
        self._record_usage(usage)
        return text, usage

    def cache_stats(self) -> dict:
        with self._stats_lock:
            total_input = self.cache_read_tokens + self.cache_creation_tokens + self.fresh_input_tokens
            hit_rate = (
                self.cache_read_tokens / total_input if total_input else 0.0
            )
            return {
                "cache_read_tokens": self.cache_read_tokens,
                "cache_creation_tokens": self.cache_creation_tokens,
                "fresh_input_tokens": self.fresh_input_tokens,
                "output_tokens": self.output_tokens,
                "cache_hit_rate": round(hit_rate, 3),
                "total_cost_usd": round(self.total_cost_usd, 4),
                "total_calls": self.total_calls,
            }

    # MiniMax M3 token-plan pricing (USD / 1M tokens), verified 2026-10-10.
    # Cache read is heavily discounted vs fresh input.
    _PRICE = {
        "fresh_input": 2.10,    # 元/Mtok → approx USD
        "cache_read": 0.42,
        "cache_creation": 2.10,
        "output": 8.40,
    }
    _USD_PER_YUAN = 0.14       # 1 元 ≈ $0.14 (rough; replace with real rate)

    def _record_usage(self, usage: dict) -> None:
        """Add token counts + USD cost to process-wide accumulators."""
        fresh = usage.get("input_tokens", 0) or 0
        cache_read = usage.get("cache_read_input_tokens", 0) or 0
        cache_creation = usage.get("cache_creation_input_tokens", 0) or 0
        output = usage.get("output_tokens", 0) or 0
        cost_yuan = (
            (fresh / 1_000_000) * self._PRICE["fresh_input"]
            + (cache_read / 1_000_000) * self._PRICE["cache_read"]
            + (cache_creation / 1_000_000) * self._PRICE["cache_creation"]
            + (output / 1_000_000) * self._PRICE["output"]
        )
        cost_usd = cost_yuan * self._USD_PER_YUAN
        with self._stats_lock:
            self.cache_read_tokens += cache_read
            self.cache_creation_tokens += cache_creation
            self.fresh_input_tokens += fresh
            self.output_tokens += output
            self.total_cost_usd += cost_usd
            self.total_calls += 1

    def classify(self, title: str, summary: str = "", tags: str = "",
                 content: str = "", body_chars: int | None = None) -> ClassifyResult:
        """Score + categorise one article.

        `content` is the captured original body (see enrich.py). When present it
        is what the model actually reads — classifying a 103-character teaser
        when the full post is sitting in the same row wastes the capture. The
        system prompt stays byte-identical so the Anthropic prompt cache keeps
        hitting; only the user message grows.

        `body_chars` trims that user message (see `build_user_message`); it
        defaults to `CLASSIFY_BODY_CHARS`.
        """
        # Pre-flight: if a previous job hit the 5h/weekly quota, refuse rather
        # than burn through the next 5h on guaranteed-failing calls.
        existing = read_quota_state()
        if existing:
            raise QuotaExhaustedError(
                existing["code"], existing["message"],
                clock.parse_legacy_utc(existing["reset_at"]) or clock.now(),
                existing["kind"],
            )

        user_msg = build_user_message(title, summary, tags, content,
                                      body_chars=body_chars)

        messages = [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": user_msg},
        ]

        # Retries: a *format* failure (unparseable JSON) gets the old short
        # retry; empty / reasoning-only output is treated as upstream overload
        # and backs off much harder, marking the process-wide throttle so the
        # other classify workers slow down with us instead of piling on.
        # QuotaExhaustedError short-circuits without retry. Transport errors are
        # retried inside _call_llm_* via tenacity.
        last_exc: Exception | None = None
        for attempt in range(3):
            try:
                content = self._call_once(messages)
                data = self._extract_json(content)
                data = self._normalize_fields(data)
                return ClassifyResult(**data)
            except QuotaExhaustedError:
                raise  # never retry quota
            except SuspectedThrottleError as e:
                last_exc = e
                if attempt >= 2:
                    raise
                delay = (5.0, 15.0)[attempt]
                throttle.mark(delay)
                print(f"[classifier] suspected throttle ({e}); "
                      f"backing off {delay:.0f}s", file=sys.stderr)
                time.sleep(delay)
            except (ValueError, json.JSONDecodeError) as e:
                # Unparseable JSON and schema validation errors.
                # JSONDecodeError is a ValueError subclass, so a second `except
                # json.JSONDecodeError` clause here was unreachable.
                last_exc = e
                if attempt >= 2:
                    raise
                time.sleep(2 + 2 * attempt)
        # Unreachable, but keep mypy happy
        raise last_exc  # type: ignore[misc]

    def _call_once(self, messages: list[dict], max_tokens: int | None = None) -> str:
        """Single LLM call, dispatching to Anthropic or OpenAI backend.

        As of 2026-10-10 MiniMax-M3 produces <think>-only output under
        response_format=json_schema strict mode and never emits the JSON
        body — finish_reason=stop with max_tokens unused. We default to
        plain mode and use extract_balanced_json to recover the JSON. The
        schema path remains as a last-resort fallback.

        `max_tokens=None` keeps each backend's own default (1400 — the classify
        budget). That budget has to cover the scores *and* the body extraction:
        at 600 the model was regularly cut off mid-object once
        `content_summary` was added, which surfaced as
        "validation errors for ClassifyResult" (missing development_value) on
        ~40% of a batch.
        """
        import sys
        if self.use_cache and self._anthropic is not None:
            try:
                content, _usage = self._call_llm_anthropic(
                    messages,
                    **( {"max_tokens": max_tokens} if max_tokens else {} ),
                )
                return content
            except QuotaExhaustedError:
                raise
            except Exception as e:
                print(f"[classifier] anthropic call failed: {e}; falling back to OpenAI", file=sys.stderr)
                self.use_cache = False  # disable for this session
                return self._call_llm_openai(
                    messages, use_schema=False,
                    **( {"max_tokens": max_tokens} if max_tokens else {} ),
                )
        # OpenAI path: plain mode by default (M3 strict schema is unstable).
        return self._call_llm_openai(
            messages, use_schema=False,
            **( {"max_tokens": max_tokens} if max_tokens else {} ),
        )

    def summarize_content(self, title: str, content: str,
                          max_chars: int = 12000,
                          max_tokens: int = 900) -> str:
        """Summarize + extract a stored original body into Chinese notes.

        Used by enrich.py after the full text has been captured. Returns "" when
        the model reports NO_CONTENT (navigation / paywall / login wall).
        Raises QuotaExhaustedError like classify() so callers can stop.
        """
        existing = read_quota_state()
        if existing:
            raise QuotaExhaustedError(
                existing["code"], existing["message"],
                clock.parse_legacy_utc(existing["reset_at"]) or clock.now(),
                existing["kind"],
            )
        body = (content or "").strip()
        if not body:
            return ""
        user_msg = (f"标题: {title}\n\n正文（markdown，可能被截断）:\n"
                    f"{body[:max_chars]}\n\n请按格式输出。")
        messages = [
            {"role": "system", "content": SUMMARY_SYSTEM_PROMPT},
            {"role": "user", "content": user_msg},
        ]
        raw = self._call_once(messages, max_tokens=max_tokens)
        # Strip MiniMax <think> blocks and any accidental fences.
        text = re.sub(r"<think>.*?</think>", "", raw, flags=re.DOTALL).strip()
        text = re.sub(r"^```(?:markdown|md|text)?\s*|\s*```$", "", text).strip()
        if not text or "NO_CONTENT" in text[:40]:
            return ""
        return text[:4000]

    def _extract_json(self, content: str) -> dict:
        """Robustly extract a JSON object from LLM output. Raises
        SuspectedThrottleError when the model produced no usable answer at all,
        ValueError if a balanced object was found but is unparseable.
        """
        # Empty (or whitespace-only) response
        if not content or not content.strip():
            raise SuspectedThrottleError("LLM returned empty content (likely rate-limited)")

        # Strip <think>...</think> reasoning blocks (MiniMax style).
        think_only = bool(re.search(r"<think>.*?</think>", content, flags=re.DOTALL))
        stripped = re.sub(r"<think>.*?</think>", "", content, flags=re.DOTALL).strip()
        if think_only and "{" not in stripped:
            # Reasoning consumed the whole budget and no JSON followed: under
            # load M3 stops after <think> instead of erroring. Not the
            # article's fault — back off and retry.
            raise SuspectedThrottleError(
                "LLM returned reasoning only (no JSON) — suspected throttle")

        candidate = extract_balanced_json(stripped)
        if not candidate:
            print(f"[classifier] JSON parse failed: no balanced object; raw content: {stripped[:500]!r}", file=sys.stderr)
            raise ValueError("no balanced JSON object found in LLM output")
        return json.loads(candidate)

    def _normalize_fields(self, data: dict) -> dict:
        """Promote LLM field-name aliases to our canonical schema."""
        # rationale aliases
        if "rationale" not in data:
            for alias in ("reason", "justification", "reasoning", "explanation", "description"):
                if alias in data:
                    data["rationale"] = data.pop(alias)
                    break
        if "category" not in data:
            for alias in ("category_tag", "tag", "label", "class", "classification", "topic"):
                if alias in data:
                    data["category"] = data.pop(alias)
                    break
        if "category" not in data:
            data["category"] = "Other"
        # Freeze the model's own label *before* the enum snapping at the end of
        # this function rewrites it. Without this the drift ("News" → snapped to
        # something else, unmapped labels → "Other") is unmeasurable.
        raw_category = str(data.get("category") or "").strip()[:64]

        # novelty aliases (LLM may return 'novelty' instead of 'novelty_llm')
        if "novelty_llm" not in data:
            if "novelty" in data:
                data["novelty_llm"] = data.pop("novelty")
        data.setdefault("novelty_llm", 0.0)

        # v1/v2 schema alias, applied *before* the default: `setdefault` writes
        # the key, so the old ordering made this branch dead code and silently
        # dropped a model that answered with `attention`.
        if "attention" in data and "attention_score" not in data:
            data["attention_score"] = data.pop("attention")

        # attention_score defaulting
        data.setdefault("attention_score", data.get("novelty_llm", 0.3))

        # audience_tags normalization: 1-3 short strings, lowercase, dedupe
        at = data.get("audience_tags")
        if not isinstance(at, list):
            at = []
        at_clean: list[str] = []
        for t in at:
            if not isinstance(t, str):
                continue
            t = t.strip().strip("#@").strip()[:64]
            if t and t.lower() not in {x.lower() for x in at_clean}:
                at_clean.append(t)
        if not at_clean:
            at_clean = ["unknown"]
        data["audience_tags"] = at_clean[:3]

        # cluster_hint normalization: kebab-case-ish, max 128 chars
        ch = data.get("cluster_hint", "")
        if not isinstance(ch, str):
            ch = str(ch) if ch else ""
        ch = ch.strip().lower()
        if len(ch) > 128:
            ch = ch[:128]
        data["cluster_hint"] = ch

        # summary: split from rationale if needed
        if "summary" not in data or not data.get("summary"):
            if data.get("rationale") and len(data["rationale"]) > 60:
                data["summary"] = data["rationale"]
            else:
                data["summary"] = data.get("rationale", "")

        # content_summary: optional in practice (models drop fields); empty means
        # "no body was available", so never substitute the teaser for it.
        cs = data.get("content_summary")
        if cs is None:
            for alias in ("content_extract", "extract", "digest", "body_summary"):
                if alias in data:
                    cs = data.pop(alias)
                    break
        if not isinstance(cs, str):
            cs = ""
        data["content_summary"] = cs.strip()[:4000]

        # category_options: tolerate several forms and snap candidates to enum.
        # The model is free to answer with a dict, bare strings, missing
        # probabilities or out-of-range numbers; none of those may raise — a
        # KeyError/AttributeError here used to escape classify() entirely and
        # fail the article.
        opts = data.get("category_options")
        if isinstance(opts, dict):
            # v1 shape: {"Integration": 0.9, "Other": 0.1}
            opts = [{"category": k, "probability": v} for k, v in opts.items()]
        if not isinstance(opts, list):
            opts = []
        normed = []
        for o in opts:
            if isinstance(o, dict):
                cat_raw = o.get("category")
                prob_raw = o.get("probability", o.get("prob", 0.0))
            else:
                cat_raw, prob_raw = o, 0.0   # bare ["AI-Agent", ...]
            cat = str(cat_raw or "").strip()
            try:
                prob = float(prob_raw or 0.0)
            except (TypeError, ValueError):
                prob = 0.0
            if cat not in CATEGORY_ENUM:
                match = next((e for e in CATEGORY_ENUM
                              if cat.lower() in e.lower() or e.lower() in cat.lower()), None)
                cat = match or "Other"
            normed.append({"category": cat, "probability": max(0.0, prob)})
        if not normed:
            normed = [{"category": data["category"], "probability": 1.0}]
        # Normalise the raw magnitudes *before* clamping: a model answering 9/1
        # is 0.9/0.1, not two values squashed to 1.0 (which flattened the
        # distribution and reported maximum uncertainty for a confident answer).
        s = sum(o["probability"] for o in normed)
        for o in normed:
            o["probability"] = round(
                (1.0 / len(normed)) if s <= 0 else min(1.0, o["probability"] / s), 3)
        normed.sort(key=lambda x: x["probability"], reverse=True)
        data["category_options"] = normed[:5]
        data["category"] = data["category_options"][0]["category"]
        data["category_raw"] = raw_category or data["category"]
        # Confidence from the entropy of the *normalised* distribution. Feeding
        # the raw numbers in (9/1) returned confidence 29.5 instead of 0.47.
        import math
        probs = [max(o["probability"], 1e-9) for o in data["category_options"]]
        n = len(probs)
        if n <= 1:
            confidence = 1.0
        else:
            ent = -sum(p * math.log(p) for p in probs)
            max_ent = math.log(n)
            confidence = round(max(0.0, 1.0 - ent / max_ent), 3) if max_ent > 0 else 1.0
        data["confidence"] = confidence
        return data


_classifier: Classifier | None = None


def get_classifier() -> Classifier:
    global _classifier
    if _classifier is None:
        _classifier = Classifier()
    return _classifier
