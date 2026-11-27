"""DeepSeek Search API client (POST /v1/tools/search).

This is the standalone search endpoint, not the chat `deepseek_web_search`
tool: it returns structured results without spending a generation, so the
agent can decide what to read and MiniMax stays the only writer of the report.
Docs: https://api-docs.deepseek.com/zh-cn/api/search
"""
from __future__ import annotations

import asyncio
import time
from typing import Any

import httpx

from ..config import settings
from .models import SearchHit


class SearchError(Exception):
    """Base class: every failure carries a stable code for the UI."""

    code = "search_error"
    retryable = False

    def __init__(self, message: str, *, detail: str = ""):
        super().__init__(message)
        self.message = message
        self.detail = detail


class SearchNotConfigured(SearchError):
    code = "search_not_configured"


class SearchAuthError(SearchError):
    code = "search_auth"


class SearchUnavailable(SearchError):
    code = "search_unavailable"
    retryable = True


class SearchRateLimited(SearchUnavailable):
    code = "search_rate_limited"


def _trim(value: Any, limit: int) -> str:
    text = " ".join(str(value or "").split())
    return text[:limit]


def _hit_from_result(raw: dict[str, Any]) -> SearchHit:
    return SearchHit(
        id="",
        title=_trim(raw.get("title"), 240) or "(无标题)",
        url=str(raw.get("url") or "").strip(),
        site=_trim(raw.get("site_name"), 60),
        date=_trim(raw.get("date"), 40),
        authority=raw.get("authority") if isinstance(raw.get("authority"), int) else None,
        rerank=float(raw["rerank_score"]) if isinstance(raw.get("rerank_score"), (int, float)) else None,
        snippet=_trim(raw.get("snippet"), 260),
        summary=_trim(raw.get("summary"), 700),
    )


class DeepSeekSearch:
    """Async client with two bounded retries on transient failures."""

    def __init__(
        self,
        api_key: str | None = None,
        base_url: str | None = None,
        timeout_s: int | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        retry_delays: tuple[float, ...] = (1.2, 2.4),
    ) -> None:
        self.api_key = (api_key if api_key is not None else settings.deepseek_api_key).strip()
        self.base_url = (base_url or settings.deepseek_base_url).rstrip("/")
        self.timeout_s = timeout_s or settings.deepseek_search_timeout_s
        # Injectable for tests: a real client owns its transport, while a test
        # passes httpx.MockTransport and never touches the network.
        self.transport = transport
        self.retry_delays = retry_delays

    @property
    def configured(self) -> bool:
        return bool(self.api_key)

    @property
    def endpoint(self) -> str:
        return f"{self.base_url}/v1/tools/search"

    async def search(
        self,
        query: str,
        *,
        count: int | None = None,
        ori_question: str | None = None,
    ) -> list[SearchHit]:
        if not self.configured:
            raise SearchNotConfigured(
                "未配置 DeepSeek 搜索密钥，精读只能基于原文。",
            )
        q = " ".join(str(query or "").split())
        if not q:
            raise SearchError("搜索词为空。")
        n = max(1, min(int(count or settings.deepread_search_count), 10))
        body: dict[str, Any] = {"query": q[:128], "count": n, "need_content": False}
        if ori_question:
            body["ori_question"] = str(ori_question)[:128]

        deadline = time.monotonic() + max(self.timeout_s, 5)
        last_error: Exception | None = None
        for attempt in range(3):
            if time.monotonic() > deadline:
                break
            try:
                timeout = max(5.0, min(self.timeout_s, deadline - time.monotonic()))
                async with httpx.AsyncClient(timeout=timeout, transport=self.transport) as client:
                    response = await client.post(
                        self.endpoint,
                        headers={
                            "Authorization": f"Bearer {self.api_key}",
                            "Content-Type": "application/json",
                        },
                        json=body,
                    )
                if response.status_code in (401, 403):
                    raise SearchAuthError(
                        "DeepSeek 搜索鉴权失败，请检查 DEEPSEEK_API_KEY。",
                        detail=f"HTTP {response.status_code}",
                    )
                if response.status_code == 402:
                    raise SearchUnavailable("DeepSeek 搜索账户余额不足。")
                if response.status_code == 429:
                    # Transient: retry with backoff rather than failing the run.
                    last_error = SearchRateLimited("DeepSeek 搜索被限流，请稍后重试。")
                elif response.status_code >= 500:
                    last_error = SearchUnavailable(
                        "DeepSeek 搜索服务暂时不可用。",
                        detail=f"HTTP {response.status_code}",
                    )
                elif response.status_code >= 400:
                    detail = _trim(response.text, 160)
                    raise SearchError(
                        "DeepSeek 搜索请求被拒绝。",
                        detail=detail or f"HTTP {response.status_code}",
                    )
                else:
                    payload = response.json()
                    rows = payload.get("results") or []
                    hits: list[SearchHit] = []
                    seen: set[str] = set()
                    for raw in rows:
                        if not isinstance(raw, dict):
                            continue
                        hit = _hit_from_result(raw)
                        if not hit.url.startswith(("http://", "https://")) or hit.url in seen:
                            continue
                        seen.add(hit.url)
                        hits.append(hit)
                    return hits
            except SearchError:
                raise
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                last_error = exc
            except ValueError as exc:  # bad JSON
                last_error = exc
            if attempt < 2:
                delay = self.retry_delays[attempt] if attempt < len(self.retry_delays) else 0
                if delay > 0:
                    await asyncio.sleep(delay)

        if isinstance(last_error, SearchError):
            raise last_error
        raise SearchUnavailable(
            "连不上 DeepSeek 搜索，精读已跳过联网步骤。",
            detail=str(last_error)[:160] if last_error else "timeout",
        )


_client: DeepSeekSearch | None = None


def get_search_client() -> DeepSeekSearch:
    """Process-wide client (it holds no connection pool, only config)."""
    global _client
    if _client is None:
        _client = DeepSeekSearch()
    return _client


def reset_search_client() -> None:
    """Tests reload config between cases."""
    global _client
    _client = None

