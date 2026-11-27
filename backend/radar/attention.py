"""Attention stage: the scores the LLM cannot supply, plus behavior rollup.

Three pieces, in the order a row passes through them:

1. Corpus-relative novelty + topic heat (``lexical.py``)
   - ``novelty_signal`` = the documented composition of the LLM's
     ``novelty_llm`` and ``1 - max cosine`` against the classified corpus.
   - ``topic_heat`` = how hot the subject is right now (freshness of the
     topic's newest article, how many recent articles cover it, whether the
     story repeats). Shown as 热门度.
   Both are lexical and local: no network, no quota, and a provenance that can
   be explained. This replaced an embedding path that could never succeed —
   see the module docstring in ``lexical.py`` for the measurements.

2. Behavior-based score (``aggregate_user_signals``)
   - Rolls ``user_signals`` (view / open / star / dwell / skip) into
     ``user_signal_score``, decayed with a 72h half-life. Still NULL for a row
     nobody has read, which is the honest value: this is one reader's behavior,
     not a community metric, and it enters ``rank_score`` as a small nudge
     rather than a pillar.

3. ``rank_score`` composition (``recompute_rank_scores``)
   - Weights renormalize over the signals a row actually has, so a row that
     never went through a stage is not silently punished for it.

The stage is cheap enough to run after every classify batch (``run_rank_pass``,
spawned as a followup), which is what keeps 新颖度/热门度 from going stale.
"""
from __future__ import annotations

import math
import threading
import time
from datetime import datetime, timedelta
from typing import Iterable

from sqlalchemy import text

from . import clock, lexical, personalize
from .db import mysql_session, run_with_retry
from .schema import eligible as _eligible


# Building the corpus index costs ~1s and ~100 MB for the vectors + postings at
# today's 2,650 documents, and it grows with the corpus. The classify followup
# can spawn several of these at once (one daemon thread per attempt, per
# source), so the heavy part is serialized: the second caller waits instead of
# allocating a second copy.
_CORPUS_LOCK = threading.Lock()

# How recent a row must be to be re-scored on every followup run. topic_heat is
# time-dependent by construction (freshness decays with a 30-day half-life and
# activity is counted over 90 days), so a value written once would keep claiming
# "hot right now" months later. Everything inside this window — roughly what the
# reading surfaces actually show — is refreshed on every run; older rows are
# refreshed by `backfill_scores.py --force`.
REFRESH_RECENT_DAYS = 30


# ----- corpus plumbing ----------------------------------------------------

def _has_columns(s) -> set[str]:
    from .config import settings
    return {r[0] for r in s.execute(text(
        "SELECT COLUMN_NAME FROM information_schema.COLUMNS "
        "WHERE TABLE_SCHEMA=:db AND TABLE_NAME='articles'"
    ), {"db": settings.db_name}).fetchall()}


def _corpus_sql() -> str:
    """Every live classified article, oldest-to-newest irrelevant: the corpus."""
    return f"""
        SELECT a.id, a.title,
               COALESCE(NULLIF(a.summary_zh, ''), a.summary, '') AS body,
               a.novelty_llm, COALESCE(a.pub_date, a.created_at) AS ts
        FROM articles a
        WHERE a.category IS NOT NULL AND a.category <> ''
          AND {_eligible('a')}
        ORDER BY a.pub_date DESC, a.id DESC
    """


def _corpus_docs(rows) -> list[tuple[int, str]]:
    return [(r.id, f"{r.title or ''}\n{(r.body or '')[:1500]}") for r in rows]


def _age_days(ts: datetime | None, now: datetime | None = None) -> float | None:
    if ts is None:
        return None
    reference = now or clock.now_naive()
    return max(0.0, (reference - ts).total_seconds() / 86400.0)


def compute_corpus_scores(limit: int | None = None,
                          source: str | None = None,
                          only_missing: bool = True,
                          force: bool = False,
                          offset: int = 0,
                          refresh_recent_days: int = 0) -> dict:
    """Fill ``novelty_signal`` and ``topic_heat`` for classified articles.

    The corpus is every live classified article (not a time window): "have I
    already got this story?" is a question about the whole archive. Heat's own
    recency filtering happens inside ``lexical.profile``.

    ``only_missing`` skips rows that already carry both scores; ``force``
    recomputes every selected row (used by the backfill script after formula
    changes). ``refresh_recent_days`` widens the selection to also re-score
    rows published inside that window, so time-dependent heat does not go stale
    on the articles the reading surfaces show. ``offset`` is only meaningful
    together with ``limit`` and with a stable ordering (``force`` sweeps).
    """
    with mysql_session() as s:
        cols = _has_columns(s)
        if "novelty_signal" not in cols:
            return {"scored": 0, "reason": "novelty_signal column missing"}
        has_heat = "topic_heat" in cols

        corpus = s.execute(text(_corpus_sql())).fetchall()
        if not corpus:
            return {"scored": 0, "reason": "empty corpus"}

        where = ["a.category IS NOT NULL AND a.category <> ''", _eligible("a")]
        params: dict = {}
        if source:
            where.append("a.source = :src")
            params["src"] = source
        if only_missing and not force:
            if has_heat:
                stale = "(a.novelty_signal IS NULL OR a.topic_heat IS NULL)"
            else:
                stale = "a.novelty_signal IS NULL"
            if refresh_recent_days > 0:
                where.append(f"({stale} OR COALESCE(a.pub_date, a.created_at) "
                             f">= :recent_since)")
                params["recent_since"] = (clock.now_naive()
                                          - timedelta(days=refresh_recent_days))
            else:
                where.append(stale)
        stmt = text(f"""
            SELECT a.id, a.title, a.novelty_llm,
                   COALESCE(NULLIF(a.summary_zh, ''), a.summary, '') AS body
            FROM articles a
            WHERE {' AND '.join(where)}
            ORDER BY a.pub_date DESC, a.id DESC
            {'LIMIT :lim' if limit else ''}
            {'OFFSET :off' if (limit and offset) else ''}
        """)
        if limit:
            params["lim"] = limit
        if limit and offset:
            params["off"] = offset
        targets = s.execute(stmt, params).fetchall()
    if not targets:
        return {"scored": 0, "corpus": len(corpus), "targets": 0}

    with _CORPUS_LOCK:
        vectors = lexical.tfidf_vectors(_corpus_docs(corpus))
        index = lexical.LexicalIndex(vectors)
        ages = {r.id: _age_days(r.ts) for r in corpus}

        updates: list[dict] = []
        for row in targets:
            vec = vectors.get(row.id)
            if not vec:
                continue
            prof = lexical.profile(index, row.id, vec, ages)
            updates.append({
                "id": row.id,
                "nov": lexical.novelty_signal(row.novelty_llm, prof.max_sim),
                "heat": lexical.topic_heat(
                    topic_recent=prof.topic_recent,
                    similar_count=prof.similar_count,
                    newest_member_age_days=prof.newest_member_age_days),
            })
    if updates:
        sets = "novelty_signal=:nov" + (", topic_heat=:heat" if has_heat else "")
        with mysql_session() as s:
            run_with_retry(
                lambda: s.execute(text(f"UPDATE articles SET {sets} WHERE id=:id"),
                                  updates))
    return {"scored": len(updates), "corpus": len(corpus),
            "targets": len(targets), "topic_heat": has_heat}


# ----- Behavior signal aggregation -----

SIGNAL_WEIGHTS = {
    "view": 0.05,
    "open": 0.20,
    "star": 0.50,
    "dwell": 0.30,    # multiplied by log10(seconds+1) at use-time
    "skip": -0.20,
}

SIGNAL_HALF_LIFE_HOURS = 72  # half-life for behavioral decay


def _decay(hours_old: float, half_life_hours: float = SIGNAL_HALF_LIFE_HOURS) -> float:
    return 0.5 ** (hours_old / half_life_hours)


def _roll_signals(events: list[tuple[str, float | None, datetime]],
                  decision: tuple[str, datetime] | None,
                  now: datetime) -> float:
    """One article's behavior score: non-decision events + newest decision.

    A star is a *decision*, not an accumulating event. The old formula summed
    every star ever recorded, so un-starring (which writes `skip`) added -0.20
    next to the old +0.50 and the row stayed dominated by a favorite the reader
    had already changed their mind about. Here the newest star/skip wins and
    all older decisions are ignored; view/dwell keep their usual decay.
    """
    score = 0.0
    for ev, val, ts in events:
        if ev in ("star", "skip"):
            continue
        weight = SIGNAL_WEIGHTS.get(ev, 0.0)
        if weight == 0.0:
            continue
        hours_old = max(0.0, (now - ts).total_seconds() / 3600.0)
        if ev == "dwell" and val:
            # log10(seconds+1) — 1s=0.3, 10s=1.04, 60s=1.78, 600s=2.78
            magnitude = math.log10(float(val) + 1.0)
        else:
            magnitude = 1.0
        score += weight * magnitude * _decay(hours_old)

    if decision is not None:
        ev, ts = decision
        weight = SIGNAL_WEIGHTS.get(ev, 0.0)
        if weight:
            hours_old = max(0.0, (now - ts).total_seconds() / 3600.0)
            score += weight * _decay(hours_old)

    # Squash via sigmoid-ish to 0..1
    return round(1.0 / (1.0 + math.exp(-3.0 * score)), 3)


def _newest_decisions(article_ids: list[int]) -> dict[int, tuple[str, datetime]]:
    """Newest star/skip row per article, regardless of the 7-day window.

    The decision can be older than the window while a fresh view is inside it
    (star in September, re-read in November); looking only at recent rows would
    resurrect the stale star. `MAX(id)` is the true write order — `ts` has
    millisecond resolution and two taps in one second must not tie.
    """
    if not article_ids:
        return {}
    from sqlalchemy import bindparam
    stmt = text("""
        SELECT s.article_id, s.event, s.ts
        FROM user_signals s
        JOIN (SELECT article_id, MAX(id) AS mid FROM user_signals
              WHERE event IN ('star','skip') GROUP BY article_id) x
          ON x.mid = s.id
        WHERE s.article_id IN :ids
    """).bindparams(bindparam("ids", expanding=True))
    with mysql_session() as s:
        rows = s.execute(stmt, {"ids": article_ids}).fetchall()
    return {int(r.article_id): (r.event, r.ts) for r in rows}


def aggregate_user_signals(article_ids: Iterable[int] | None = None,
                           since_hours: int = 24 * 7) -> int:
    """Roll up user_signals into ``articles.user_signal_score``.

    If article_ids is None, it scores every article with a signal in the
    window (cheap incremental run). The newest star/skip decision is looked up
    outside that window so an un-star is never outweighed by an older star.
    """
    with mysql_session() as s:
        cols = _has_columns(s)
        if "user_signal_score" not in cols:
            return 0
        since = clock.now_naive() - timedelta(hours=since_hours)
        if article_ids is not None:
            ids = list(article_ids)
            if not ids:
                return 0
            from sqlalchemy import bindparam
            stmt = text("""
                SELECT article_id, event, value, ts FROM user_signals
                WHERE ts >= :since AND article_id IN :ids
            """).bindparams(bindparam("ids", expanding=True))
            rows = s.execute(stmt, {"since": since, "ids": ids}).fetchall()
        else:
            rows = s.execute(text("""
                SELECT article_id, event, value, ts FROM user_signals
                WHERE ts >= :since
            """), {"since": since}).fetchall()

    by_art: dict[int, list[tuple[str, float | None, datetime]]] = {}
    for r in rows:
        by_art.setdefault(int(r.article_id), []).append(
            (r.event, r.value, r.ts)
        )
    if not by_art:
        return 0

    now = clock.now_naive()
    decisions = _newest_decisions(list(by_art))
    updates: list[dict] = []
    for aid, events in by_art.items():
        updates.append({"s": _roll_signals(events, decisions.get(aid), now),
                        "id": aid})
    if updates:
        with mysql_session() as s:
            run_with_retry(
                lambda: s.execute(
                    text("UPDATE articles SET user_signal_score=:s WHERE id=:id"),
                    updates))
    return len(updates)


# ----- Rank-score composition -----

# 热门度 is topic heat now (corpus-wide, always computable). Personal reading
# behavior stays in the formula as a nudge rather than a pillar: with one
# reader it is real but far too sparse to carry 15% of the ranking. Weights
# renormalize over the signals present, so a row missing any of them is not
# penalized.
RANK_WEIGHTS: dict[str, float] = {
    "attention_score": 0.35,
    "novelty_signal": 0.25,
    "topic_heat": 0.15,
    "recommendation": 0.15,
    "usefulness": 0.10,
    "user_signal_score": 0.05,
}


def recompute_rank_scores(source: str | None = None, limit: int = 500,
                          force: bool = False, offset: int = 0) -> int:
    """Compose one ranking score from the signals a row has.

    `rank_score = Σ wᵢ·signalᵢ / Σ wᵢ` over the signals present, with the
    weights above. Runs on freshly scored rows; idempotent.

    Incremental runs order unranked rows first. Without that, the UPDATEs of
    one run bump ``updated_at``, so the next run's ``rank_score IS NULL OR
    updated_at >= now-1d`` window is filled by the rows it just ranked and the
    never-ranked tail is crowded out of the LIMIT forever (after a
    classification reset that leaves most of the corpus with no rank at all).
    Force sweeps keep the plain pub_date order because the backfill pages
    through them with OFFSET, which needs the order to stay put.
    """
    with mysql_session() as s:
        cols = _has_columns(s)
        if "rank_score" not in cols:
            return 0
        available = [c for c in RANK_WEIGHTS if c in cols]
        if not available:
            return 0
        # personal_score is written by this same pass so a row that arrives
        # between two 3-day calibrations is already ordered by the profile.
        has_personal = "personal_score" in cols
        profile = personalize.load_profile() if has_personal else None
        extra = [c for c in ("category", "source", "personal_score") if c in cols]
        where = [_eligible(), "category IS NOT NULL AND category <> ''"]
        params: dict = {"lim": limit}
        if source:
            where.append("source = :src")
            params["src"] = source
        if not force:
            where.append("(rank_score IS NULL OR updated_at >= :since)")
            params["since"] = clock.now_naive() - timedelta(days=1)
        order = ("pub_date DESC, id DESC" if force
                 else "(rank_score IS NULL) DESC, pub_date DESC, id DESC")
        rows = s.execute(text(f"""
            SELECT id, rank_score, {', '.join(available + extra)} FROM articles
            WHERE {' AND '.join(where)}
            ORDER BY {order} LIMIT :lim OFFSET :off
        """), {**params, "off": offset}).fetchall()

    updates: list[dict] = []
    for r in rows:
        present = [(col, RANK_WEIGHTS[col]) for col in available
                   if getattr(r, col, None) is not None]
        total_w = sum(w for _col, w in present)
        if total_w <= 0:
            # Every input is gone; a leftover number would be a lie, so clear it.
            stale_personal = (getattr(r, "personal_score", None)
                              if has_personal else None)
            if r.rank_score is not None or stale_personal is not None:
                updates.append(_update_row(r.id, None, has_personal, None))
            continue
        score = sum(w * float(getattr(r, col)) for col, w in present) / total_w
        personal = (personalize.score_article(r._mapping, profile)
                    if has_personal else None)
        updates.append(_update_row(r.id, round(score, 3), has_personal, personal))
    if updates:
        # One executemany instead of one transaction per row: this pass runs
        # after every classify batch, so the round trips add up.
        sets = "rank_score=:s" + (", personal_score=:p" if has_personal else "")
        with mysql_session() as s:
            run_with_retry(
                lambda: s.execute(
                    text(f"UPDATE articles SET {sets} WHERE id=:id"),
                    updates))
    return len(updates)


def _update_row(article_id: int, rank: float | None,
                has_personal: bool, personal: float | None) -> dict:
    """Shape one executemany row without sending an unconsumed :p binding."""
    row = {"id": article_id, "s": rank}
    if has_personal:
        row["p"] = personal
    return row


# ----- Entry points used by the followup / API / backfill -----

def run_rank_pass(source: str | None = None, limit: int = 1000) -> dict:
    """Cheap post-classify pass: corpus scores + behavior rollup + rank.

    No LLM / network calls, so this can run after every classify batch without
    touching quota. Recent rows are re-scored rather than only the missing ones
    (``REFRESH_RECENT_DAYS``), which is what keeps time-dependent heat honest.
    """
    t0 = time.time()
    corpus = compute_corpus_scores(limit=limit, source=source,
                                   refresh_recent_days=REFRESH_RECENT_DAYS)
    n_signals = aggregate_user_signals()
    n_rank = recompute_rank_scores(source=source, limit=limit)
    return {
        "scored": corpus.get("scored", 0),
        "signals_updated": n_signals,
        "rank_updated": n_rank,
        "elapsed_s": round(time.time() - t0, 2),
    }


def run_attention_pass(limit: int = 200, source: str | None = None) -> dict:
    """One attention-stage run, used by POST /api/attention and the scripts.

    Idempotent: only touches rows that need it.
    """
    t0 = time.time()
    corpus = compute_corpus_scores(limit=limit, source=source,
                                   refresh_recent_days=REFRESH_RECENT_DAYS)
    n_signals = aggregate_user_signals()
    n_rank = recompute_rank_scores(source=source, limit=max(limit, 500))
    return {
        "novelty_updated": corpus.get("scored", 0),
        "topic_heat_updated": corpus.get("scored", 0) if corpus.get("topic_heat") else 0,
        "signals_updated": n_signals,
        "rank_updated": n_rank,
        "elapsed_s": round(time.time() - t0, 2),
    }
