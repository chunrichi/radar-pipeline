"""On-demand Archify visual edition of one close-reading report.

The close-reading agent never calls Archify. After a report is cached the reader
can ask the panel for a visual edition; this module turns the *validated report*
into an Archify explainer and renders it with the Archify CLI. The page is built
from report fields only, so it cannot introduce claims or links the report did
not already pass through `_finalize`.

Archify is a build tool, not a service: the renderer is optional and the feature
degrades to unavailable when the CLI or Node.js is missing. Rendered pages are
written under `frontend/public/visuals/deepread/` so the existing Vite frontend
serves them at `/visuals/deepread/...` without another process.
"""
from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
import sys
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Any

from .. import clock
from ..config import settings


class VisualError(Exception):
    """Every failure carries a stable code for the panel."""

    code = "visual_error"

    def __init__(self, message: str, *, detail: str = ""):
        super().__init__(message)
        self.message = message
        self.detail = detail


class VisualUnavailable(VisualError):
    code = "visual_unavailable"


class VisualRenderError(VisualError):
    code = "visual_failed"


class VisualNotWorthy(VisualError):
    code = "visual_not_worthy"


class VisualMissing(VisualError):
    code = "deepread_none"


_REPO_ROOT = Path(__file__).resolve().parents[3]
_DEFAULT_DIR = _REPO_ROOT / "frontend" / "public" / "visuals" / "deepread"
_CLI_CANDIDATES = (
    "tools/archify/archify/bin/archify.mjs",
    "tmp/archify-src/archify/bin/archify.mjs",
)
_VERDICT = {"must_read": "必读", "skim": "快读", "skip": "略过"}
QUOTE = chr(34)


def output_dir() -> Path:
    configured = (settings.deepread_visual_dir or "").strip()
    path = Path(configured).expanduser() if configured else _DEFAULT_DIR
    return path


def cli_path() -> Path | None:
    """The pinned Archify CLI, if this deployment installed one."""
    configured = (settings.archify_cli or "").strip()
    candidates: list[Path] = []
    if configured:
        candidates.append(Path(configured).expanduser())
    candidates.extend(_REPO_ROOT / item for item in _CLI_CANDIDATES)
    for path in candidates:
        try:
            if path.is_file():
                return path
        except OSError:
            continue
    return None


def available() -> bool:
    if not settings.deepread_visual_enabled:
        return False
    return cli_path() is not None and shutil.which(settings.node_bin or "node") is not None


def worth_visualizing(report: dict[str, Any]) -> bool:
    """A visual page needs a real structure to draw, not just a verdict."""
    outline = report.get("outline") or []
    points = report.get("key_points") or []
    return len(outline) >= 3 or len(points) >= 3


def _clean(value: Any, limit: int = 600) -> str:
    return " ".join(str(value or "").split()).strip()[:limit]


def _prose(value: Any, limit: int = 700) -> str:
    """Plain explainer prose: no directives, headings, HTML or emphasis."""
    text = _clean(value, limit)
    text = text.replace("|", "｜").replace("`", "ˋ")
    text = text.replace("*", "＊").replace("<", "‹").replace(">", "›")
    text = text.replace("[", "［").replace("]", "］")
    text = text.replace("{", "｛").replace("}", "｝")
    if text[:1] == "#":
        text = "＃" + text[1:]
    elif text[:1] == "@":
        text = "＠" + text[1:]
    elif text[:1] == "-":
        text = "－" + text[1:]
    elif text[:1] == "+":
        text = "＋" + text[1:]
    return text


def _cell(value: Any, limit: int = 300) -> str:
    text = _clean(value, limit).replace("|", "\\|")
    text = text.replace("`", "ˋ").replace("<", "‹").replace(">", "›")
    text = text.replace("{", "｛").replace("}", "｝")
    return text


def _link_text(value: Any, limit: int = 160) -> str:
    return _cell(value, limit).replace("[", "［").replace("]", "］")


def _node(value: Any, limit: int = 18) -> str:
    text = _cell(value, limit)
    return text or "章节"


def _safe_url(value: Any) -> str:
    url = str(value or "").strip()
    if not url.startswith(("http://", "https://")):
        return ""
    if any(ch in url for ch in (" ", "\t", "\r", "\n", "<", ">", "(", ")")):
        return ""
    return url


def _scope(article: dict[str, Any]) -> str:
    parts = ["精读", _clean(article.get("source"), 40), _clean(article.get("pub_date"), 20)]
    return " · ".join(part for part in parts if part)[:120]


def _quoted(value: Any, limit: int = 240) -> str:
    """A JSON string literal, safe inside an Archify directive argument."""
    return json.dumps(_clean(value, limit), ensure_ascii=False)


def build_markdown(article: dict[str, Any], report: dict[str, Any]) -> str:
    """Turn one validated report into Archify explainer Markdown.

    The grammar is deliberately narrow: one conclusion paragraph, up to four
    reason bullets, then `##` panels. Every table cell is escaped; the page
    never receives raw model Markdown.
    """
    if not worth_visualizing(report):
        raise VisualNotWorthy("这份精读没有足够的结构，画出来不会比报告更好读。")

    title = _clean(article.get("title"), 120) or "一篇精读"
    verdict = _VERDICT.get(str(report.get("verdict") or ""), _clean(report.get("verdict"), 20))
    one_liner = _prose(report.get("one_liner"), 220)
    reason = _prose(report.get("verdict_reason"), 320)
    why = _prose(report.get("why_read"), 900)

    lines: list[str] = [f"# {_prose(title, 120)} {{#deepread-{int(article.get('id') or 0)}}}", ""]
    conclusion = f"**{verdict}**：{one_liner}"
    if reason:
        conclusion += f" {reason}"
    lines.extend([conclusion, ""])
    points = report.get("key_points") or []
    for point in points[:4]:
        claim = _prose(point.get("claim"), 240)
        if claim:
            lines.append(f"- {claim}")
    if points[:4]:
        lines.append("")

    lines.append(f"@answer scope={_quoted(_scope(article))}")
    lines.append("@meta locale=zh-CN style=editorial")
    article_url = _safe_url(article.get("link"))
    if article_url:
        lines.append(f"@source article title={_quoted(title, 80)} url={article_url}")
    lines.append("")

    if why:
        lines.extend(["## 为什么值得读 {#why}", "", why, ""])

    outline = [item for item in (report.get("outline") or []) if _node(item.get("heading"))][:6]
    if len(outline) >= 3:
        lines.extend(["## 文章结构 {#structure}", ""])
        lines.append(f"@workflow id=structure-flow title={_quoted('文章结构')}")
        lines.append("| role backend | 文章章节 |")
        for index, item in enumerate(outline, 1):
            lines.append(f"| sec{index} | {_node(item.get('heading'))} | backend |")
        for index in range(len(outline) - 1):
            lines.append(f"| sec{index + 1} > sec{index + 2} | |")
        lines.append("")
        lines.append("@steps id=structure-steps")
        for index, item in enumerate(outline, 1):
            detail = _cell(item.get("summary"), 220) or "—"
            lines.append(f"| sec{index} | {_node(item.get('heading'))} | {detail} | structure-flow | sec{index} |")
        lines.append("")
    elif outline:
        lines.extend(["## 文章结构 {#structure}", ""])
        for item in outline:
            heading_text = _prose(item.get("heading"), 80)
            summary = _prose(item.get("summary"), 260)
            lines.append(f"- **{heading_text}**：{summary}" if summary else f"- **{heading_text}**")
        lines.append("")

    if points:
        lines.extend(["## 核心观点 {#points}", ""])
        lines.append("| 观点 | 原文 | 解读 |")
        lines.append("| --- | --- | --- |")
        for point in points[:6]:
            claim = _cell(point.get("claim"), 180)
            evidence = _cell(point.get("evidence"), 180) or "作者未给原文"
            note = _cell(point.get("note"), 220) or "—"
            lines.append(f"| {claim} | {evidence} | {note} |")
        lines.append("")

    terms = [term for term in (report.get("terms") or []) if _cell(term.get("term"), 40)][:6]
    if terms:
        lines.extend(["## 术语 {#terms}", "", "@facts id=terms-table"])
        for term in terms:
            lines.append(f"| {_cell(term.get('term'), 40)} | {_cell(term.get('gloss'), 220)} |")
        lines.append("")

    caveats = [text for text in (report.get("caveats") or []) if _prose(text, 260)]
    limits = [text for text in (report.get("limitations") or []) if _prose(text, 260)]
    notices = (caveats + limits)[:6]
    if notices:
        lines.extend(["## 要注意 {#caveats}", "", f"@callout id=caveats-note level=warning title={_quoted('读之前要知道')}"])
        for text in notices:
            lines.append(f"| {_cell(text, 300)} |")
        lines.append("")

    actions = [text for text in (report.get("actions") or []) if _prose(text, 260)][:4]
    if actions:
        lines.extend(["## 可以立即做 {#actions}", ""])
        for text in actions:
            lines.append(f"- [ ] {_prose(text, 260)}")
        lines.append("")

    questions = [text for text in (report.get("questions") or []) if _prose(text, 260)][:4]
    if questions:
        lines.extend(["## 继续追问 {#questions}", ""])
        for text in questions:
            lines.append(f"- {_prose(text, 260)}")
        lines.append("")

    related: list[tuple[str, str, str]] = []
    for item in report.get("related") or []:
        url = _safe_url(item.get("url"))
        if not url:
            continue
        related.append((_link_text(item.get("title"), 160) or url, url, _prose(item.get("why"), 200)))
        if len(related) >= 6:
            break
    if related:
        lines.extend(["## 延伸阅读 {#related}", ""])
        for title_text, url, note in related:
            suffix = f" — {note}" if note else ""
            lines.append(f"- [{title_text}]({url}){suffix}")
        lines.append("")

    return "\n".join(lines).rstrip() + "\n"


def _report_digest(article: dict[str, Any], report: dict[str, Any]) -> str:
    payload = json.dumps(
        {"title": article.get("title"), "url": article.get("link"), "report": report},
        ensure_ascii=False, sort_keys=True,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:12]


def _parse_receipt(stdout: str) -> dict[str, Any]:
    text = (stdout or "").strip()
    if not text:
        return {}
    for candidate in (text, text.splitlines()[-1]):
        try:
            value = json.loads(candidate)
            if isinstance(value, dict):
                return value
        except ValueError:
            continue
    needle = "{" + QUOTE + "schemaVersion" + QUOTE
    start = text.find(needle)
    if start >= 0:
        try:
            value = json.loads(text[start:])
            if isinstance(value, dict):
                return value
        except ValueError:
            pass
    return {}


def _run_archify(cli: Path, markdown_path: Path, output_path: Path) -> dict[str, Any]:
    node = settings.node_bin or "node"
    try:
        proc = subprocess.run(
            [node, str(cli), "finalize", "explainer", str(markdown_path), str(output_path), "--json"],
            cwd=str(_REPO_ROOT),
            check=False,
            capture_output=True,
            text=True,
            timeout=max(int(settings.deepread_visual_timeout_s or 60), 10),
        )
    except FileNotFoundError as exc:
        raise VisualUnavailable("服务器找不到 node，无法渲染图解版。") from exc
    except subprocess.TimeoutExpired as exc:
        raise VisualRenderError("图解版渲染超时，请稍后再试。") from exc
    receipt = _parse_receipt(proc.stdout)
    if proc.returncode != 0 or not receipt.get("ok"):
        diagnostics = receipt.get("diagnostics") or []
        message = ""
        if diagnostics and isinstance(diagnostics[0], dict):
            message = str(diagnostics[0].get("message") or "")
        detail = (message or (proc.stderr or proc.stdout or "").strip())[:300]
        print(f"[deepread] archify render failed: {detail}", file=sys.stderr)
        raise VisualRenderError("图解版没有生成成功。", detail=detail)
    return receipt


def render(article: dict[str, Any], report: dict[str, Any], *, force: bool = False) -> dict[str, Any]:
    """Render or reuse the visual edition for one cached report."""
    if not worth_visualizing(report):
        raise VisualNotWorthy("这份精读没有足够的结构，画出来不会比报告更好读。")
    cli = cli_path()
    if cli is None or not settings.deepread_visual_enabled:
        raise VisualUnavailable("服务器没有安装 Archify CLI，图解版暂不可用。")
    node = settings.node_bin or "node"
    if shutil.which(node) is None:
        raise VisualUnavailable("服务器找不到 node，图解版暂不可用。")

    article_id = int(article.get("id") or 0)
    digest = _report_digest(article, report)
    directory = output_dir()
    try:
        directory.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise VisualRenderError("图解版目录不可写。", detail=str(exc)[:200]) from exc
    name = f"article-{article_id}-{digest}.html"
    target = directory / name
    if target.is_file() and not force:
        return {
            "url": f"/visuals/deepread/{name}",
            "cached": True,
            "bytes": target.stat().st_size,
            "generated_at": clock.iso(datetime.fromtimestamp(target.stat().st_mtime)),
        }

    markdown = build_markdown(article, report)
    with tempfile.TemporaryDirectory(prefix=".archify-", dir=str(directory)) as temp:
        markdown_path = Path(temp) / "candidate.archify.md"
        markdown_path.write_text(markdown, encoding="utf-8")
        # Render beside the draft, then move only the page into public/ so
        # Archify's receipts never become public static files.
        staged = Path(temp) / "visual.html"
        receipt = _run_archify(cli, markdown_path, staged)
        if not staged.is_file() or staged.stat().st_size == 0:
            raise VisualRenderError("图解版没有写出文件。")
        shutil.move(str(staged), str(target))
    if not target.is_file() or target.stat().st_size == 0:
        raise VisualRenderError("图解版没有写出文件。")

    for stale in directory.glob(f"article-{article_id}-*.html"):
        if stale != target:
            try:
                stale.unlink()
            except OSError:
                pass

    return {
        "url": f"/visuals/deepread/{name}",
        "cached": False,
        "bytes": target.stat().st_size,
        "generated_at": clock.iso(clock.now()),
        "duration_ms": receipt.get("durationMs"),
    }


def generate_for_cached(article: dict[str, Any], cached: dict[str, Any]) -> dict[str, Any]:
    report = (cached or {}).get("report")
    if not isinstance(report, dict) or not report:
        raise VisualMissing("这篇文章还没有精读。")
    return render(article, report)
