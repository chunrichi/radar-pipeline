"""Unit tests for the favorite-driven ranking calibration (radar/personalize.py).

Plain asserts, no pytest needed:

    cd backend && PYTHONPATH=. python tests/test_personalize.py

What is at risk here is not "does the maths run", but the four honesty rules
that make a 3-day auto-tuner safe to leave on:

  * labels follow the newest star/skip decision, not "was ever starred";
  * weights stay non-negative, sum to 1, and move only a little per cycle;
  * a category with thin evidence is shrunk toward the global rate instead of
    being trusted (4 views / 0 stars must not outrank 32 views / 1 star);
  * nothing is written below MIN_STARS, and a candidate that loses the
    cross-validation comparison is rejected while the previous profile stays.

The last two tests swap the MySQL session for a throwaway SQLite file, the same
trick tests/test_signal_state.py uses, so the real label SQL is exercised
without a MySQL server.
"""
from __future__ import annotations

import sys
import tempfile
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

from radar import attention
from radar import personalize as P

# ----- helpers -------------------------------------------------------------

def _label(aid: int, category: str, starred: bool, *, skipped: bool = False,
           scores: dict | None = None, weight: float = 1.0,
           decided: datetime | None = None,
           source: str = "SAP-RSS") -> P.Label:
    base = {
        "attention_score": 0.5,
        "novelty_signal": 0.5,
        "topic_heat": 0.5,
        "recommendation": 0.5,
        "usefulness": 0.5,
        "development_value": 0.5,
    }
    base.update(scores or {})
    return P.Label(aid, category, source, base, starred, skipped,
                   decided, decided, weight)


@contextmanager
def _profile_dir():
    """Point the module at a throwaway directory, restore it afterwards."""
    old_path, old_lock = P.PROFILE_PATH, P.LOCK_PATH
    old_cache = dict(P._CACHE)
    tmp = Path(tempfile.mkdtemp(prefix="radar-profile-"))
    P.PROFILE_PATH = tmp / "preference_profile.json"
    P.LOCK_PATH = tmp / "calibrate.lock"
    P.reset_cache()
    try:
        yield tmp
    finally:
        P.PROFILE_PATH, P.LOCK_PATH = old_path, old_lock
        P._CACHE.update(old_cache)


# ----- AUC / affinity / weights -------------------------------------------

def test_weighted_auc_orders_and_ties() -> None:
    assert P._weighted_auc([(1.0, 1.0)], [(0.0, 1.0)]) == 1.0
    assert P._weighted_auc([(0.0, 1.0)], [(1.0, 1.0)]) == 0.0
    assert P._weighted_auc([(0.5, 1.0)], [(0.5, 1.0)]) == 0.5
    # One positive at 1.0 (weight 2) vs negatives 0.0 and 1.0 (weight 1 each):
    # beats the lower one fully, ties the equal one at half -> 3 / 4.
    assert abs(P._weighted_auc([(1.0, 2.0)], [(0.0, 1.0), (1.0, 1.0)]) - 0.75) < 1e-9


def test_category_affinity_shrinks_thin_evidence() -> None:
    labels = []
    # Strong, well-observed favourite.
    for i in range(30):
        labels.append(_label(i, "SAP-AI", i < 20))
    # Thin, unlucky category: 3 reads, no stars.
    for i in range(100, 103):
        labels.append(_label(i, "RAG-Knowledge", False))
    # News: many reads, one star.
    for i in range(200, 232):
        labels.append(_label(i, "News-Update", i == 200))
    aff, detail = P._category_affinity(labels)
    assert aff["SAP-AI"] > 0
    assert aff["News-Update"] < 0
    # 3 reads with zero stars must not be punished as hard as 32 reads with one.
    assert aff["RAG-Knowledge"] > aff["News-Update"], (aff, detail)
    assert detail["categories"]["SAP-AI"]["rate"] > 0.5


def test_fit_weights_are_bounded_and_include_development_value() -> None:
    labels = []
    for i in range(40):
        labels.append(_label(i, "SAP-AI", True, scores={
            "development_value": 0.9, "recommendation": 0.85,
            "attention_score": 0.4, "topic_heat": 0.2,
        }))
    for i in range(40, 100):
        labels.append(_label(i, "News-Update", False, scores={
            "development_value": 0.2, "recommendation": 0.3,
            "attention_score": 0.6, "topic_heat": 0.7,
        }))
    model = P._fit_model(labels)
    w = model["weights"]
    assert set(w) == set(P.FEATURES)
    assert abs(sum(w.values()) - 1.0) < 1e-6, w
    assert all(v > 0 for v in w.values()), w
    assert w["development_value"] > P.PRIOR_WEIGHTS["development_value"] * 0.9
    # 热门度 is anti-correlated in this fixture, but the multiplier floor keeps
    # it from collapsing to zero or going negative.
    assert w["topic_heat"] >= P.PRIOR_WEIGHTS["topic_heat"] * 0.6 - 1e-6
    assert model["affinity"]["SAP-AI"] > model["affinity"]["News-Update"]


def test_smooth_caps_one_cycle_movement() -> None:
    target = dict(P.PRIOR_WEIGHTS)
    target["attention_score"] = 0.60
    target["topic_heat"] = 0.01
    previous = {"applied": True, "model": {"weights": dict(P.PRIOR_WEIGHTS)}}
    model = P._smooth_toward_previous({"weights": target, "affinity": {}}, previous)
    for feat in P.FEATURES:
        delta = model["weights"][feat] - P.PRIOR_WEIGHTS[feat]
        assert abs(delta) <= P.MAX_WEIGHT_STEP + 1e-4, (feat, delta)
    assert abs(sum(model["weights"].values()) - 1.0) < 1e-6


def test_score_article_composition_and_centering() -> None:
    model = {
        "weights": {"attention_score": 0.5, "recommendation": 0.5},
        "affinity": {"A": 0.6, "B": -0.6},
        "mean_affinity": 0.0,
        "boost_lambda": 0.1,
    }
    profile = {"applied": True, "model": model}
    a = {"category": "A", "attention_score": 0.5, "recommendation": 0.5}
    b = {"category": "B", "attention_score": 0.5, "recommendation": 0.5}
    c = {"category": "Unknown", "attention_score": 0.5, "recommendation": 0.5}
    assert abs(P.score_article(a, profile) - 0.56) < 1e-9
    assert abs(P.score_article(b, profile) - 0.44) < 1e-9
    assert abs(P.score_article(c, profile) - 0.50) < 1e-9
    # Missing dimension: renormalise over the one that exists, not over 2.
    only = {"category": "Unknown", "attention_score": 0.9}
    assert P.score_article(only, profile) == 0.9
    # Inactive profile is None, which is what triggers the rank_score fallback.
    assert P.score_article(a, {"applied": False}) is None
    high = {"category": "A", "attention_score": 1.0, "recommendation": 1.0}
    assert P.score_article(high, profile) == 1.0


def test_source_family_penalty_only_and_thin_source_neutral() -> None:
    labels = []
    for i in range(100):
        labels.append(_label(i, "SAP-AI", i < 50, source="SAP-RSS"))
    for i in range(100, 200):
        labels.append(_label(i, "Tutorial", i == 100, source="Vibe-Coding-Daily"))
    for i in range(200, 205):
        labels.append(_label(i, "Tutorial", False, source="Technology"))
    aff, detail = P._source_affinity(labels)
    assert aff["sap"] > 0 and aff["vibe"] < 0
    # Five weighted rows is not evidence; the family stays out of the model.
    assert "technology" not in aff, detail
    assert P.source_family("Vibe-Coding") == P.source_family("Vibe-Coding-Daily")
    assert P.source_family("SAP-AI") == "sap" and P.source_family("Blog") == "sap"

    model = {
        "weights": {"attention_score": 1.0},
        "affinity": {},
        "mean_affinity": 0.0,
        "boost_lambda": 0.0,
        "source_affinity": {"sap": 0.5, "vibe": -1.0},
        "source_boost_lambda": 0.08,
    }
    profile = {"applied": True, "model": model}
    sap = {"category": "SAP-AI", "source": "SAP-RSS", "attention_score": 0.8}
    vibe = {"category": "Tutorial", "source": "Vibe-Coding", "attention_score": 0.8}
    other = {"category": "Tutorial", "source": "Blog", "attention_score": 0.8}
    assert P.score_article(sap, profile) == 0.8       # positive affinity is clipped
    assert P.score_article(vibe, profile) == 0.72     # -1.0 * 0.08
    assert P.score_article(other, profile) == 0.8


def test_profile_summary_reports_affinity_evidence() -> None:
    with _profile_dir():
        profile = {
            "applied": True,
            "generated_at": "2026-11-28T03:00:00+08:00",
            "model": {
                "weights": dict(P.PRIOR_WEIGHTS),
                "affinity": {"SAP-AI": 0.4, "News-Update": -0.6},
                "affinity_detail": {"base_rate": 0.2, "categories": {
                    "SAP-AI": {"seen": 100, "stars": 32, "rate": 0.32, "affinity": 0.4},
                    "News-Update": {"seen": 32, "stars": 1, "rate": 0.03, "affinity": -0.6},
                }},
                "source_affinity": {"sap": 0.1, "vibe": -0.9},
                "source_affinity_detail": {"base_rate": 0.2, "families": {
                    "sap": {"seen": 435, "stars": 95, "rate": 0.218, "affinity": 0.1},
                    "vibe": {"seen": 64, "stars": 1, "rate": 0.016, "affinity": -0.9},
                }},
                "mean_affinity": -0.2,
            },
        }
        P.save_profile(profile)
        summary = P.profile_summary()
        assert summary["active"] is True
        top = summary["affinity_ranked"][0]
        assert top["category"] == "SAP-AI" and top["seen"] == 100 and top["stars"] == 32
        src = summary["source_affinity_ranked"]
        assert src[0]["family"] == "sap" and src[0]["seen"] == 435
        assert src[1]["label"] == "dev.to"


def test_cross_validation_separates_learned_from_baseline() -> None:
    labels = []
    for i in range(80):
        labels.append(_label(i, "SAP-AI", True, scores={
            "development_value": 0.9, "recommendation": 0.9,
            "usefulness": 0.8, "novelty_signal": 0.7,
            "attention_score": 0.5, "topic_heat": 0.3,
        }))
    for i in range(80, 220):
        labels.append(_label(i, "News-Update", False, scores={
            "development_value": 0.3, "recommendation": 0.4,
            "usefulness": 0.4, "novelty_signal": 0.4,
            "attention_score": 0.6, "topic_heat": 0.7,
        }))
    counts = {"SAP-AI": 400, "News-Update": 400}
    cv = P.cross_validate(labels, counts)
    assert cv["folds"] == P.CV_FOLDS
    assert cv["cv_auc"] is not None and cv["cv_auc"] > 0.80, cv
    assert cv["cv_auc"] >= cv["baseline_auc"] - P.CV_MARGIN, cv
    assert cv["cv_auc"] >= cv["cv_auc_no_boost"], cv


# ----- star / skip decisions ----------------------------------------------

def test_roll_signals_uses_only_newest_decision() -> None:
    now = datetime(2026, 11, 28, 3, 0, 0)
    view = ("view", None, now - timedelta(hours=1))
    star = ("star", 1.0, now - timedelta(hours=2))
    skip = ("skip", 1.0, now - timedelta(minutes=10))

    starred = attention._roll_signals([view, star], ("star", now - timedelta(hours=2)), now)
    unstarred = attention._roll_signals([view, star], ("skip", now - timedelta(minutes=10)), now)
    assert starred > unstarred, (starred, unstarred)
    # The raw star event must not be added twice when it is also the decision.
    assert attention._roll_signals([view], ("star", now - timedelta(hours=2)), now) == starred
    # A bare skip row carries no independent weight: the decision lookup is the
    # one place that decides whether the reader currently likes the article.
    assert attention._roll_signals([skip], None, now) == attention._roll_signals([], None, now)


# ----- persistence / calibrate --------------------------------------------

def test_profile_roundtrip_and_rollback() -> None:
    with _profile_dir():
        assert P.load_profile() is None
        profile = {"applied": True, "generated_at": "2026-11-28T03:00:00+08:00",
                   "model": {"weights": dict(P.PRIOR_WEIGHTS), "affinity": {}}}
        P.save_profile(profile)
        assert P.PROFILE_PATH.exists()
        loaded = P.load_profile()
        assert loaded["model"]["weights"] == P.PRIOR_WEIGHTS
        assert P.profile_active(loaded) is True
        P.PROFILE_PATH.unlink()
        P.reset_cache()
        assert P.load_profile() is None
        assert P.profile_active() is False


def test_calibrate_refuses_below_min_stars() -> None:
    orig = (P.load_labels, P.corpus_category_counts, P._safe_record, P.capabilities)
    with _profile_dir() as tmp:
        P.load_labels = lambda now=None: [_label(i, "SAP-AI", i == 0) for i in range(3)]
        P.corpus_category_counts = lambda: {"SAP-AI": 100}
        P._safe_record = lambda result: None
        P.capabilities = lambda refresh=False: set(P.FEATURES) | {"category", "personal_score"}
        try:
            result = P.calibrate(apply=True, force=True)
        finally:
            P.load_labels, P.corpus_category_counts, P._safe_record, P.capabilities = orig
        assert result["applied"] is False
        assert "收藏不足" in result["reason"]
        assert not (tmp / "preference_profile.json").exists()


def test_calibrate_applies_and_then_skips_without_new_favorites() -> None:
    orig = (P.load_labels, P.corpus_category_counts, P._safe_record,
            P.capabilities, P.recompute_all)
    labels = []
    old = datetime.now() - timedelta(days=30)
    for i in range(40):
        labels.append(_label(i, "SAP-AI", True, decided=old, scores={
            "development_value": 0.9, "recommendation": 0.9,
            "usefulness": 0.8, "novelty_signal": 0.7,
            "attention_score": 0.5, "topic_heat": 0.3,
        }))
    for i in range(40, 140):
        labels.append(_label(i, "News-Update", False, decided=old, scores={
            "development_value": 0.3, "recommendation": 0.4,
            "usefulness": 0.4, "novelty_signal": 0.4,
            "attention_score": 0.6, "topic_heat": 0.7,
        }))
    with _profile_dir():
        P.load_labels = lambda now=None: list(labels)
        P.corpus_category_counts = lambda: {"SAP-AI": 500, "News-Update": 500}
        P._safe_record = lambda result: None
        P.capabilities = lambda refresh=False: set(P.FEATURES) | {"category", "personal_score"}
        P.recompute_all = lambda batch=5000: 123
        try:
            first = P.calibrate(apply=True, force=True)
            assert first["applied"] is True, first
            assert first["personal_scores_updated"] == 123
            saved = P.load_profile()
            assert saved and saved["applied"] is True
            assert abs(sum(saved["model"]["weights"].values()) - 1.0) < 1e-6

            second = P.calibrate(apply=True, force=False)
            assert second["applied"] is False
            assert "没有新的收藏" in second["reason"]
        finally:
            (P.load_labels, P.corpus_category_counts, P._safe_record,
             P.capabilities, P.recompute_all) = orig


# ----- label SQL (SQLite stand-in for MySQL) ------------------------------

@contextmanager
def _sqlite_labels(labels: list[tuple]) -> None:
    """Run load_labels against SQLite with the MySQL-specific bits patched."""
    tmp = Path(tempfile.mkdtemp(prefix="radar-labels-"))
    engine = create_engine(f"sqlite:///{tmp / 'labels.db'}")
    Session = sessionmaker(bind=engine, autocommit=False, autoflush=False)
    with engine.begin() as c:
        c.execute(text("""
            CREATE TABLE articles (
                id INTEGER PRIMARY KEY, category TEXT, source TEXT,
                attention_score REAL, novelty_signal REAL, topic_heat REAL,
                recommendation REAL, usefulness REAL, development_value REAL
            )
        """))
        c.execute(text("""
            CREATE TABLE user_signals (
                id INTEGER PRIMARY KEY AUTOINCREMENT, article_id INTEGER,
                event TEXT, value REAL, session TEXT, ts TEXT
            )
        """))
        for row in labels:
            c.execute(text("""
                INSERT INTO articles (id, category, source, attention_score,
                    novelty_signal, topic_heat, recommendation, usefulness,
                    development_value)
                VALUES (:id, :cat, 'SAP-RSS', .5, .5, .5, .5, .5, .5)
            """), {"id": row[0], "cat": row[1]})

    @contextmanager
    def fake_mysql():
        s = Session()
        try:
            yield s
            s.commit()
        finally:
            s.close()

    old = (P.mysql_session, P.capabilities, P.eligible, P._tables, P._decay)
    P.mysql_session = fake_mysql
    P.capabilities = lambda refresh=False: set(P.FEATURES) | {"category", "source"}
    P.eligible = lambda alias="": "1=1"
    P._tables = lambda: {"user_signals"}
    P._decay = lambda ts, now, half_life_days=P.DECAY_HALF_LIFE_DAYS: 1.0
    try:
        yield Session
    finally:
        P.mysql_session, P.capabilities, P.eligible, P._tables, P._decay = old


def test_load_labels_follows_newest_star_or_skip() -> None:
    from sqlalchemy import text as sql_text
    rows = [(1, "SAP-AI"), (2, "Tutorial"), (3, "News-Update")]
    with _sqlite_labels(rows) as Session:
        s = Session()
        try:
            events = [
                (1, "star", "2026-11-01 10:00:00"),
                (1, "skip", "2026-11-02 10:00:00"),   # un-star wins
                (2, "skip", "2026-11-01 10:00:00"),
                (2, "star", "2026-11-02 10:00:00"),   # re-star wins
                (3, "view", "2026-11-01 10:00:00"),   # never starred
            ]
            for aid, ev, ts in events:
                s.execute(sql_text(
                    "INSERT INTO user_signals (article_id, event, value, ts) "
                    "VALUES (:a, :e, 1.0, :t)"), {"a": aid, "e": ev, "t": ts})
            s.commit()
        finally:
            s.close()
        labels = {lab.article_id: lab for lab in P.load_labels()}
        assert labels[1].starred is False and labels[1].skipped is True
        assert labels[2].starred is True and labels[2].skipped is False
        assert labels[3].starred is False and labels[3].skipped is False


if __name__ == "__main__":
    failures = 0
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            try:
                fn()
                print(f"  ok   {name}")
            except AssertionError as e:
                failures += 1
                print(f"  FAIL {name}: {e}")
            except Exception as e:  # noqa: BLE001 — report, do not abort the file
                failures += 1
                print(f"  ERR  {name}: {type(e).__name__}: {e}")
    print(f"{'FAILED' if failures else 'PASSED'} ({failures} failure(s))")
    sys.exit(1 if failures else 0)
