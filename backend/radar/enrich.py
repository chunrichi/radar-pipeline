"""Original-article capture + extraction.

Why
---
`articles.content` is empty for 4,386 of 4,404 rows: the pipeline stored the
RSS teaser in `summary` and never the body. Two consequences we care about:

  * classification only ever saw a teaser, so scores are shallow;
  * "原文丢失" cannot even be detected, because there is no body column data
    and `fetch_status` only says 403/404 for 15 rows.

This module captures the body (Firecrawl first, plain HTTP as fallback, like
the Vibe-Coding pipeline that fetched article text and wrote
`output/md/*.md` backups), stores it in `articles.content`, then asks the LLM
for a Chinese digest stored in `articles.content_summary`.

The captured body is what tells curation whether a row is genuinely worthless
(navigation boilerplate / login wall → ``content_status='nav_only'``) or just
was never fetched.

Firecrawl is optional. Without ``FIRECRAWL_API_KEY`` we fall back to
``urllib`` and record ``content_source='http'``; SAP Community answers 403 to
plain fetches, so the key is what makes those rows recoverable.
"""
from __future__ import annotations

import http.cookiejar
import json
import os
import random
import re
import sys
import threading
from contextlib import contextmanager
import time
from datetime import datetime
from html import unescape
from pathlib import Path
from urllib import error, request
from urllib.parse import quote, urlparse, urlsplit, urlunsplit

from sqlalchemy import text

from .config import settings
from . import clock
from .db import mysql_session
from .schema import capabilities

USER_AGENT = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
              "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124 Safari/537.36")


class _Pacer:
    """Space outbound requests per host, with jitter, and back off on blocks.

    SAP Community starts answering 403 to bursts. Politeness is therefore part
    of the fetch path, not an optional nice-to-have:

      * at least ``enrich_sleep_s`` between any two outbound requests;
      * at least ``enrich_host_sleep_s`` between two requests to the same host;
      * both ±``enrich_jitter`` so the traffic does not look like a metronome;
      * ``penalise()`` pushes the whole host back by ``enrich_backoff_s`` after a
        403/429, and honours ``Retry-After`` when the server sends one.

    Slots are *reserved* rather than merely slept, so two callers cannot both
    pass the check at the same instant.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._next_any = 0.0
        self._next_host: dict[str, float] = {}

    @staticmethod
    def _jitter(seconds: float) -> float:
        j = max(0.0, settings.enrich_jitter)
        return max(0.0, seconds * (1.0 + random.uniform(-j, j)))

    def wait(self, url: str) -> float:
        """Block until this request may go out. Returns the seconds slept."""
        host = (urlparse(url).hostname or "").lower()
        with self._lock:
            now = time.monotonic()
            at = max(now, self._next_any)
            if host:
                at = max(at, self._next_host.get(host, 0.0))
            wait = max(0.0, at - now)
            nxt = now + wait
            self._next_any = nxt + self._jitter(settings.enrich_sleep_s)
            if host:
                self._next_host[host] = nxt + self._jitter(settings.enrich_host_sleep_s)
        if wait > 0:
            time.sleep(wait)
        return wait

    def penalise(self, url: str, seconds: float | None = None,
                 retry_after: str | None = None) -> float:
        """Push this host's next slot out after a block / rate-limit."""
        delay = seconds if seconds is not None else settings.enrich_backoff_s
        if retry_after:
            try:
                delay = max(delay, min(float(retry_after.strip()), 300.0))
            except ValueError:
                pass
        host = (urlparse(url).hostname or "").lower()
        with self._lock:
            until = time.monotonic() + max(0.0, delay)
            self._next_any = max(self._next_any, until)
            if host:
                self._next_host[host] = max(self._next_host.get(host, 0.0), until)
        return delay


_PACER = _Pacer()

# Rows worth capturing a body for: live, no stored body yet, and not already
# known to be an unresolvable placeholder.
_BASE_CANDIDATE_COLUMNS = (
    "id, source, title, link, summary, content, fetch_status, pub_date, created_at"
)
_OPTIONAL_CANDIDATE_COLUMNS = ("content_status", "content_summary",
                               "deleted_at", "delete_reason")

NAV_MARKERS = (
    "skip to main content", "cookie", "accept all cookies", "sign in",
    "log in", "register now", "privacy policy", "terms of use",
    "breadcrumb", "you are here", "javascript is disabled",
)


# ----- Body quality -----

def looks_like_nav(markdown: str, title: str = "") -> bool:
    """True when the captured body is chrome, not content.

    The historical SAP Community scrape bug produced ~4,000 chars of sidebar
    navigation that passed every length check ("nav-only" rows). Two signals:
    almost no real paragraphs, and links taking up most of the text.
    """
    md = markdown or ""
    if len(md.strip()) < 400:
        return True
    link_spans = re.findall(r"\[[^\]]*\]\([^)]*\)", md)
    link_chars = sum(len(m) for m in link_spans)
    if md and link_chars / len(md) > 0.45:
        return True
    text_only = re.sub(r"\[[^\]]*\]\([^)]*\)", " ", md)
    paragraphs = [p.strip() for p in re.split(r"\n\s*\n", text_only)]
    substantial = [p for p in paragraphs if len(p) > 120 and not p.startswith(("#", "|", ">"))]
    if len(substantial) < 2:
        # Header-only / single-line pages may still be real (short posts), so
        # only call it chrome when the usual markers show up too.
        low = md.lower()
        return any(m in low for m in NAV_MARKERS)
    return False


def count_lines(markdown: str) -> int:
    return len([ln for ln in (markdown or "").splitlines() if ln.strip()])


# ----- Scrapers -----

def _firecrawl_scrape(url: str, api_key: str) -> dict:
    """Call Firecrawl /v1/scrape. Returns a normalized dict."""
    payload = json.dumps({
        "url": url,
        "formats": ["markdown"],
        "onlyMainContent": True,
        "timeout": settings.firecrawl_timeout_s * 1000,
    }).encode()
    req = request.Request(
        f"{settings.firecrawl_base_url}/v1/scrape",
        data=payload,
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        },
        method="POST",
    )
    _PACER.wait(settings.firecrawl_base_url)
    try:
        with request.urlopen(req, timeout=settings.firecrawl_timeout_s + 15) as resp:
            body = json.loads(resp.read().decode("utf-8", "ignore"))
    except error.HTTPError as e:
        raw = e.read().decode("utf-8", "ignore")[:300]
        if e.code in (401, 402, 403):
            return {"status": "blocked", "error": f"firecrawl HTTP {e.code}: {raw}"}
        if e.code == 429:
            _PACER.penalise(settings.firecrawl_base_url,
                            retry_after=e.headers.get("Retry-After"))
            return {"status": "rate_limited", "error": f"firecrawl HTTP 429: {raw}"}
        return {"status": "error", "error": f"firecrawl HTTP {e.code}: {raw}"}
    except Exception as e:
        return {"status": "error", "error": f"firecrawl transport: {e}"}

    if not body.get("success", True) and not body.get("data"):
        return {"status": "error", "error": str(body.get("error") or body)[:300]}
    data = body.get("data") or {}
    md = data.get("markdown") or ""
    meta = data.get("metadata") or {}
    if not md.strip():
        return {"status": "error", "error": "firecrawl returned empty markdown"}
    return {
        "markdown": md,
        "title": meta.get("title") or "",
        "status_code": meta.get("statusCode"),
        "status": "ok",
        "source": "firecrawl",
        "container": True,   # onlyMainContent=True: this is the article, not chrome
    }


def _html_to_text(html: str) -> str:
    """Very small HTML→text: keep block boundaries, drop chrome."""
    html = re.sub(r"<(script|style|noscript|svg)[^>]*>.*?</\1>", " ", html,
                  flags=re.DOTALL | re.IGNORECASE)
    html = re.sub(r"<!--.*?-->", " ", html, flags=re.DOTALL)
    html = re.sub(r"</(p|div|li|h[1-6]|tr|section|article|br)>", "\n\n", html, flags=re.IGNORECASE)
    html = re.sub(r"<br\s*/?>", "\n", html, flags=re.IGNORECASE)
    html = re.sub(r"<[^>]+>", " ", html)
    text = unescape(html)
    text = re.sub(r"[ \t\r\f\v]+", " ", text)
    text = re.sub(r"\n\s*\n\s*(\n\s*)+", "\n\n", text)
    return text.strip()


def _html_to_markdown(node_html: str) -> str:
    """Light HTML→markdown for an article body: headings, lists, links, bold."""
    s = node_html
    s = re.sub(r"<(script|style|noscript|svg)[^>]*>.*?</\1>", " ", s,
               flags=re.DOTALL | re.IGNORECASE)
    s = re.sub(r"<!--.*?-->", " ", s, flags=re.DOTALL)
    for level in range(1, 7):
        s = re.sub(rf"<h{level}[^>]*>(.*?)</h{level}>",
                   lambda m, lv=level: "\n\n" + "#" * lv + " " + m.group(1).strip() + "\n\n",
                   s, flags=re.DOTALL | re.IGNORECASE)
    s = re.sub(r"<li[^>]*>(.*?)</li>", r"\n- \1", s, flags=re.DOTALL | re.IGNORECASE)
    s = re.sub(r"<a[^>]*href=[\"']([^\"']+)[\"'][^>]*>(.*?)</a>",
               lambda m: f"[{_html_to_text(m.group(2))}]({m.group(1)})",
               s, flags=re.DOTALL | re.IGNORECASE)
    for tag in ("strong", "b"):
        s = re.sub(rf"<{tag}[^>]*>(.*?)</{tag}>", r"**\1**", s,
                   flags=re.DOTALL | re.IGNORECASE)
    for tag in ("em", "i"):
        s = re.sub(rf"<{tag}[^>]*>(.*?)</{tag}>", r"_\1_", s,
                   flags=re.DOTALL | re.IGNORECASE)
    s = re.sub(r"<(p|div|section|br|tr)[^>]*>", "\n\n", s, flags=re.IGNORECASE)
    s = re.sub(r"<[^>]+>", " ", s)
    s = unescape(s)
    s = re.sub(r"[ \t\r\f\v]+", " ", s)
    s = re.sub(r"\n[ \t]+", "\n", s)
    s = re.sub(r"\n{3,}", "\n\n", s)
    return s.strip()


# Khoros (SAP Community) and generic article-body containers, in priority order.
BODY_SELECTORS = (
    {"class": "lia-message-body-content"},
    {"class": "lia-message-body"},
    {"class": "lia-component-message-view-widget-message-body"},
    {"itemprop": "articleBody"},
    {"class": "entry-content"},
    {"class": "post-content"},
    {"class": "article-body"},
    {"id": "main-content"},
)

LISTING_MIN_ARTICLES = 5


def _extract_body(html: str) -> tuple[str, bool]:
    """Pull the article body out of a page. Returns (markdown, has_container).

    `has_container=False` means we only have whole-page text, which the nav
    detector must judge; it is also the signal that the URL may have moved.
    """
    try:
        from bs4 import BeautifulSoup
    except Exception:  # no bs4 → regex fallback (both quote styles)
        for cls in ("lia-message-body-content", "lia-message-body",
                    "entry-content", "post-content", "article-body"):
            m = re.search(
                rf'<(?:div|section)[^>]*class=["\'][^"\']*{cls}[^"\']*["\'][^>]*>(.*?)</(?:div|section)>',
                html, flags=re.DOTALL | re.IGNORECASE)
            if m and len(m.group(1)) > 200:
                return _html_to_markdown(m.group(1)), True
        return _html_to_text(html), False

    soup = BeautifulSoup(html, "html.parser")
    for attrs in BODY_SELECTORS:
        nodes = soup.find_all(attrs=attrs)
        if not nodes:
            continue
        best = max(nodes, key=lambda n: len(n.get_text(strip=True)))
        for bad in best.select("script, style, nav, form, aside, .lia-quilt-column-side-content"):
            bad.decompose()
        md = _html_to_markdown(str(best))
        if len(md) > 200:
            return md, True
    return _html_to_text(html), False


def _looks_like_listing(html: str) -> bool:
    """Board/category listing rather than the article itself.

    SAP Community answers 200 with the parent board when a post has been moved
    or deleted; there is no body container and the page is full of teasers.
    Treating that as 'gone' is what lets curation conclude 原文丢失 honestly.
    """
    return len(re.findall(r"<article\b", html, flags=re.IGNORECASE)) >= LISTING_MIN_ARTICLES


# A browser-shaped header set. SAP Community answers 403 to a plain urllib GET
# with only a User-Agent, and 200 to the same request with these headers — this
# is the whole reason a paid scraper is not needed for it.
RICH_HEADERS = {
    "User-Agent": USER_AGENT,
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
    "Upgrade-Insecure-Requests": "1",
    "Sec-Fetch-Dest": "document",
    "Sec-Fetch-Mode": "navigate",
    "Sec-Fetch-Site": "none",
    "Sec-Fetch-User": "?1",
    "Cache-Control": "max-age=0",
}


def _fetch_html(url: str, retries: int | None = None) -> tuple[int, str]:
    """GET with a cookie jar (Khoros sets a session cookie), paced + retried."""
    tries = max(1, retries if retries is not None else settings.enrich_retries)
    last: Exception | None = None
    for attempt in range(tries):
        _PACER.wait(url)
        try:
            opener = request.build_opener(
                request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
            opener.addheaders = list(RICH_HEADERS.items())
            with opener.open(url, timeout=30) as resp:
                return resp.status, resp.read().decode("utf-8", "ignore")
        except error.HTTPError as e:
            last = e
            if e.code in (403, 429, 503):
                # Back the host off instead of retrying into the same wall.
                delay = _PACER.penalise(url, retry_after=e.headers.get("Retry-After"))
                print(f"[enrich] HTTP {e.code} on {urlparse(url).hostname}; "
                      f"backing off {delay:.0f}s", file=sys.stderr)
            elif attempt + 1 < tries:
                time.sleep(_PACER._jitter(2.0))
            else:
                raise
            if attempt + 1 >= tries:
                raise
        except Exception as e:
            last = e
            if attempt + 1 < tries:
                time.sleep(_PACER._jitter(2.0))
    raise last if last else RuntimeError("fetch failed")


def _http_scrape(url: str) -> dict:
    try:
        final_status, html = _fetch_html(url)
    except error.HTTPError as e:
        if e.code in (401, 402, 403):
            return {"status": "blocked", "error": f"HTTP {e.code}"}
        if e.code in (404, 410):
            return {"status": "gone", "error": f"HTTP {e.code}"}
        return {"status": "error", "error": f"HTTP {e.code}"}
    except UnicodeEncodeError as e:
        return {"status": "gone", "error": f"unfetchable url: {e}"}
    except Exception as e:
        return {"status": "error", "error": f"transport: {e}"}

    title_match = re.search(r"<title[^>]*>(.*?)</title>", html, re.DOTALL | re.IGNORECASE)
    title = unescape(title_match.group(1)).strip() if title_match else ""
    body, has_container = _extract_body(html)
    if not has_container and _looks_like_listing(html):
        return {"status": "gone", "title": title, "status_code": final_status,
                "source": "http",
                "error": "page is a board listing — the post was moved or deleted"}
    if not body:
        return {"status": "error", "error": "empty body after html→text"}
    return {
        "markdown": body,
        "title": title,
        "status_code": final_status,
        "status": "ok",
        "source": "http",
        "container": has_container,
    }


def _devto_slug(url: str) -> str:
    """`https://dev.to/<user>/<slug>?utm=…` → `<user>/<slug>` ("" if not dev.to)."""
    if not re.match(r"^https?://(www\.)?dev\.to/", url):
        return ""
    return re.sub(r"^https?://(www\.)?dev\.to/", "", url).split("?")[0].strip("/")


def _devto_api_scrape(url: str) -> dict | None:
    """dev.to public API returns the author's own markdown — no key needed.

    `https://dev.to/<user>/<slug>` → `https://dev.to/api/articles/<user>/<slug>`
    """
    slug = _devto_slug(url)
    if not slug:
        return None
    api = f"https://dev.to/api/articles/{slug}"
    req = request.Request(api, headers={"User-Agent": USER_AGENT, "Accept": "application/json"})
    _PACER.wait(api)
    try:
        with request.urlopen(req, timeout=30) as resp:
            data = json.loads(resp.read().decode("utf-8", "ignore"))
            code = resp.status
    except error.HTTPError as e:
        if e.code in (401, 403):
            return {"status": "blocked", "error": f"dev.to HTTP {e.code}"}
        if e.code == 404:
            return {"status": "gone", "error": "dev.to HTTP 404"}
        return {"status": "error", "error": f"dev.to HTTP {e.code}"}
    except Exception as e:
        return {"status": "error", "error": f"dev.to transport: {e}"}

    md = (data.get("body_markdown") or "").strip()
    if not md:
        return {"status": "error", "error": "dev.to returned no body_markdown"}
    return {"markdown": md, "title": data.get("title") or "", "status_code": code,
            "status": "ok", "source": "devto-api", "container": True}


def encode_url(url: str) -> str:
    """Percent-encode non-ASCII so http.client can put it on the request line.

    SAP Community URLs occasionally carry German/CJK slugs, and the old
    importer left em-dash placeholders; both made urllib raise
    "'ascii' codec can't encode character" and (because that error is transient
    shaped) five of them in a row stopped a 600-row capture.
    """
    try:
        url.encode("ascii")
        return url
    except UnicodeEncodeError:
        pass
    parts = urlsplit(url)
    return urlunsplit((
        parts.scheme,
        parts.netloc.encode("idna").decode("ascii") if parts.netloc else "",
        quote(parts.path, safe="/%:@!$&'()*+,;=~"),
        quote(parts.query, safe="=&%:+,/?@!$'()*;~"),
        quote(parts.fragment, safe=""),
    ))


def scrape(url: str) -> dict:
    """Capture one URL.

    Order: site-native API (free, cleanest) → Firecrawl (only when a key is
    configured) → plain HTTP with browser-shaped headers + cookie jar.
    """
    if not url:
        return {"status": "gone", "error": "no link"}
    # Malformed legacy links ("[https://…]", "404-seq31") made urllib raise
    # "unknown url type", and five of them in a row tripped the batch breaker —
    # one bad import stopped a 2,500-row capture. A URL we cannot even parse is
    # a deterministic verdict, not a transient failure.
    scheme = (urlparse(url).scheme or "").lower()
    if scheme not in ("http", "https"):
        return {"status": "gone", "error": f"unfetchable link: {url[:60]}"}
    url = encode_url(url)

    host = (urlparse(url).hostname or "").lower()
    if host.endswith("dev.to"):
        out = _devto_api_scrape(url)
        if out and out["status"] == "ok":
            return out
        http_out = _http_scrape(url)
        if http_out["status"] == "ok":
            return http_out
        return out or http_out

    if settings.firecrawl_api_key:
        out = _firecrawl_scrape(url, settings.firecrawl_api_key)
        if out["status"] == "ok":
            return out
        # Fall through to HTTP only for transport/contents errors, not for
        # auth/quota problems (those repeat on every URL).
        if out["status"] in ("blocked", "rate_limited"):
            return out
        http_out = _http_scrape(url)
        if http_out["status"] == "ok":
            http_out["error"] = out.get("error")
            return http_out
        return out

    return _http_scrape(url)


# ----- Storage -----

def _slugify(title: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", (title or "untitled")[:60].lower())
    return re.sub(r"-+", "-", s).strip("-") or "untitled"


def write_backup(article: dict, markdown: str, summary: str) -> str | None:
    """Mirror the captured body to disk like the Vibe-Coding pipeline did."""
    try:
        settings.content_dir.mkdir(parents=True, exist_ok=True)
        pub = article.get("pub_date")
        # 59 rows carry the 1970 epoch date (RSS date parse failure); fall back
        # to created_at so backup filenames stay sortable.
        if not (hasattr(pub, "year") and pub.year >= 2000):
            pub = article.get("created_at") or pub
        pub_s = pub.strftime("%Y-%m-%d") if hasattr(pub, "strftime") else ""
        name = f"{int(article['id']):06d}-{pub_s}-{_slugify(article.get('title') or '')}.md"
        path = settings.content_dir / name
        body = (
            f"# {article.get('title') or ''}\n\n"
            f"- 来源：{article.get('source') or ''}\n"
            f"- 链接：{article.get('link') or ''}\n"
            f"- 发布：{pub_s or '—'}\n\n"
            f"## AI 提取\n\n{summary or '（未生成）'}\n\n"
            f"## 原文（markdown）\n\n{markdown}\n"
        )
        path.write_text(body, encoding="utf-8")
        return str(path)
    except Exception:
        return None


def _columns_present() -> set[str]:
    return capabilities()


def enrich_article(row: dict, *, force: bool = False, backup: bool = True,
                   summarize: bool = True) -> dict:
    """Capture + summarize one article. `row` needs id/source/title/link.

    Returns a result dict; never raises for content problems (only quota does).
    """
    cols = _columns_present()
    article_id = int(row["id"])
    url = row.get("link") or ""

    # Resume path: the body is already stored, only the digest is missing
    # (typical after a quota failure mid-batch). Don't re-scrape — it costs
    # money and the text is already here.
    stored = (row.get("content") or "").strip()
    if (stored and not force and summarize
            and "content_summary" in cols
            and not (row.get("content_summary") or "").strip()):
        return _summarize_stored(row, stored, backup=backup)

    scraped = scrape(url)
    status = scraped["status"]

    if status != "ok":
        if "content_status" in cols:
            mapped = {"blocked": "blocked", "rate_limited": "error",
                      "gone": "gone"}.get(status, "error")
            with mysql_session() as s:
                s.execute(text(
                    "UPDATE articles SET content_status=:st, content_source=:src, "
                    "content_fetched_at=:now WHERE id=:id"
                ), {"st": mapped, "src": scraped.get("source") or "http",
                    "now": clock.now_naive(), "id": article_id})
        return {"id": article_id, "ok": False, "status": status,
                "error": scraped.get("error"), "recovered": False}

    markdown = scraped["markdown"]
    nav_only = looks_like_nav(markdown, row.get("title") or "")
    if scraped.get("container") and len(markdown.strip()) >= 400:
        # We extracted the article's own body container (Khoros
        # .lia-message-body-content etc.), so the page-chrome heuristic cannot
        # apply — it would reject a legitimate link-heavy short post.
        nav_only = False

    # Persist the body FIRST. Summarization costs Token Plan quota and can fail
    # at any moment; throwing away a body we already paid Firecrawl/HTTP for
    # would be the worst possible ordering.
    summary = ""
    summary_status = "skipped" if not summarize else "pending"
    content_status = "nav_only" if nav_only else "ok"
    body_sets = ["content=:c", "content_source=:src", "content_fetched_at=:now",
                 "fetch_status=200"]
    body_params: dict = {"c": markdown, "src": scraped.get("source") or "http",
                         "now": clock.now_naive(), "id": article_id}
    if "content_status" in cols:
        body_sets.append("content_status=:st"); body_params["st"] = content_status
    if "markdown_len" in cols:
        body_sets.append("markdown_len=:ml"); body_params["ml"] = len(markdown)
    if "content_lines" in cols:
        body_sets.append("content_lines=:cl"); body_params["cl"] = count_lines(markdown)
    with mysql_session() as s:
        s.execute(text(f"UPDATE articles SET {', '.join(body_sets)} WHERE id=:id"),
                  body_params)

    summary_error = ""
    if summarize and not nav_only:
        from .classifier import QuotaExhaustedError, get_classifier
        try:
            summary = get_classifier().summarize_content(row.get("title") or "", markdown)
            summary_status = "ok" if summary else "no_content"
            if not summary:
                nav_only = True   # model says there is nothing in there
                content_status = "nav_only"
        except QuotaExhaustedError as e:
            summary_status = "quota_exhausted"
            summary = ""
            nav_only = False
            content_status = "ok"
            summary_error = str(e)[:200]
        except Exception as e:
            summary_status = "error"
            summary = ""
            nav_only = False
            content_status = "ok"
            summary_error = str(e)[:200]

    sets = []
    params: dict = {"id": article_id}
    if "content_status" in cols:
        sets.append("content_status=:st"); params["st"] = content_status
    if "content_summary" in cols and summary:
        sets.append("content_summary=:cs"); params["cs"] = summary

    # A body we just recovered makes a previous "原文丢失" verdict wrong, and the
    # error string that used to stand in for `summary` ("LLM调用失败: HTTP Error
    # 402 …") has to go too — otherwise the classifier keeps reading it as
    # content and the daily curation pass keeps re-flagging the row.
    recovered = False
    summary_refreshed = False
    summary_repaired = False
    from .curation import ERROR_SUMMARY_RE
    if content_status == "ok" and ERROR_SUMMARY_RE.match(
            (row.get("summary") or "").strip()):
        sets.append("summary=:sum")
        params["sum"] = (summary or markdown)[:4000]
        summary_repaired = True
    if "deleted_at" in cols and row.get("deleted_at") is not None:
        if (row.get("delete_reason") or "") in ("llm_failed", "body_failed", "no_text") \
                and content_status == "ok":
            sets += ["deleted_at=NULL", "delete_reason=NULL", "delete_note=NULL"]
            recovered = True
            # The old summary_zh was derived from the error string that stood in
            # for `summary` ("LLM调用失败: HTTP Error 402 …"). Now that we have
            # the real body, replace it with the digest of that body.
            if row.get("delete_reason") == "llm_failed" and summary and "summary_zh" in cols:
                sets.append("summary_zh=:sz")
                params["sz"] = summary
                summary_refreshed = True

    if sets:
        with mysql_session() as s:
            s.execute(text(f"UPDATE articles SET {', '.join(sets)} WHERE id=:id"), params)

    backup_path = None
    if backup:
        backup_path = write_backup(row, markdown, summary)

    return {"id": article_id, "ok": True, "status": "ok",
            "content_status": content_status, "chars": len(markdown),
            "summary_chars": len(summary), "summary_status": summary_status,
            "source": scraped.get("source"),
            "recovered": recovered, "summary_refreshed": summary_refreshed,
            "summary_repaired": summary_repaired,
            "error": summary_error or None,
            "backup": backup_path}


def _summarize_stored(row: dict, stored: str, *, backup: bool = True) -> dict:
    """Fill in `content_summary` for a row whose body is already captured."""
    from .classifier import QuotaExhaustedError, get_classifier
    article_id = int(row["id"])
    summary_error = ""
    summary_status = "ok"
    summary = ""
    try:
        summary = get_classifier().summarize_content(row.get("title") or "", stored)
        summary_status = "ok" if summary else "no_content"
    except QuotaExhaustedError as e:
        summary_status = "quota_exhausted"
        summary_error = str(e)[:200]
    except Exception as e:
        summary_status = "error"
        summary_error = str(e)[:200]

    if summary:
        with mysql_session() as s:
            s.execute(text("UPDATE articles SET content_summary=:cs WHERE id=:id"),
                      {"cs": summary, "id": article_id})
    backup_path = write_backup(row, stored, summary) if backup and summary else None
    return {"id": article_id, "ok": True, "status": "ok",
            "content_status": row.get("content_status") or "ok",
            "chars": len(stored), "summary_chars": len(summary),
            "summary_status": summary_status, "source": "stored",
            "recovered": False, "summary_refreshed": False,
            "summary_repaired": False, "error": summary_error or None,
            "backup": backup_path}


def eligible_for_enrichment(source: str | None = None, limit: int = 20,
                            force: bool = False, only_failed: bool = False,
                            recover_only: bool = False,
                            summarize: bool = True,
                            ids: list[int] | None = None) -> list[dict]:
    """Rows that still need a body.

    `recover_only` targets the rows curation marked as 原文丢失/没意义 — the ones
    where a successful capture both restores the content and clears the marker.
    """
    cols = _columns_present()
    select_cols = ", ".join(
        [_BASE_CANDIDATE_COLUMNS]
        + [c for c in _OPTIONAL_CANDIDATE_COLUMNS if c in cols]
    )
    where = ["1=1"]
    params: dict = {"lim": limit}
    if recover_only:
        where.append("deleted_at IS NOT NULL AND delete_reason IN "
                     "('llm_failed','body_failed','no_text')")
    elif "deleted_at" in cols:
        # Soft-deleted rows whose verdict was "no original text" stay eligible:
        # a successful capture un-deletes them (enrich_article sets recovered).
        where.append("(deleted_at IS NULL OR delete_reason IN "
                     "('llm_failed','body_failed','no_text'))")
    if "content_status" in cols and not force:
        # Terminal verdicts must not be retried every batch (--force overrides):
        #   gone     — the URL answers 404 / serves the parent board
        #   nav_only — we got the page and it is chrome, not an article
        # Transient failures (blocked/error) stay eligible for a retry.
        where.append("(content_status IS NULL OR content_status NOT IN ('gone','nav_only'))")
    if not force and not recover_only:
        if summarize and "content_summary" in cols:
            # A body without a digest is half-done work: a quota failure in the
            # middle of a batch leaves exactly that state, and re-running should
            # finish the job instead of reporting "nothing to do".
            where.append("((content IS NULL OR content = '') "
                         "OR content_summary IS NULL OR content_summary = '')")
        else:
            where.append("(content IS NULL OR content = '')")
    if only_failed:
        where.append("(fetch_status IN (403, 404))")
    if source:
        where.append("source = :src"); params["src"] = source
    if ids:
        where.append("id IN :ids")
    # Queue order: finish half-done work (body captured, digest missing) before
    # fetching anything new, then the rows whose body fetch is known to fail,
    # then newest first.
    if "content_summary" in cols:
        priority = ("(content IS NOT NULL AND CHAR_LENGTH(content) > 0 "
                    "AND (content_summary IS NULL OR CHAR_LENGTH(content_summary) = 0)) DESC, ")
    else:
        priority = ""
    stmt = text(
        f"SELECT {select_cols} FROM articles WHERE {' AND '.join(where)} "
        f"ORDER BY {priority}(fetch_status IN (403, 404)) DESC, pub_date DESC, id DESC "
        "LIMIT :lim"
    )
    if ids:
        from sqlalchemy import bindparam
        stmt = stmt.bindparams(bindparam("ids", expanding=True))
        params["ids"] = list(ids)
    with mysql_session() as s:
        rows = s.execute(stmt, params).fetchall()
    return [dict(r._mapping) for r in rows]


def run_enrich(source: str | None = None, limit: int = 10, force: bool = False,
               only_failed: bool = False, backup: bool = True,
               summarize: bool = True, recover_only: bool = False,
               ids: list[int] | None = None) -> dict:
    """Capture + summarize a batch. Blocking; the API wraps this in a thread."""
    try:
        with _enrich_lock():
            return _run_enrich_locked(source, limit, force, only_failed, backup,
                                      summarize, recover_only, ids)
    except EnrichBusy as e:
        print(f"[enrich] skipped: {e}", file=sys.stderr)
        return {"requested": 0, "ok": 0, "failed": 0, "bodies_captured": 0,
                "summaries": 0, "nav_only": 0, "gone": 0, "recovered": 0,
                "stopped_reason": "busy (another enrich run holds the lock)",
                "firecrawl": bool(settings.firecrawl_api_key), "results": []}


def _run_enrich_locked(source: str | None = None, limit: int = 10,
                       force: bool = False, only_failed: bool = False,
                       backup: bool = True, summarize: bool = True,
                       recover_only: bool = False,
                       ids: list[int] | None = None) -> dict:
    rows = eligible_for_enrichment(source, limit, force, only_failed,
                                   recover_only, summarize, ids)
    results = []
    consecutive_failures = 0
    stopped_reason = None
    for i, row in enumerate(rows):
        try:
            res = enrich_article(row, force=force, backup=backup,
                                 summarize=summarize)
        except Exception as e:  # quota errors included — report, keep going
            res = {"id": int(row["id"]), "ok": False, "status": "exception",
                   "error": str(e)[:300]}
        results.append(res)

        if (res.get("summary_status") == "quota_exhausted"
                or "Quota exhausted" in str(res.get("error") or "")):
            stopped_reason = "quota_exhausted"
            break
        consecutive_failures = 0 if res.get("ok") else consecutive_failures + 1
        if consecutive_failures >= 5:
            # Every site refusing (no Firecrawl key → SAP Community answers 403
            # to plain fetches). Stopping beats hammering URLs pointlessly.
            stopped_reason = f"{consecutive_failures} consecutive failures"
            break

    ok = sum(1 for r in results if r.get("ok"))
    return {
        "requested": len(rows),
        "ok": ok,
        "failed": len(results) - ok,
        "bodies_captured": sum(1 for r in results
                               if r.get("content_status") in ("ok", "nav_only")),
        "summaries": sum(1 for r in results if r.get("summary_status") == "ok"),
        "nav_only": sum(1 for r in results if r.get("content_status") == "nav_only"),
        "gone": sum(1 for r in results if r.get("status") == "gone"),
        "recovered": sum(1 for r in results if r.get("recovered")),
        "stopped_reason": stopped_reason,
        "firecrawl": bool(settings.firecrawl_api_key),
        "results": results,
    }


# ----- Background job (single-flight), used by POST /api/enrich -----

_LOCK_PATH: Path = settings.sqlite_path.parent / "enrich.lock"


class EnrichBusy(RuntimeError):
    """Another process (script, timer or API job) is already fetching."""


@contextmanager
def _enrich_lock():
    """One outbound fetcher at a time, across processes.

    The per-host pacer lives in memory, so two concurrent runs (a bulk script
    plus `radar-enrich.timer`, say) would silently double the request rate at
    the very hosts we are trying not to upset. The lock makes the second caller
    exit instead.
    """
    if not _LOCAL_LOCK.acquire(blocking=False):
        raise EnrichBusy("another enrich run is active in this process")
    fh = None
    try:
        _LOCK_PATH.parent.mkdir(parents=True, exist_ok=True)
        try:
            fh = open(_LOCK_PATH, "w")
            try:
                import fcntl
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except ImportError:      # non-POSIX; in-process guard is all we have
                pass
            except OSError as e:
                raise EnrichBusy(f"{_LOCK_PATH} is held by pid {_read_pid()}") from e
            fh.write(str(os.getpid()))
            fh.flush()
        except EnrichBusy:
            raise
        yield
    finally:
        if fh is not None:
            try:
                import fcntl
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
            except Exception:
                pass
            fh.close()
        _LOCAL_LOCK.release()


@contextmanager
def network_guard():
    """Cross-process guard for *any* outbound request path.

    The fetchers used to bypass this lock entirely: `_Pacer`
    and `enrich.lock` only covered enrich, while `/api/fetch`, the in-process
    scheduler and the hourly `fetch_sources.py` could all run at once — so the
    effective rate was "processes × pacer" and the comment promising otherwise
    was simply wrong. Fetchers now hold the same lock for the duration of their
    run; a second fetch (or enrich) exits quietly instead of doubling the rate
    at hosts that answer 403 to bursts.

    Raises EnrichBusy when someone else holds it.
    """
    with _enrich_lock():
        yield


def _read_pid(attempts: int = 3) -> str:
    """The pid of the process holding the lock (best effort — it may be mid-write)."""
    for i in range(max(1, attempts)):
        try:
            value = _LOCK_PATH.read_text().strip()
            if value:
                return value
        except Exception:
            pass
        time.sleep(0.1 * (i + 1))
    return "?"


_LOCAL_LOCK = threading.Lock()
_JOB_PATH: Path = settings.sqlite_path.parent / "enrich_state.json"
_job_lock = threading.Lock()
_job: dict | None = None


def _write_job(state: dict) -> None:
    # tmp + rename so a SIGKILL mid-write never leaves a truncated file
    # that json.loads() can't parse on the next startup.
    try:
        _JOB_PATH.parent.mkdir(parents=True, exist_ok=True)
        tmp = _JOB_PATH.with_suffix(".json.tmp")
        tmp.write_text(
            json.dumps(state, ensure_ascii=False, default=str, indent=2),
            encoding="utf-8",
        )
        tmp.replace(_JOB_PATH)
    except Exception:
        pass


def job_state() -> dict:
    with _job_lock:
        if _job is not None:
            return dict(_job)
    if _JOB_PATH.exists():
        try:
            return json.loads(_JOB_PATH.read_text(encoding="utf-8"))
        except Exception:
            pass
    return {"running": False, "result": None}


def start_job(source: str | None = None, limit: int = 10, force: bool = False,
              only_failed: bool = False, summarize: bool = True,
              recover_only: bool = False) -> dict:
    """Start the enrichment runner in a daemon thread. Single-flight."""
    global _job
    with _job_lock:
        if _job and _job.get("running"):
            return {"started": False, "reason": "already running", "state": dict(_job)}
        _job = {"running": True, "source": source, "limit": limit,
                "started_at": clock.iso(clock.now()), "result": None}
        _write_job(_job)

    def _runner():
        global _job
        try:
            result = run_enrich(source=source, limit=limit, force=force,
                                only_failed=only_failed, summarize=summarize,
                                recover_only=recover_only)
        except Exception as e:
            result = {"error": str(e)[:500]}
        with _job_lock:
            _job = {"running": False, "source": source, "limit": limit,
                    "started_at": (_job or {}).get("started_at"),
                    "finished_at": clock.iso(clock.now()),
                    "result": result}
            _write_job(_job)

    t = threading.Thread(target=_runner, name="radar-enrich", daemon=True)
    t.start()
    return {"started": True}
