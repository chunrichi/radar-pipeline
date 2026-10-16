"""Centralized config from env."""
from __future__ import annotations

import os
from pathlib import Path
from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
load_dotenv(ROOT / ".env")


class Settings:
    # LLM
    llm_base_url: str = os.getenv("LLM_BASE_URL", "https://api.minimaxi.com/v1")
    llm_api_key: str = os.getenv("LLM_API_KEY", "")
    llm_model: str = os.getenv("LLM_MODEL", "MiniMax-M3")

    # Anthropic-compatible endpoint with prompt caching. Cache hits cost
    # 0.42 元/Mtok vs 2.1 元/Mtok for fresh input — ~80% discount on the
    # system prompt. Set LLM_USE_ANTHROPIC_CACHE=0 to disable.
    # 2026-10-10 re-enabled: MiniMax-M3 returns stable JSON via this path
    # (verified 5/5 smoke), cache_read_tokens=128 hit on every call.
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
