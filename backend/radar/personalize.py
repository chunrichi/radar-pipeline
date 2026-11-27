"""Favorite-driven personal preference calibration (every 3 days).

Why this module exists
----------------------
The classifier answers "what is this article like?" - development value,
novelty, usefulness, recommendation, attention. It deliberately does *not*
answer "would this particular reader care?", because the prompt is shared by
every article and has to stay cache-stable (and re-scoring 21k articles with a
new prompt every three days would cost a Token Plan window).

So preference lives one layer above the LLM, in the ranking:

    personal_score = sum(w_i * score_i) / sum(w_i) + lambda * (affinity(cat) - mean)

  * the six scores are the five ranking dimensions plus development_value
    (which the generic rank_score never used, although it is the single best
    discriminator of a starred article in the live corpus);
  * the weights start from the generic ranking weights and are tilted, slowly,
    by how well each dimension separates starred from merely-opened articles;
  * affinity is a smoothed log-odds of "starred / seen" per category: the
    reader's topical taste. It is the strongest and most stable signal with one
    reader and ~100 stars (SAP-AI 32% starred vs News-Update 3%);
  * the category term is centred over the live corpus, so personal scores stay
    comparable in level and an unlabelled category is neutral rather than
    penalised.

Everything is learned from user_signals with the *newest* star/skip decision
per article, matching what the UI calls 已收藏. Recency decays with a 90-day
half-life so this month's taste outweighs last season's.

Guard rails (the whole point is to make ranking better, not noisier):

  * fewer than MIN_STARS current favorites -> no profile at all;
  * no new star/skip decision since the last run -> skip (the 3-day job is a
    no-op most cycles, which is honest: there was nothing new to learn);
  * 5-fold cross-validation must not be worse than the generic six-dimension
    baseline, and must beat AUC 0.55; otherwise the previous profile is kept;
  * per-cycle weight movement is capped (+/-0.03) and each category's affinity
    moves at most +/-0.15, so one new star cannot flip the feed;
  * the category boost is capped at +/-0.08 of a 0-1 score - a nudge, not a
    filter. 热门/最新/全部 remain escape hatches from the bubble.

Persistence is a single JSON file next to the SQLite state
(data/preference_profile.json), written atomically. Removing that file (or
applied=false) is the rollback: the next rank pass clears
articles.personal_score and the for-you feed falls back to rank_score.

The module has no LLM calls and no network: a full calibration sweep over 21k
articles takes seconds and can run on the free 3-day timer.
"""
from __future__ import annotations

import fcntl
import json
import math
import os
import random
import sys
import time
from collections import defaultdict
from collections.abc import Iterable
from datetime import datetime
from pathlib import Path
from typing import Any

from sqlalchemy import text

from . import clock
from .config import settings
from .db import mysql_session
from .schema import capabilities, eligible

# ----- knobs ---------------------------------------------------------------

# One row per readable dimension. user_signal_score is deliberately absent:
# it is built *from* the same star events we are trying to predict, so using it
# as a feature would leak the label and converge to "rank whatever you already
# starred".
FEATURES: tuple[str, ...] = (
    "attention_score",
    "novelty_signal",
    "topic_heat",
    "recommendation",
    "usefulness",
    "development_value",
)

# Continuity anchor: the deployed generic formula, with 10% taken
# proportionally for development_value so the six weights still sum to 1.
#   0.35 / 0.25 / 0.15 / 0.15 / 0.10  ->  0.32 / 0.23 / 0.13 / 0.14 / 0.09 / 0.09
PRIOR_WEIGHTS: dict[str, float] = {
    "attention_score": 0.32,
    "novelty_signal": 0.23,
    "topic_heat": 0.13,
    "recommendation": 0.14,
    "usefulness": 0.09,
    "development_value": 0.09,
}

MIN_STARS = 25              # below this a profile would be noise
MAX_WEIGHT_STEP = 0.03      # absolute move per dimension per cycle
MAX_AFFINITY_STEP = 0.15    # absolute move per category per cycle
DECAY_HALF_LIFE_DAYS = 90.0 # how fast old favorites lose their vote
SMOOTH_M = 10.0             # pseudo-observations for a category's star rate
AFFINITY_SCALE = 1.5        # raw log-odds that saturate the affinity at +/-1
BOOST_LAMBDA = 0.08         # maximum category nudge on a 0-1 score
# Source family is the second topical axis. Category alone cannot tell a SAP
# Tutorial from a dev.to Tutorial; the reader opens both but stars SAP 22% of
# the time and dev.to 1.6% (435 vs 64 opened rows). Only a *penalty* is applied
# (min(0, affinity)): a source the reader already opens a lot does not need an
# extra boost, while one they rarely star should stop flooding the top of 推荐.
SOURCE_BOOST_LAMBDA = 0.08
SOURCE_SMOOTH_M = 20.0
SOURCE_MIN_LABELS = 20      # below this a source family stays neutral
TILT_KAPPA = 1.2            # how hard AUC tilts the weights (x sample factor)
CV_FOLDS = 5
CV_SEED = 20261128
CV_MIN = 0.55
CV_MARGIN = 0.005           # candidate may not trail the baseline by more
MIN_INTERVAL_HOURS = 66.0   # never recalibrate more often than ~3 days
HISTORY_LIMIT = 30

# The state lives next to the SQLite task DB. Resolve a relative SQLITE_PATH
# against the backend root, not the process cwd: the API, the 3-day timer and a
# manual CLI run must all read and write the same profile file.
_BACKEND_ROOT = Path(__file__).resolve().parent.parent
_sqlite_path = settings.sqlite_path
if not _sqlite_path.is_absolute():
    _sqlite_path = _BACKEND_ROOT / _sqlite_path
PROFILE_PATH: Path = _sqlite_path.parent / "preference_profile.json"
LOCK_PATH: Path = _sqlite_path.parent / "calibrate.lock"


class CalibrationBusy(RuntimeError):
    """Another calibration process holds the lock."""


# ----- small helpers -------------------------------------------------------

def _clamp(x: float, lo: float, hi: float) -> float:
    return lo if x < lo else min(x, hi)


def source_family(source: str) -> str:
    """Coarse family for a source name: naming drift must not split the vote.

    `Vibe-Coding` and `Vibe-Coding-Daily` are the same dev.to pipeline, and
    `SAP-RSS` / `SAP-AI` / `Blog` / `Technology` are all SAP Community
    sections. With one reader, per-family evidence is what is stable; a new
    source name alone should not look like a new taste.
    """
    s = (source or "").strip().lower()
    if s.startswith("vibe"):
        return "vibe"
    if s.startswith("sap") or s in ("blog", "technology"):
        return "sap"
    return s or "other"


def _logit(p: float) -> float:
    p = _clamp(float(p), 1e-6, 1.0 - 1e-6)
    return math.log(p / (1.0 - p))


def _decay(ts: datetime | None, now: datetime,
           half_life_days: float = DECAY_HALF_LIFE_DAYS) -> float:
    """Exponential vote weight; a missing timestamp still casts a small vote."""
    if ts is None:
        return 0.25
    age_days = max(0.0, (now - ts).total_seconds() / 86400.0)
    return max(0.05, 0.5 ** (age_days / half_life_days))


def _weighted_auc(pos: list[tuple[float, float]],
                  neg: list[tuple[float, float]]) -> float | None:
    """Mann-Whitney AUC for weighted samples (ties count one half).

    O((P+N) log(P+N)), not O(P*N): the labelled set is every article the reader
    has touched, which is small today (~500) but should not become quadratic as
    the archive grows.
    """
    wp = sum(w for _x, w in pos)
    wn = sum(w for _x, w in neg)
    if wp <= 0 or wn <= 0:
        return None
    items = sorted(((x, w, 1) for x, w in pos), key=lambda t: t[0])
    items += sorted(((x, w, 0) for x, w in neg), key=lambda t: t[0])
    items.sort(key=lambda t: t[0])
    below = 0.0          # negative weight strictly below the current tie group
    total = 0.0
    i, n = 0, len(items)
    while i < n:
        j = i
        equal_neg = 0.0
        while j + 1 < n and items[j + 1][0] == items[i][0]:
            j += 1
        for k in range(i, j + 1):
            if items[k][2] == 0:
                equal_neg += items[k][1]
        for k in range(i, j + 1):
            if items[k][2] == 1:
                total += items[k][1] * (below + 0.5 * equal_neg)
        below += equal_neg
        i = j + 1
    return total / (wp * wn)


def _category_affinity(labels: Iterable[Label]) -> tuple[dict[str, float], dict[str, Any]]:
    """Smoothed log-odds of starring, per category, relative to the overall rate.

    A category with four views and zero stars must not be pushed as hard as
    News-Update (32 views, 1 star): the m pseudo-counts shrink thin evidence
    toward the global rate instead of trusting it.
    """
    seen: dict[str, float] = defaultdict(float)
    starred: dict[str, float] = defaultdict(float)
    for lab in labels:
        seen[lab.category] += lab.weight
        if lab.starred:
            starred[lab.category] += lab.weight
    total_seen = sum(seen.values())
    total_star = sum(starred.values())
    if total_seen <= 0 or total_star <= 0:
        return {}, {"base_rate": 0.0, "categories": {}}
    base = total_star / total_seen
    aff: dict[str, float] = {}
    detail: dict[str, dict[str, float]] = {}
    for cat, n in seen.items():
        p = (starred[cat] + SMOOTH_M * base) / (n + SMOOTH_M)
        raw = _logit(p) - _logit(base)
        aff[cat] = round(_clamp(raw / AFFINITY_SCALE, -1.0, 1.0), 4)
        detail[cat] = {
            "seen": round(n, 2),
            "stars": round(starred[cat], 2),
            "rate": round(starred[cat] / n, 4) if n else 0.0,
            "affinity": aff[cat],
        }
    return aff, {"base_rate": round(base, 4), "categories": detail}


def _source_affinity(labels: Iterable[Label]) -> tuple[dict[str, float], dict[str, Any]]:
    """Smoothed log-odds of starring per source *family*, penalty-only at use.

    Uses the same shrinkage as categories but a higher pseudo-count (20): a
    source family is a much broader bucket than a category, so one good week
    must not flip it. Families with fewer than SOURCE_MIN_LABELS weighted rows
    stay neutral — a brand-new source has no evidence either way.
    """
    seen: dict[str, float] = defaultdict(float)
    starred: dict[str, float] = defaultdict(float)
    for lab in labels:
        fam = source_family(lab.source)
        seen[fam] += lab.weight
        if lab.starred:
            starred[fam] += lab.weight
    total_seen = sum(seen.values())
    total_star = sum(starred.values())
    if total_seen <= 0 or total_star <= 0:
        return {}, {"base_rate": 0.0, "families": {}}
    base = total_star / total_seen
    aff: dict[str, float] = {}
    detail: dict[str, dict[str, float]] = {}
    for fam, n in seen.items():
        if n < SOURCE_MIN_LABELS:
            continue
        p = (starred[fam] + SOURCE_SMOOTH_M * base) / (n + SOURCE_SMOOTH_M)
        raw = _logit(p) - _logit(base)
        aff[fam] = round(_clamp(raw / AFFINITY_SCALE, -1.0, 1.0), 4)
        detail[fam] = {
            "seen": round(n, 2),
            "stars": round(starred[fam], 2),
            "rate": round(starred[fam] / n, 4) if n else 0.0,
            "affinity": aff[fam],
        }
    return aff, {"base_rate": round(base, 4), "families": detail}


def _mean_affinity(affinity: dict[str, float],
                   corpus_counts: dict[str, int]) -> float:
    """Corpus-weighted mean affinity: the constant subtracted before boosting.

    Without this, adding a +0.6 affinity for the reader's favourite category
    would raise the level of the whole feed's scores (and make personal_score
    incomparable with rank_score); subtracting the corpus mean keeps the
    average nudge at zero and the score on the same scale.
    """
    total = sum(corpus_counts.values())
    if total <= 0:
        return 0.0
    return sum(affinity.get(cat, 0.0) * n
               for cat, n in corpus_counts.items()) / total


# ----- data loading --------------------------------------------------------

class Label:
    """One article the reader has touched, with its star decision."""

    __slots__ = (
        "article_id",
        "category",
        "decided_at",
        "last_event_at",
        "scores",
        "skipped",
        "source",
        "starred",
        "weight",
    )

    def __init__(self, article_id: int, category: str, source: str,
                 scores: dict[str, float | None], starred: bool, skipped: bool,
                 decided_at: datetime | None, last_event_at: datetime | None,
                 weight: float):
        self.article_id = article_id
        self.category = category or ""
        self.source = source or ""
        self.scores = scores
        self.starred = starred
        self.skipped = skipped
        self.decided_at = decided_at
        self.last_event_at = last_event_at
        self.weight = weight

    def value(self, feature: str) -> float | None:
        v = self.scores.get(feature)
        return float(v) if v is not None else None

    def as_dict(self) -> dict[str, Any]:
        return {
            "article_id": self.article_id,
            "category": self.category,
            "source": self.source,
            "starred": self.starred,
            "skipped": self.skipped,
            "weight": round(self.weight, 4),
            "decided_at": clock.iso(self.decided_at) if self.decided_at else None,
        }


_TABLE_CACHE: set[str] = set()


def _tables() -> set[str]:
    """Table names in the configured schema (cached; never on the hot path)."""
    if _TABLE_CACHE:
        return _TABLE_CACHE
    try:
        with mysql_session() as s:
            rows = s.execute(text(
                "SELECT TABLE_NAME FROM information_schema.TABLES "
                "WHERE TABLE_SCHEMA=:db"), {"db": settings.db_name}).fetchall()
        _TABLE_CACHE.update(str(r[0]) for r in rows)
    except Exception:  # noqa: BLE001 — a schema probe must not break calibration
        return set()
    return _TABLE_CACHE


def load_labels(now: datetime | None = None) -> list[Label]:
    """Every live, classified article the reader has a signal on.

    starred follows the *newest* star/skip decision (the same toggle rule as
    signals._star_decisions), not "was ever starred": un-starring must teach
    the model that the topic is less interesting, not leave a permanent
    positive. One reader, possibly several device sessions - decisions are
    compared by AUTO_INCREMENT id, which is the true write order across
    sessions, exactly like the per-session helper does within one.
    """
    ref = now or clock.now_naive()
    caps = capabilities()
    feature_cols = [f for f in FEATURES if f in caps]
    # A category is the one label the model cannot work without; source is
    # only carried for the report, so it degrades to a literal.
    if not feature_cols or "category" not in caps or "user_signals" not in _tables():
        return []
    score_sql = ", ".join(f"a.{c}" for c in feature_cols)
    src_sql = "a.source" if "source" in caps else "NULL AS source"
    group_cols = ", ".join(
        ["a.id", "a.category"] +
        (["a.source"] if "source" in caps else []) +
        [f"a.{c}" for c in feature_cols])
    sql = f"""
        SELECT a.id, a.category, {src_sql}, {score_sql},
               MAX(s.ts) AS last_event_at,
               (SELECT x.event FROM user_signals x
                 WHERE x.article_id = a.id AND x.event IN ('star','skip')
                 ORDER BY x.id DESC LIMIT 1) AS decision,
               (SELECT MAX(x.ts) FROM user_signals x
                 WHERE x.article_id = a.id AND x.event IN ('star','skip')) AS decided_at
        FROM articles a
        JOIN user_signals s ON s.article_id = a.id
        WHERE {eligible('a')}
          AND a.category IS NOT NULL AND a.category <> ''
        GROUP BY {group_cols}
    """
    with mysql_session() as s:
        rows = s.execute(text(sql)).fetchall()
    out: list[Label] = []
    for r in rows:
        scores = {f: (float(getattr(r, f)) if getattr(r, f) is not None else None)
                  for f in feature_cols}
        if all(v is None for v in scores.values()):
            continue
        decision = (r.decision or "").strip()
        last = r.last_event_at
        decided = r.decided_at
        weight = _decay(decided if decision else last, ref)
        out.append(Label(
            article_id=int(r.id),
            category=r.category or "",
            source=r.source or "",
            scores=scores,
            starred=(decision == "star"),
            skipped=(decision == "skip"),
            decided_at=decided,
            last_event_at=last,
            weight=weight,
        ))
    return out


def corpus_category_counts() -> dict[str, int]:
    """Live, classified article count per category (the centring distribution)."""
    if "category" not in capabilities():
        return {}
    with mysql_session() as s:
        rows = s.execute(text(f"""
            SELECT category, COUNT(*) AS n FROM articles
            WHERE {eligible()} AND category IS NOT NULL AND category <> ''
            GROUP BY category
        """)).fetchall()
    return {str(r.category): int(r.n) for r in rows}


# ----- model fitting -------------------------------------------------------

def _fit_model(labels: list[Label]) -> dict[str, Any]:
    """Fit weights + category affinity from labels (no smoothing, no guards).

    Kept pure so the CV loop can fit a model on each training fold without
    touching disk or the previous profile.
    """
    pos = [lab for lab in labels if lab.starred]
    neg = [lab for lab in labels if not lab.starred]
    aucs: dict[str, float] = {}
    for feat in FEATURES:
        p = [(v, lab.weight) for lab in pos if (v := lab.value(feat)) is not None]
        n = [(v, lab.weight) for lab in neg if (v := lab.value(feat)) is not None]
        auc = _weighted_auc(p, n)
        aucs[feat] = round(auc, 4) if auc is not None else 0.5

    weighted_pos = sum(lab.weight for lab in pos)
    # Sample-size factor: with 25 stars the tilt is ~30% of its full strength,
    # with 300 stars ~79%; the cap keeps even a long history from overriding
    # the anchor entirely.
    kappa = TILT_KAPPA * (weighted_pos / (weighted_pos + 80.0))
    raw: dict[str, float] = {}
    for feat in FEATURES:
        tilt = _clamp((aucs[feat] - 0.5) * 2.0, -1.0, 1.0)
        multiplier = _clamp(math.exp(kappa * tilt), 0.60, 1.60)
        raw[feat] = PRIOR_WEIGHTS[feat] * multiplier
    total = sum(raw.values()) or 1.0
    weights = {feat: round(raw[feat] / total, 4) for feat in FEATURES}
    _renormalize(weights)

    affinity, aff_detail = _category_affinity(labels)
    src_aff, src_detail = _source_affinity(labels)
    return {
        "weights": weights,
        "affinity": affinity,
        "affinity_detail": aff_detail,
        "source_affinity": src_aff,
        "source_affinity_detail": src_detail,
        "feature_auc": aucs,
        "prior_weights": dict(PRIOR_WEIGHTS),
        "boost_lambda": BOOST_LAMBDA,
        "source_boost_lambda": SOURCE_BOOST_LAMBDA,
        "source_min_labels": SOURCE_MIN_LABELS,
        "affinity_scale": AFFINITY_SCALE,
        "smooth_m": SMOOTH_M,
    }


def _renormalize(weights: dict[str, float]) -> None:
    total = sum(weights.values())
    if total <= 0:
        return
    for k, v in weights.items():
        weights[k] = round(v / total, 4)
    # Rounding can leave the sum at 0.9999/1.0001; nudge the largest weight.
    diff = round(1.0 - sum(weights.values()), 4)
    if diff:
        key = max(weights, key=weights.get)
        weights[key] = round(weights[key] + diff, 4)


def _score_label(lab: Label, model: dict[str, Any],
                 mean_affinity: float | None = None) -> float | None:
    """Same composition as score_article, for offline evaluation."""
    weights = model["weights"]
    num = den = 0.0
    for feat, w in weights.items():
        v = lab.value(feat)
        if v is None:
            continue
        num += w * v
        den += w
    if den <= 0:
        return None
    base = num / den
    if mean_affinity is None:
        mean_affinity = model.get("mean_affinity", 0.0)
    aff = model["affinity"].get(lab.category, 0.0) - mean_affinity
    src = min(0.0, float(model.get("source_affinity", {})
                        .get(source_family(lab.source), 0.0)))
    boost = (float(model.get("boost_lambda", BOOST_LAMBDA)) * aff
             + float(model.get("source_boost_lambda", SOURCE_BOOST_LAMBDA)) * src)
    return _clamp(base + boost, 0.0, 1.0)


def _auc_of(model: dict[str, Any], labels: list[Label],
            counts: dict[str, int], *, boost: bool = True) -> float | None:
    if boost:
        mean_aff = _mean_affinity(model["affinity"], counts)
        eval_model = model
    else:
        # Zero the whole category term, not just its centre: otherwise the
        # "no boost" number still contains lambda * affinity and the report
        # cannot tell whether the category signal earned its place.
        mean_aff = 0.0
        eval_model = {**model, "boost_lambda": 0.0, "source_boost_lambda": 0.0}
    pos: list[tuple[float, float]] = []
    neg: list[tuple[float, float]] = []
    for lab in labels:
        s = _score_label(lab, eval_model, mean_aff)
        if s is None:
            continue
        (pos if lab.starred else neg).append((s, lab.weight))
    return _weighted_auc(pos, neg)


def cross_validate(labels: list[Label], counts: dict[str, int],
                   folds: int = CV_FOLDS) -> dict[str, Any]:
    """Honest estimate of whether the learned profile beats the generic score.

    Each fold fits weights *and* category affinities on the training labels
    only, then scores the held-out labels. The baseline is the fixed six-dim
    prior with no category term - the candidate has to beat it out of sample,
    not just fit the stars it was shown.
    """
    rng = random.Random(CV_SEED)
    index = list(range(len(labels)))
    rng.shuffle(index)
    buckets = [index[i::folds] for i in range(folds)]
    cand: list[float] = []
    base: list[float] = []
    base_only: list[float] = []
    for bucket in buckets:
        held = set(bucket)
        test = [labels[i] for i in bucket]
        train = [labels[i] for i in range(len(labels)) if i not in held]
        if not any(l.starred for l in train) or not any(not l.starred for l in train):
            continue
        model = _fit_model(train)
        model["mean_affinity"] = _mean_affinity(model["affinity"], counts)
        a = _auc_of(model, test, counts, boost=True)
        b = _auc_of(model, test, counts, boost=False)
        prior_model = {
            "weights": dict(PRIOR_WEIGHTS),
            "affinity": {},
            "mean_affinity": 0.0,
            "boost_lambda": 0.0,
        }
        p = _auc_of(prior_model, test, counts, boost=False)
        if a is not None:
            cand.append(a)
        if b is not None:
            base_only.append(b)
        if p is not None:
            base.append(p)

    def mean(xs: list[float]) -> float | None:
        return round(sum(xs) / len(xs), 4) if xs else None

    return {
        "folds": len(cand),
        "cv_auc": mean(cand),
        "cv_auc_no_boost": mean(base_only),
        "baseline_auc": mean(base),
    }


def _smooth_toward_previous(model: dict[str, Any],
                            previous: dict[str, Any] | None) -> dict[str, Any]:
    """Cap one cycle's movement; a calibration is a nudge, not a rewrite."""
    prev_model = (previous or {}).get("model") or {}
    prev_weights = prev_model.get("weights") or PRIOR_WEIGHTS
    smoothed: dict[str, float] = {}
    for feat in FEATURES:
        target = model["weights"].get(feat, PRIOR_WEIGHTS[feat])
        prev = float(prev_weights.get(feat, PRIOR_WEIGHTS[feat]))
        smoothed[feat] = round(_clamp(target, prev - MAX_WEIGHT_STEP,
                                      prev + MAX_WEIGHT_STEP), 4)
    _renormalize(smoothed)
    model["weights"] = smoothed

    for key in ("affinity", "source_affinity"):
        prev_aff = prev_model.get(key) or {}
        if not prev_aff:
            continue
        new_aff: dict[str, float] = {}
        for cat, val in (model.get(key) or {}).items():
            if cat in prev_aff:
                val = _clamp(val, float(prev_aff[cat]) - MAX_AFFINITY_STEP,
                             float(prev_aff[cat]) + MAX_AFFINITY_STEP)
            new_aff[cat] = round(val, 4)
        model[key] = new_aff
    return model


# ----- persistence ---------------------------------------------------------

_CACHE: dict[str, Any] = {"mtime": None, "data": None}


def reset_cache() -> None:
    _CACHE.update({"mtime": None, "data": None})


def load_profile() -> dict[str, Any] | None:
    """Read the persisted profile, cached by mtime.

    A missing/corrupt file is the rollback path: treat it as "no profile" and
    let ranking fall back to rank_score instead of failing the API.
    """
    try:
        st = PROFILE_PATH.stat()
    except FileNotFoundError:
        reset_cache()
        return None
    try:
        if _CACHE["mtime"] == st.st_mtime_ns and _CACHE["data"] is not None:
            return _CACHE["data"]
        data = json.loads(PROFILE_PATH.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise TypeError("profile is not a JSON object")
        _CACHE.update({"mtime": st.st_mtime_ns, "data": data})
        return data
    except Exception as e:  # noqa: BLE001 — any corrupt profile means "roll back"
        print(f"[personalize] unreadable profile {PROFILE_PATH}: {e}",
              file=sys.stderr)
        reset_cache()
        return None


def save_profile(profile: dict[str, Any]) -> None:
    """Atomic write: the API process must never read a half-written JSON."""
    PROFILE_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = PROFILE_PATH.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(profile, ensure_ascii=False, indent=2),
                   encoding="utf-8")
    os.replace(tmp, PROFILE_PATH)
    reset_cache()


def profile_active(profile: dict[str, Any] | None = None) -> bool:
    p = profile if profile is not None else load_profile()
    return bool(p and p.get("applied") and p.get("model"))


# ----- scoring -------------------------------------------------------------

def score_article(row: Any, profile: dict[str, Any] | None = None) -> float | None:
    """Compose personal_score for one article row (mapping or ORM row).

    Returns None when there is no active profile or no usable dimension, which
    is what makes COALESCE(personal_score, rank_score) fall back cleanly.
    """
    p = profile if profile is not None else load_profile()
    if not profile_active(p):
        return None
    model = p["model"]
    weights = model.get("weights") or PRIOR_WEIGHTS
    num = den = 0.0
    for feat, w in weights.items():
        v = _row_get(row, feat)
        if v is None:
            continue
        num += float(w) * float(v)
        den += float(w)
    if den <= 0:
        return None
    base = num / den
    cat = _row_get(row, "category") or ""
    aff = float(model.get("affinity", {}).get(cat, 0.0)) - \
        float(model.get("mean_affinity", 0.0))
    src = min(0.0, float(model.get("source_affinity", {})
                        .get(source_family(_row_get(row, "source") or ""), 0.0)))
    score = (base
             + float(model.get("boost_lambda", BOOST_LAMBDA)) * aff
             + float(model.get("source_boost_lambda", SOURCE_BOOST_LAMBDA)) * src)
    return round(_clamp(score, 0.0, 1.0), 3)


def _row_get(row: Any, key: str) -> Any:
    if hasattr(row, "get"):
        return row.get(key)
    try:
        return row[key]
    except Exception:  # noqa: BLE001 — Mapping vs Row vs ORM object
        return getattr(row, key, None)


def recompute_all(batch: int = 5000) -> int:
    """Rewrite personal_score for every live classified article.

    Reuses the rank pass so both columns are written by the same code path the
    post-classify followup uses; a full sweep over 21k rows is a handful of
    executemany batches.
    """
    from .attention import recompute_rank_scores

    # Page over a count, not over "fewer rows than the batch came back": rows
    # whose every dimension is NULL produce no UPDATE, so an update-count loop
    # would stop at the first such batch and silently leave the tail unscored.
    with mysql_session() as s:
        total_rows = int(s.execute(text(f"""
            SELECT COUNT(*) FROM articles
            WHERE {eligible()} AND category IS NOT NULL AND category <> ''
        """)).scalar() or 0)

    updated = 0
    for offset in range(0, total_rows, batch):
        updated += recompute_rank_scores(force=True, limit=batch, offset=offset)
    return updated


# ----- the 3-day job -------------------------------------------------------

class _Lock:
    def __init__(self, path: Path):
        self.path = path
        self.handle = None

    def __enter__(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.handle = open(self.path, "w", encoding="utf-8")
        try:
            fcntl.flock(self.handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            self.handle.close()
            self.handle = None
            raise CalibrationBusy("another calibration run holds the lock")
        return self

    def __exit__(self, *exc):
        if self.handle is not None:
            try:
                fcntl.flock(self.handle.fileno(), fcntl.LOCK_UN)
            finally:
                self.handle.close()
                self.handle = None
        return False


def _newest_decision(labels: list[Label]) -> datetime | None:
    stamps = [lab.decided_at for lab in labels if lab.decided_at is not None]
    return max(stamps) if stamps else None


def _record_history(profile: dict[str, Any] | None, entry: dict[str, Any]) -> list[dict]:
    history = list((profile or {}).get("history") or [])
    history.insert(0, entry)
    return history[:HISTORY_LIMIT]


def _compact_entry(result: dict[str, Any]) -> dict[str, Any]:
    """History entries stay small: full affinities live in the current model."""
    entry = {
        "at": result.get("generated_at"),
        "applied": bool(result.get("applied")),
        "reason": result.get("reason"),
        "stars": result.get("stats", {}).get("stars"),
        "cv_auc": result.get("metrics", {}).get("cv_auc"),
        "baseline_auc": result.get("metrics", {}).get("baseline_auc"),
        "weights": (result.get("model") or {}).get("weights"),
    }
    return entry


def calibrate(*, apply: bool = True, force: bool = False,
              recalc_scores: bool = True) -> dict[str, Any]:
    """Run one calibration cycle and optionally apply it.

    Returns a report dict; never raises for "nothing to learn" - those are
    legitimate outcomes and must be visible in the API/logs, not exceptions.
    """
    started = time.time()
    generated_at = clock.now()
    with _Lock(LOCK_PATH):
        labels = load_labels()
        counts = corpus_category_counts()
        stars = [lab for lab in labels if lab.starred]
        negatives = [lab for lab in labels if not lab.starred]
        skipped = [lab for lab in labels if lab.skipped]
        newest = _newest_decision(labels)
        stats = {
            "labels": len(labels),
            "stars": len(stars),
            "negatives": len(negatives),
            "skips": len(skipped),
            "weighted_stars": round(sum(lab.weight for lab in stars), 2),
            "newest_decision": clock.iso(newest) if newest else None,
            "corpus_categories": len(counts),
        }
        result: dict[str, Any] = {
            "generated_at": clock.iso(generated_at),
            "applied": False,
            "reason": None,
            "stats": stats,
            "metrics": {},
            "model": None,
            "personal_scores_updated": 0,
            "elapsed_s": 0.0,
        }

        if len(stars) < MIN_STARS:
            result["reason"] = (f"收藏不足：{len(stars)} 条 < 阈值 {MIN_STARS} 条，"
                                "暂不生成个人偏好；继续积累收藏后再校准。")
            result["elapsed_s"] = round(time.time() - started, 2)
            _safe_record(result)
            return result

        previous = load_profile()
        if (previous and not force and newest is not None
                and previous.get("generated_at")):
            last = clock.parse(previous["generated_at"])
            if last is not None and clock.as_local(newest) <= clock.as_local(last):
                result["reason"] = ("没有新的收藏/取消收藏，沿用上次画像（可用 "
                                   "force=True 强制重算）。")
                result["elapsed_s"] = round(time.time() - started, 2)
                _safe_record(result)
                return result

        if previous and previous.get("applied") and not force:
            last = clock.parse(previous.get("generated_at") or "")
            if last is not None:
                hours = (clock.now() - clock.as_local(last)).total_seconds() / 3600.0
                if hours < MIN_INTERVAL_HOURS:
                    result["reason"] = (f"距上次校准仅 {hours:.1f} 小时 "
                                        f"(< {MIN_INTERVAL_HOURS:.0f}h)，本轮跳过。")
                    result["elapsed_s"] = round(time.time() - started, 2)
                    _safe_record(result)
                    return result

        cv = cross_validate(labels, counts)
        model = _fit_model(labels)
        model = _smooth_toward_previous(model, previous)
        model["mean_affinity"] = round(_mean_affinity(model["affinity"], counts), 4)
        model["labels"] = stats
        result["model"] = model
        result["metrics"] = {
            **cv,
            "stars": len(stars),
            "negatives": len(negatives),
        }

        cv_auc = cv.get("cv_auc")
        base_auc = cv.get("baseline_auc")
        accepted = True
        if cv_auc is None:
            accepted = False
            result["reason"] = "交叉验证样本不足（某一折没有收藏或没有负样本），保留上一次画像。"
        elif cv_auc < CV_MIN:
            accepted = False
            result["reason"] = (f"交叉验证 AUC {cv_auc:.3f} < {CV_MIN:.2f}，"
                                "偏好信号太弱，保留上一次画像。")
        elif base_auc is not None and cv_auc < base_auc - CV_MARGIN:
            accepted = False
            result["reason"] = (f"交叉验证 AUC {cv_auc:.3f} 低于通用基线 "
                                f"{base_auc:.3f} 超过 {CV_MARGIN:.3f}，保留上一次画像。")
        result["applied"] = bool(apply and accepted)
        if accepted and not apply:
            result["reason"] = "演练模式：已算出候选画像，未写盘。"
        if accepted and apply:
            result["reason"] = "已采纳并重新计算 personal_score。"

        if not apply:
            result["elapsed_s"] = round(time.time() - started, 2)
            return result

        history = _record_history(previous, _compact_entry(result))
        if not accepted:
            # Keep the previous model active; only the audit trail grows.
            if previous and previous.get("applied"):
                previous["last_attempt"] = result
                previous["history"] = history
                save_profile(previous)
            result["elapsed_s"] = round(time.time() - started, 2)
            _safe_record(result)
            return result

        profile = {
            "version": 1,
            "applied": True,
            "generated_at": result["generated_at"],
            "reason": result["reason"],
            "stats": stats,
            "metrics": result["metrics"],
            "model": model,
            "history": history,
        }
        save_profile(profile)
        if recalc_scores and "personal_score" in capabilities(refresh=True):
            try:
                result["personal_scores_updated"] = recompute_all()
            except Exception as e:  # noqa: BLE001 — profile already saved; retry later
                result["score_error"] = f"{type(e).__name__}: {e}"
                print(f"[personalize] personal_score sweep failed: {e}",
                      file=sys.stderr)
        # Re-save so the applied profile records how many rows were rewritten.
        profile["metrics"] = dict(result["metrics"])
        profile["metrics"]["personal_scores_updated"] = result["personal_scores_updated"]
        save_profile(profile)
        result["elapsed_s"] = round(time.time() - started, 2)
        _safe_record(result)
        return result


def _safe_record(result: dict[str, Any]) -> None:
    """Best-effort task row so the 3-day job is visible in 管线/Jobs."""
    try:
        from .scheduler import record_run
        stats = {
            "applied": result.get("applied"),
            "reason": result.get("reason"),
            "stars": result.get("stats", {}).get("stars"),
            "cv_auc": result.get("metrics", {}).get("cv_auc"),
            "baseline_auc": result.get("metrics", {}).get("baseline_auc"),
            "personal_scores_updated": result.get("personal_scores_updated"),
        }
        record_run("calibrate", "*", status="done",
                   stats=stats, total=1,
                   processed=1 if result.get("applied") else 0,
                   trigger="calibrate")
    except Exception:  # noqa: BLE001, S110 — observability must never fail the job
        pass


# ----- API / CLI surface ---------------------------------------------------

def profile_summary() -> dict[str, Any]:
    p = load_profile()
    base = {
        "active": profile_active(p),
        "path": str(PROFILE_PATH),
        "min_stars": MIN_STARS,
        "cadence_days": 3,
        "boost_lambda": BOOST_LAMBDA,
        "functions": {
            "personal_score": "六维加权 + 0.08 × (类别偏好 − 全库均值)",
            "decay_half_life_days": DECAY_HALF_LIFE_DAYS,
        },
    }
    if not p:
        base["reason"] = "尚未生成偏好画像（需要至少 25 条收藏）。"
        return base
    out = {**p, **base}
    model = p.get("model") or {}
    aff = model.get("affinity") or {}
    cat_detail = (model.get("affinity_detail") or {}).get("categories") or {}
    ordered = sorted(aff.items(), key=lambda kv: kv[1], reverse=True)
    out["affinity_ranked"] = [
        {"category": c, "affinity": v,
         "seen": (cat_detail.get(c) or {}).get("seen"),
         "stars": (cat_detail.get(c) or {}).get("stars"),
         "rate": (cat_detail.get(c) or {}).get("rate")}
        for c, v in ordered
    ]
    src_aff = model.get("source_affinity") or {}
    src_detail = (model.get("source_affinity_detail") or {}).get("families") or {}
    out["source_affinity_ranked"] = [
        {"family": fam, "label": _cn_family(fam), "affinity": v,
         "seen": (src_detail.get(fam) or {}).get("seen"),
         "stars": (src_detail.get(fam) or {}).get("stars"),
         "rate": (src_detail.get(fam) or {}).get("rate")}
        for fam, v in sorted(src_aff.items(), key=lambda kv: kv[1], reverse=True)
    ]
    out["weight_deltas"] = {
        feat: round(float((model.get("weights") or {}).get(feat, 0.0))
                    - float(PRIOR_WEIGHTS.get(feat, 0.0)), 4)
        for feat in FEATURES
    }
    return out


def _cn_family(family: str) -> str:
    return {"sap": "SAP Community", "vibe": "dev.to"}.get(family, family)


def _cn_name(feature: str) -> str:
    return {
        "attention_score": "关注度",
        "novelty_signal": "新颖度",
        "topic_heat": "热门度",
        "recommendation": "推荐度",
        "usefulness": "实用性",
        "development_value": "开发价值",
    }.get(feature, feature)


def format_report(result: dict[str, Any]) -> str:
    """Human report for the CLI / logs - Chinese, one screen."""
    lines: list[str] = ["偏好校准 · " + str(result.get("generated_at"))]
    stats = result.get("stats") or {}
    lines.append(
        f"样本：收藏 {stats.get('stars', 0)} · 未收藏已读 {stats.get('negatives', 0)}"
        f" · 取消收藏 {stats.get('skips', 0)}"
        f"（加权收藏 {stats.get('weighted_stars', 0)}）")
    model = result.get("model") or {}
    if model.get("weights"):
        prior = model.get("prior_weights") or PRIOR_WEIGHTS
        lines.append("权重：" + " · ".join(
            f"{_cn_name(f)} {model['weights'].get(f, 0.0):.3f}" for f in FEATURES))
        lines.append("     相对通用基线：" + " · ".join(
            f"{_cn_name(f)} {model['weights'].get(f, 0) - prior.get(f, 0):+.3f}"
            for f in FEATURES))
        aucs = model.get("feature_auc") or {}
        lines.append("单维区分度 AUC：" + " · ".join(
            f"{_cn_name(f)} {aucs.get(f, 0):.3f}" for f in FEATURES))
        aff = model.get("affinity") or {}
        ranked = sorted(aff.items(), key=lambda kv: kv[1], reverse=True)
        top = [f"{c} {v:+.2f}" for c, v in ranked[:5]]
        bottom = [f"{c} {v:+.2f}" for c, v in ranked[-4:]]
        if top:
            lines.append("更偏好的类别：" + " · ".join(top))
        if bottom:
            lines.append("更不偏好的类别：" + " · ".join(bottom))
        src_aff = model.get("source_affinity") or {}
        if src_aff:
            lines.append("来源偏好（只降不升）：" + " · ".join(
                f"{_cn_family(f)} {v:+.2f}"
                for f, v in sorted(src_aff.items(), key=lambda kv: -kv[1])))
    metrics = result.get("metrics") or {}
    if metrics.get("cv_auc") is not None:
        lines.append(
            f"5 折验证：候选 AUC {metrics['cv_auc']:.3f}"
            f" · 通用基线 {metrics.get('baseline_auc') or 0:.3f}"
            f" · 去掉类别项 {metrics.get('cv_auc_no_boost') or 0:.3f}")
    lines.append("结论：" + ("已采纳" if result.get("applied") else "未采纳")
                 + (f"（{result.get('reason')}）" if result.get("reason") else ""))
    if result.get("personal_scores_updated"):
        lines.append(f"已刷新 personal_score：{result['personal_scores_updated']} 条")
    if result.get("score_error"):
        lines.append(f"刷新失败：{result['score_error']}")
    lines.append(f"耗时 {result.get('elapsed_s', 0):.2f}s")
    return "\n".join(lines)
