"""Structured output of the close-reading agent.

The report is the contract between the agent and the panel: every field below
has a designed place on screen, so adding a field here means adding a section
in `frontend/src/deepread.jsx` too. Keep the schema flat and forgiving — a
model that omits one optional list should still produce a usable report.
"""
from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field


class OutlineItem(BaseModel):
    heading: str = Field(description="这一节在讲什么（短标题，不超过 24 字）")
    summary: str = Field(description="这一节的论证或步骤，一到两句")


class KeyPoint(BaseModel):
    claim: str = Field(description="作者的核心主张，一句话")
    evidence: str = Field(
        default="",
        description="原文中的支撑句，用「」包裹；找不到原文依据时留空",
    )
    note: str = Field(default="", description="你的解读：为什么重要 / 是否成立")


class Term(BaseModel):
    term: str = Field(description="术语、产品名或缩写")
    gloss: str = Field(description="面向中文开发者的解释，一到两句")


class RelatedItem(BaseModel):
    title: str
    url: str
    site: str = ""
    date: str = ""
    why: str = Field(default="", description="它和本文的关系，一句话")


class DeepReadReport(BaseModel):
    """What the reader sees. `verdict` drives the page's one loud element."""

    verdict: Literal["must_read", "skim", "skip"] = Field(
        description="must_read=值得现在读完；skim=可快读/只看结构；skip=可以略过"
    )
    verdict_reason: str = Field(description="为什么给这个判断，一到两句")
    one_liner: str = Field(description="全文一句话结论，不超过 60 字")
    why_read: str = Field(description="对这位读者为什么值得读（或为什么不必读）")
    outline: list[OutlineItem] = Field(
        default_factory=list, description="文章结构：3 到 6 节"
    )
    key_points: list[KeyPoint] = Field(
        default_factory=list, description="3 到 6 个核心观点"
    )
    terms: list[Term] = Field(
        default_factory=list, description="0 到 6 个需要解释的术语"
    )
    caveats: list[str] = Field(
        default_factory=list,
        description="作者没说的、证据不足的、或落地时会踩的坑（0 到 4 条）",
    )
    actions: list[str] = Field(
        default_factory=list,
        description="读者可以立刻执行的动作（0 到 4 条，具体到命令/文件/步骤）",
    )
    questions: list[str] = Field(
        default_factory=list, description="值得继续追问或验证的问题（0 到 4 条）"
    )
    related: list[RelatedItem] = Field(
        default_factory=list,
        description="延伸阅读：只能引用 search_web 返回过的结果，0 到 6 条",
    )
    limitations: list[str] = Field(
        default_factory=list,
        description="这次精读的局限（没有联网、正文不完整、只读到某一段等）",
    )

    def tidy(self) -> "DeepReadReport":
        """Trim model chatter and implausible list sizes before caching."""

        def clean(value: str, limit: int = 1200) -> str:
            text = " ".join(str(value or "").split()).strip()
            return text[:limit]

        def clean_list(values: list[str], limit: int, item_limit: int = 400) -> list[str]:
            out: list[str] = []
            seen: set[str] = set()
            for raw in values or []:
                text = clean(raw, item_limit)
                if text and text not in seen:
                    seen.add(text)
                    out.append(text)
            return out[:limit]

        self.verdict_reason = clean(self.verdict_reason, 500)
        self.one_liner = clean(self.one_liner, 200)
        self.why_read = clean(self.why_read, 1600)
        self.outline = [
            OutlineItem(heading=clean(o.heading, 80), summary=clean(o.summary, 400))
            for o in self.outline[:6]
            if clean(o.heading, 80)
        ]
        self.key_points = [
            KeyPoint(
                claim=clean(k.claim, 400),
                evidence=clean(k.evidence, 400),
                note=clean(k.note, 600),
            )
            for k in self.key_points[:7]
            if clean(k.claim, 400)
        ]
        self.terms = [
            Term(term=clean(t.term, 60), gloss=clean(t.gloss, 500))
            for t in self.terms[:6]
            if clean(t.term, 60)
        ]
        self.caveats = clean_list(self.caveats, 4)
        self.actions = clean_list(self.actions, 4)
        self.questions = clean_list(self.questions, 4)
        self.related = [
            RelatedItem(
                title=clean(r.title, 200),
                url=str(r.url or "").strip(),
                site=clean(r.site, 60),
                date=clean(r.date, 40),
                why=clean(r.why, 400),
            )
            for r in self.related[:6]
            if str(r.url or "").startswith(("http://", "https://"))
        ]
        self.limitations = clean_list(self.limitations, 4, 300)
        return self


class SearchHit(BaseModel):
    """One DeepSeek Search result, already trimmed for both model and UI."""

    id: str  # s1, s2 … stable within a run
    title: str
    url: str
    site: str = ""
    date: str = ""
    authority: int | None = None
    rerank: float | None = None
    snippet: str = ""
    summary: str = ""


class SearchLogItem(BaseModel):
    query: str
    count: int = 0
    error: str | None = None
    hits: list[SearchHit] = Field(default_factory=list)


