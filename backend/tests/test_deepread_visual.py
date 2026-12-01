"""Offline tests for the on-demand Archify visual edition.

No Node and no network: the renderer call is monkeypatched, while the Markdown
builder and cache/reuse rules are exercised directly.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
os.environ.setdefault("DB_NAME", "unused")
os.environ.setdefault("SQLITE_PATH", "/tmp/radar-visual-test.db")
os.environ.setdefault("LLM_API_KEY", "test-key")

import pytest

from radar.deepread import visual

ARTICLE = {
    "id": 42,
    "title": "把 Agent 的记忆做小：一次上下文预算实验",
    "source": "SAP-RSS",
    "pub_date": "2026-11-20",
    "link": "https://example.com/article",
}

REPORT = {
    "verdict": "must_read",
    "verdict_reason": "它把预算问题量化了。",
    "one_liner": "上下文预算比模型能力更早成为瓶颈。",
    "why_read": "你正在做检索与精读链路。",
    "outline": [
        {"heading": "问题", "summary": "窗口不是越大越好。"},
        {"heading": "实验", "summary": "三组预算下的完成率。"},
        {"heading": "结论", "summary": "先丢工具返回。"},
    ],
    "key_points": [
        {"claim": "预算紧时先丢工具|返回。", "evidence": "先丢工具返回", "note": "与常见做法相反。"},
    ],
    "terms": [{"term": "context budget", "gloss": "上下文配额。"}],
    "caveats": ["样本只有一次实验。"],
    "actions": ["套到自己的检索链路上。"],
    "questions": ["拐点在哪里？"],
    "related": [
        {"title": "真实检索结果", "url": "https://example.com/hit-1", "why": "后续讨论。"},
        {"title": "坏链接", "url": "javascript:alert(1)", "why": "应被丢弃。"},
    ],
    "limitations": ["未联网。"],
}


def test_worth_visualizing_needs_structure() -> None:
    assert visual.worth_visualizing(REPORT) is True
    assert visual.worth_visualizing({"outline": [], "key_points": []}) is False
    assert visual.worth_visualizing({"outline": [{"heading": "一"}], "key_points": []}) is False


def test_build_markdown_follows_explainer_grammar() -> None:
    markdown = visual.build_markdown(ARTICLE, REPORT)
    assert markdown.startswith("# 把 Agent 的记忆做小")
    assert "**必读**：" in markdown
    assert "@workflow id=structure-flow" in markdown
    assert "@steps id=structure-steps" in markdown
    assert "@callout id=caveats-note" in markdown
    assert "| 观点 | 原文 | 解读 |" in markdown
    assert "| 预算紧时先丢工具\\|返回。" in markdown
    assert "javascript:" not in markdown
    assert "https://example.com/hit-1" in markdown


def test_build_markdown_rejects_a_thin_report() -> None:
    with pytest.raises(visual.VisualNotWorthy):
        visual.build_markdown(ARTICLE, {"outline": [], "key_points": []})


def _enable_render(monkeypatch, tmp_path, calls):
    monkeypatch.setattr(visual, "cli_path", lambda: Path("/tmp/fake-archify.mjs"))
    monkeypatch.setattr(visual.shutil, "which", lambda name: "/usr/bin/node")
    monkeypatch.setattr(visual.settings, "deepread_visual_enabled", True, raising=False)
    monkeypatch.setattr(visual.settings, "deepread_visual_dir", str(tmp_path), raising=False)
    monkeypatch.setattr(visual.settings, "node_bin", "node", raising=False)

    def fake_run(cli, markdown_path, output_path):
        calls.append((cli, markdown_path, output_path))
        assert markdown_path.read_text(encoding="utf-8").startswith("# ")
        output_path.write_text("<html>visual</html>", encoding="utf-8")
        return {"ok": True, "durationMs": 1}

    monkeypatch.setattr(visual, "_run_archify", fake_run)


def test_render_reuses_the_same_article_report(monkeypatch, tmp_path) -> None:
    calls = []
    _enable_render(monkeypatch, tmp_path, calls)

    first = visual.render(ARTICLE, REPORT)
    assert first["cached"] is False
    assert first["url"].startswith("/visuals/deepread/article-42-")
    assert (tmp_path / first["url"].rsplit("/", 1)[-1]).is_file()
    assert len(calls) == 1

    second = visual.render(ARTICLE, REPORT)
    assert second["cached"] is True
    assert second["url"] == first["url"]
    assert len(calls) == 1

    forced = visual.render(ARTICLE, REPORT, force=True)
    assert forced["cached"] is False
    assert len(calls) == 2


def test_render_without_cli_is_unavailable(monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(visual, "cli_path", lambda: None)
    monkeypatch.setattr(visual.settings, "deepread_visual_enabled", True, raising=False)
    with pytest.raises(visual.VisualUnavailable):
        visual.render(ARTICLE, REPORT)


def test_generate_for_cached_requires_a_report() -> None:
    with pytest.raises(visual.VisualMissing):
        visual.generate_for_cached(ARTICLE, {"report": None})


def test_safe_url_rejects_local_and_code_schemes() -> None:
    assert visual._safe_url("https://example.com/a") == "https://example.com/a"
    assert visual._safe_url("javascript:alert(1)") == ""
    assert visual._safe_url("file:///etc/passwd") == ""
