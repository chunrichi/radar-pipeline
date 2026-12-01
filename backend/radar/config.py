"""Centralized config from env."""
from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
load_dotenv(ROOT / ".env")

# MiniMax M3.1-Flash thinking-depth levels ("思考深度"), escalating low → max.
# The provider applies `max` when the request omits the field, so that is also
# this project's default. `none`/`off` is rejected by the provider (400): M3.1
# Flash always thinks, the depth is the only knob.
THINKING_EFFORTS: tuple[str, ...] = ("low", "medium", "high", "xhigh", "max")


def normalize_thinking_effort(raw: str | None) -> str:
    """Normalize one LLM_THINKING_EFFORT value, failing fast on a bad level.

    Empty means "do not send a depth at all" (useful if LLM_MODEL is pointed
    back at a model without effort support, e.g. MiniMax-M3).
    """
    value = (raw or "").strip().lower()
    if value and value not in THINKING_EFFORTS:
        raise ValueError(
            "LLM_THINKING_EFFORT must be one of "
            f"{', '.join(THINKING_EFFORTS)} (or empty to omit it), got {value!r}"
        )
    return value


def _thinking_effort_from_env() -> str:
    """Read LLM_THINKING_EFFORT, fail fast on a spelling the provider rejects."""
    return normalize_thinking_effort(os.getenv("LLM_THINKING_EFFORT", "max"))


class Settings:
    # LLM
    llm_base_url: str = os.getenv("LLM_BASE_URL", "https://api.minimaxi.com/v1")
    llm_api_key: str = os.getenv("LLM_API_KEY", "")
    # MiniMax-M3.1-Flash: 1M-context native-multimodal coding/agent model with
    # an adjustable thinking depth (MiniMax-M3 is the previous generation).
    llm_model: str = os.getenv("LLM_MODEL", "MiniMax-M3.1-Flash")
    # Thinking depth ("思考深度"): low / medium / high / xhigh / max, or empty to
    # omit. The two compatible protocols spell it differently, so the helpers
    # below are the single place that knows the wire format.
    llm_thinking_effort: str = _thinking_effort_from_env()

    def openai_reasoning_extra_body(self) -> dict[str, Any]:
        """Extra request body for the OpenAI-compatible chat endpoint.

        MiniMax documents this as `reasoning_effort` on
        `POST /v1/chat/completions` (only MiniMax-M3.1-Flash acts on it).
        `extra_body` keeps the call working on older `openai` SDKs that do not
        declare the parameter yet — the wire body is identical either way.
        """
        if not self.llm_thinking_effort:
            return {}
        return {"extra_body": {"reasoning_effort": self.llm_thinking_effort}}

    def anthropic_thinking_extra_body(self) -> dict[str, Any]:
        """Extra request body for the Anthropic-compatible Messages endpoint.

        MiniMax documents this as `output_config: {effort: ...}` on
        `POST /anthropic/v1/messages`; `thinking` is left out on purpose because
        M3.1-Flash always thinks (sending `disabled` returns 400).
        """
        if not self.llm_thinking_effort:
            return {}
        return {"extra_body": {"output_config": {"effort": self.llm_thinking_effort}}}

    # Anthropic-compatible endpoint with prompt caching. M3.1-Flash cache hits
    # cost 0.1 元/Mtok vs 1 元/Mtok for fresh input — a 90% discount on the
    # system prompt. Set LLM_USE_ANTHROPIC_CACHE=0 to disable.
    # 2026-10-10 re-enabled for MiniMax-M3 (stable JSON via this path, verified
    # 5/5 smoke, cache_read_tokens=128 hit on every call); 2026-10-21 re-checked
    # against MiniMax-M3.1-Flash with output_config.effort=max.
    llm_anthropic_base_url: str = os.getenv("LLM_ANTHROPIC_BASE_URL", "https://api.minimaxi.com/anthropic")
    llm_use_anthropic_cache: bool = os.getenv("LLM_USE_ANTHROPIC_CACHE", "1") == "1"

    # MySQL (target DB for classified articles)
    db_host: str = os.getenv("DB_HOST", "127.0.0.1")
    db_port: int = int(os.getenv("DB_PORT", "3306"))
    db_user: str = os.getenv("DB_USER", "radar")
    db_password: str = os.getenv("DB_PASSWORD", "")
    db_name: str = os.getenv("DB_NAME", "radar")

    # SQLite (local task state)
    sqlite_path: Path = Path(os.getenv("SQLITE_PATH", str(ROOT / "data" / "radar.db")))

    # Firecrawl — original-article capture (see enrich.py). Optional: without a
    # key we fall back to a plain urllib fetch and record content_source='http'.
    firecrawl_api_key: str = os.getenv("FIRECRAWL_API_KEY", "")
    firecrawl_base_url: str = os.getenv("FIRECRAWL_BASE_URL", "https://api.firecrawl.dev").rstrip("/")
    firecrawl_timeout_s: int = int(os.getenv("FIRECRAWL_TIMEOUT_S", "45"))
    firecrawl_poll_ms: int = int(os.getenv("FIRECRAWL_POLL_MS", "0"))

    # Full bodies are mirrored as markdown on disk, same idea as the Vibe-Coding
    # pipeline's output/md/*.md backups (title/source/link + AI summary + body).
    content_dir: Path = Path(os.getenv("CONTENT_DIR", str(ROOT / "data" / "content")))

    # Content enrichment: outbound politeness. SAP Community throttles bursts, so
    # requests are spaced per host (with jitter) and a 403/429 backs the host off
    # instead of retrying immediately. See enrich._Pacer.
    enrich_sleep_s: float = float(os.getenv("ENRICH_SLEEP_S", "1.5"))         # between any two outbound requests
    enrich_host_sleep_s: float = float(os.getenv("ENRICH_HOST_SLEEP_S", "4"))  # between two to the *same* host
    enrich_backoff_s: float = float(os.getenv("ENRICH_BACKOFF_S", "45"))      # after a block / 429
    enrich_jitter: float = float(os.getenv("ENRICH_JITTER", "0.4"))           # ±40% on the delays
    enrich_retries: int = int(os.getenv("ENRICH_RETRIES", "2"))

    # dev.to fetcher tags (comma separated). Empty → the built-in topical set.
    devto_tags: str = os.getenv("DEVTO_TAGS", "")
    # How many tags to visit per fetch run, rotating through the list. The tag
    # list is scanned round-robin and the cursor lives in data/feed_state.json,
    # so N < len(tags) means each tag is revisited every len(tags)/N runs
    # instead of all of them every run (each tag page used to be ~99% "already
    # seen"). 0 or a value >= len(tags) keeps the old "every tag, every run".
    devto_tags_per_run: int = int(os.getenv("DEVTO_TAGS_PER_RUN", "4"))
    # Items requested per dev.to tag page (their API caps per_page at 1000).
    devto_per_page: int = int(os.getenv("DEVTO_PER_PAGE", "50"))

    # Concurrency. MiniMax-M2.7 returns empty content at concurrency >= 5 under
    # sustained load (likely rate limiting). 3 keeps the pipeline fed without
    # triggering empty responses.
    classify_concurrency: int = int(os.getenv("CLASSIFY_CONCURRENCY", "3"))
    # Body characters handed to the model. 6000 is the quality default; the
    # "residue" sweep (teaser-only rows, or a re-classification pass) can use the
    # leaner budget because those rows contribute little signal for the cost
    # (input tokens are the bulk of a classify call).
    classify_body_chars: int = int(os.getenv("CLASSIFY_BODY_CHARS", "6000"))
    classify_body_chars_lean: int = int(os.getenv("CLASSIFY_BODY_CHARS_LEAN", "3000"))

    # Who owns time-based execution. The deploy uses systemd timers
    # (radar-*.timer); the in-process scheduler is a second, independent clock,
    # and running both doubles the fetch rate and makes the per-window quota
    # spend unpredictable. Default 0 = timers own the schedule and the app only
    # offers manual triggers (`/api/workflows/trigger/{id}`). Set 1 to let the
    # app scheduler fire rules by itself (then disable the timers).
    scheduler_autorun: bool = os.getenv("SCHEDULER_AUTORUN", "0") == "1"

    # --- MCP (Model Context Protocol) -------------------------------------
    # Read-only tools are always advertised to clients. Trigger tools
    # (fetch/classify/rule) hit the network or spend LLM quota, so they stay
    # hidden unless explicitly enabled: an assistant should not be able to burn
    # a Token Plan window just because it could.
    mcp_allow_actions: bool = os.getenv("MCP_ALLOW_ACTIONS", "0") == "1"
    # 1 = radar-api also serves `POST /mcp` (the JSON half of Streamable HTTP),
    # so a remote agent talks to the same process that owns the scheduler and
    # the DB pool. 0 keeps the API REST-only; stdio clients are unaffected.
    mcp_http: bool = os.getenv("MCP_HTTP", "1") == "1"

    # --- Deep read (精读 agent) -------------------------------------------
    # A one-click close reading of the whole article. The agent runtime is
    # PydanticAI (open source, MIT), the search tool is DeepSeek's Search API,
    # and the report itself is written by the MiniMax model above. Everything
    # can be switched off without removing the route: the panel then explains
    # that the feature is disabled instead of failing mid-run.
    deepread_enabled: bool = os.getenv("DEEPREAD_ENABLED", "1") == "1"
    # Empty = use LLM_MODEL. A cheaper model can be pinned here for the agent.
    deepread_model: str = os.getenv("DEEPREAD_MODEL", "")
    # Bump when the output schema or the instructions change: cached reports
    # from an older prompt are then shown as stale instead of silently reused.
    deepread_prompt_version: str = os.getenv("DEEPREAD_PROMPT_VERSION", "dr2")
    # Hard caps per run. The tool refuses the (N+1)th call, so a model that
    # keeps searching can burn at most this many DeepSeek requests.
    deepread_max_searches: int = int(os.getenv("DEEPREAD_MAX_SEARCHES", "2"))
    deepread_search_count: int = int(os.getenv("DEEPREAD_SEARCH_COUNT", "6"))
    # The body is read through a tool, in chunks, so a 100k-character article
    # never has to sit in the prompt at once.
    deepread_read_chunk_chars: int = int(os.getenv("DEEPREAD_READ_CHUNK_CHARS", "12000"))
    deepread_max_content_chars: int = int(os.getenv("DEEPREAD_MAX_CONTENT_CHARS", "60000"))
    deepread_max_tokens: int = int(os.getenv("DEEPREAD_MAX_TOKENS", "8000"))
    deepread_timeout_s: int = int(os.getenv("DEEPREAD_TIMEOUT_S", "240"))
    deepread_cache_days: int = int(os.getenv("DEEPREAD_CACHE_DAYS", "90"))
    # Archify visual edition: rendered on demand from a cached report, never
    # inside the agent loop. Missing CLI/Node only hides the action.
    deepread_visual_enabled: bool = os.getenv("DEEPREAD_VISUAL_ENABLED", "1") == "1"
    deepread_visual_dir: str = os.getenv("DEEPREAD_VISUAL_DIR", "")
    deepread_visual_timeout_s: int = int(os.getenv("DEEPREAD_VISUAL_TIMEOUT_S", "60"))
    archify_cli: str = os.getenv("ARCHIFY_CLI", "")
    node_bin: str = os.getenv("NODE_BIN", "node")
    # DeepSeek Search API (POST {base}/v1/tools/search). Separate key and bill
    # from MiniMax; without it the agent still reads the article, it just
    # cannot search, and the report says so.
    deepseek_api_key: str = os.getenv("DEEPSEEK_API_KEY", "")
    deepseek_base_url: str = os.getenv("DEEPSEEK_BASE_URL", "https://api.deepseek.com").rstrip("/")
    deepseek_search_timeout_s: int = int(os.getenv("DEEPSEEK_SEARCH_TIMEOUT_S", "45"))

    # One clock for display and computation: Asia/Shanghai (北京时间). Every
    # naive datetime stored or returned goes through radar/clock.py, which uses
    # this zone. Quota windows reset on fixed boundaries (00/05/10/15/20) of it.
    timezone: str = os.getenv("APP_TZ", os.getenv("QUOTA_TZ", "Asia/Shanghai"))
    quota_timezone: str = os.getenv("QUOTA_TZ", os.getenv("APP_TZ", "Asia/Shanghai"))

    # MiniMax Token Plan 5h windows reset at 00:00 / 05:00 / 10:00 / 15:00 / 20:00
    # local time — not "5h after we noticed". Deriving it from `now + 5h`
    # over-blocks the pipeline by up to hours (detecting at 21:50 blocked until
    # 02:50 when the real reset is 00:00).
    quota_reset_hours: tuple[int, ...] = tuple(
        int(h) for h in os.getenv("QUOTA_RESET_HOURS", "0,5,10,15,20").split(",") if h.strip()
    )

    # Avoid minute :00 and :30 (high contention)
    avoid_peak_minutes: tuple[int, ...] = (0, 30)

    @property
    def db_url(self) -> str:
        return f"mysql+pymysql://{self.db_user}:{self.db_password}@{self.db_host}:{self.db_port}/{self.db_name}"


settings = Settings()
