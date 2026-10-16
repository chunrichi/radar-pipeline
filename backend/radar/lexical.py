"""Lexical similarity — the corpus-relative half of novelty and topic heat.

Why this module exists (2026-10-11)
-----------------------------------
The novelty stage was written against MiniMax embeddings. Measured on the
server, that path is dead in two independent ways:

* ``POST {LLM_BASE_URL}/embeddings`` with the OpenAI ``input`` parameter is
  rejected by MiniMax's native handler — ``2013 invalid params …
  expr_path=texts, cause=missing required parameter``. The OpenAI SDK turns the
  resulting ``{"vectors": null}`` body into ``ValueError: No embedding data
  received``.
* Sending the native shape (``{"model": "embo-01", "texts": [...], "type":
  "db"}``) answers ``1008 insufficient balance``: embeddings bill against the
  account balance, *not* the M3 Token Plan that classifies articles.

So every call failed and ``attention._embed_text`` silently fell back to a
sha256 pseudo-vector (1024 floats drawn from 32 distinct bytes). Those fake
vectors were stored in ``article_embeddings`` and compared against each other,
which yields *random* cosines — ``novelty_signal`` ended up as noise dressed up
as a measurement. Absence would have been honest; fake numbers were not.

This module replaces that with something the pipeline can actually stand
behind: TF-IDF cosine over the article's own title + summary, computed in
process, costing no quota and no network. It answers the same question the
embeddings were meant to answer — "is this a rehash of something already in
the corpus?" — with a signal whose provenance we can explain. On the live
corpus it finds the real reposts (identical SAP titles at 0.5–0.6 cosine).

Two scores come out of one neighbour graph:

``novelty_signal``  composed from ``1 - max cosine`` against the classified
                    corpus and the LLM's own ``novelty_llm`` — the composition
                    the ``novelty_llm`` column comment always promised but
                    which was never implemented.
``topic_heat``      how hot the subject is right now, shown as 热门度: how
                    fresh the topic's newest article is, how many articles in
                    the last 90 days cover it, and whether the story has been
                    repeated. Calibrated against a live corpus (see the
                    ``_HEAT_*`` constants) so the axis has a
                    usable spread instead of pinning at 0.

Nothing here touches the database, the network or the clock — the DB-facing
glue lives in ``attention.py`` so the formulas stay unit-testable.
"""
from __future__ import annotations

import math
import re
from collections import Counter
from dataclasses import dataclass, field

# ----- tokenization -------------------------------------------------------

# Han runs (BMP + compatibility) plus the SIP/Ext-B planes, matched whole and
# then cut into bigrams: bigrams make Chinese content overlap visible without
# shipping a segmenter. A run of exactly one Han character has no bigram, so the
# character itself is kept (rare, and the only token available for that text).
_CJK_RUN = re.compile(
    r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff"
    r"\U00020000-\U0002ffff]+")
# Latin/number words. Single characters are dropped (noise in English, and
# noise in code identifiers); +, #, . and _ keep token names intact
# (`gpt-4o`, `c#`, `node.js`, `prompt_cache`).
_LATIN_WORD = re.compile(r"[a-z0-9][a-z0-9+#._-]+")


def tokenize(text: str) -> list[str]:
    """Title + summary → comparable tokens (latin words + Han bigrams)."""
    if not text:
        return []
    lowered = text.lower()
    tokens: list[str] = []
    for m in _LATIN_WORD.finditer(lowered):
        # Trailing sentence punctuation gets glued on by the identifier class
        # ("performance." would never match "performance"), so strip it —
        # interior characters stay, keeping `node.js`, `gpt-4o`, `c++`, `c#`.
        tok = m.group(0).rstrip("._-")
        if len(tok) >= 2:
            tokens.append(tok)
    for run in _CJK_RUN.findall(lowered):
        if len(run) == 1:
            tokens.append(run)
        else:
            tokens.extend(run[i:i + 2] for i in range(len(run) - 1))
    return tokens


# ----- TF-IDF index -------------------------------------------------------

def tfidf_vectors(docs: list[tuple[int, str]]) -> dict[int, dict[str, float]]:
    """L2-normalized TF-IDF vectors, sublinear TF, smoothed IDF.

    ``docs`` is ``[(article_id, text)]``. Documents with no tokens are simply
    absent from the result.

    Terms carried by more than ``MAX_DF_RATIO`` of the corpus are dropped
    before weighting. Measured on the live corpus, the summary template the
    classifier writes ("这篇文章…适合…参考价值") puts 文章 in 81% of documents
    and 价值/参考/适合/内容 in 30-48% — vocabulary that says nothing about
    whether two articles are the same story, but which the idf floor (log(...)+1,
    never 0) still rewards. The cutoff is skipped when the corpus is small or so
    uniform that dropping high-df terms would strip most of its vocabulary,
    because then high df *is* the signal.
    """
    tokenized: list[tuple[int, list[str]]] = [(i, tokenize(t)) for i, t in docs]
    df: Counter[str] = Counter()
    for _id, toks in tokenized:
        df.update(set(toks))
    n = max(1, len(tokenized))
    idf = {t: math.log((n + 1) / (c + 1)) + 1.0 for t, c in df.items()}

    drop: set[str] = set()
    if n >= MAX_DF_MIN_DOCS:
        over = {t for t, c in df.items() if c / n > MAX_DF_RATIO}
        # Guard: on a narrow corpus every content term looks ubiquitous.
        if over and len(over) <= MAX_DF_MAX_SHARE * max(1, len(df)):
            drop = over

    vectors: dict[int, dict[str, float]] = {}
    for art_id, toks in tokenized:
        if not toks:
            continue
        tf = Counter(t for t in toks if t not in drop)
        if not tf:
            tf = Counter(toks)          # never empty a document out
        vec = {t: (1.0 + math.log(c)) * idf[t] for t, c in tf.items()}
        norm = math.sqrt(sum(w * w for w in vec.values()))
        if norm <= 0:
            continue
        vectors[art_id] = {t: w / norm for t, w in vec.items()}
    return vectors


class LexicalIndex:
    """An inverted index over TF-IDF vectors; answers "who is this like?"."""

    def __init__(self, vectors: dict[int, dict[str, float]]):
        self.vectors = vectors
        self.postings: dict[str, list[tuple[int, float]]] = {}
        for art_id, vec in vectors.items():
            for term, weight in vec.items():
                self.postings.setdefault(term, []).append((art_id, weight))

    def similarities(self, art_id: int, vec: dict[str, float]) -> dict[int, float]:
        """Cosine similarity against every other indexed document.

        Sparse accumulation over shared terms only — a query touches the
        postings of its own terms, never the whole corpus.
        """
        acc: dict[int, float] = {}
        postings = self.postings
        for term, qw in vec.items():
            for other_id, ow in postings.get(term, ()):
                if other_id == art_id:
                    continue
                acc[other_id] = acc.get(other_id, 0.0) + qw * ow
        return acc

    def best_match(self, art_id: int, vec: dict[str, float]) -> float:
        """Highest cosine against any other document (0.0 when corpus is bare)."""
        best = 0.0
        for sim in self.similarities(art_id, vec).values():
            if sim > best:
                best = sim
        return best

    def top_terms(self, vec: dict[str, float], count: int) -> list[str]:
        """The `count` most distinctive terms of a document, by TF-IDF weight."""
        return [t for t, _w in sorted(vec.items(), key=lambda kv: -kv[1])[:count]]


# ----- constants (calibrated against the live corpus, 2026-10-11) ---------

# Document-frequency cutoff for boilerplate (see tfidf_vectors). 30% catches the
# classifier's own summary template; applied only from 50 documents up, and only
# when it would drop at most a fifth of the vocabulary.
MAX_DF_RATIO = 0.30
MAX_DF_MIN_DOCS = 50
MAX_DF_MAX_SHARE = 0.20

# A pair at/above this cosine is "the same story". Live corpus: 6.0% of
# classified articles have such a neighbour, and the top of the distribution is
# real reposts (identical SAP titles at 0.50–0.59) — so the threshold sits
# above the lexical noise floor (~0.15) and below the duplicates.
SIM_THRESHOLD = 0.30

# Novelty is the documented composition of the LLM judgement and the corpus
# comparison. Weights are renormalized when one side is missing.
NOVELTY_LLM_WEIGHT = 0.5
NOVELTY_CORPUS_WEIGHT = 0.5

# Topic heat. The corpus is mostly an archive (median article age ~80 days, and
# only ~450 rows inside 30 days), so pure "recent co-activity" is 0 for 97% of
# rows; heat is therefore led by topic freshness, with activity and repetition
# as the upper half of the range. Weights and half-life were fitted against a
# live corpus so the axis spreads over 0.05–0.8 instead of pinning at 0.
HEAT_TOPIC_WINDOW_DAYS = 90     # "recent" for topic activity
HEAT_TOPIC_TERMS = 10           # distinctive terms sampled per article
HEAT_TOPIC_MIN_OVERLAP = 2      # …two of them shared ⇒ same topic
HEAT_SIM_THRESHOLD = 0.20       # "neighbour" for the repetition term
HEAT_HALF_LIFE_DAYS = 30.0      # freshness decay of the topic's newest article
HEAT_TOPIC_TARGET_SAT = 6       # log-saturation points
HEAT_SIMILAR_TARGET_SAT = 3
HEAT_W_FRESHNESS = 0.55
HEAT_W_TOPIC = 0.25
HEAT_W_SIMILAR = 0.20


@dataclass
class Profile:
    """Everything the two formulas need, measured for one article."""
    corpus_size: int = 0
    max_sim: float = 0.0
    similar_count: int = 0
    duplicate_count: int = 0
    topic_recent: int = 0
    newest_member_age_days: float | None = None
    members: list[int] = field(default_factory=list)


def profile(index: LexicalIndex, art_id: int, vec: dict[str, float],
            ages: dict[int, float | None], *,
            sim_threshold: float = SIM_THRESHOLD,
            heat_sim_threshold: float = HEAT_SIM_THRESHOLD,
            topic_terms: int = HEAT_TOPIC_TERMS,
            topic_min_overlap: int = HEAT_TOPIC_MIN_OVERLAP,
            topic_window_days: int = HEAT_TOPIC_WINDOW_DAYS) -> Profile:
    """Measure one article's position in the corpus.

    ``ages`` maps corpus id → age in days (``None`` when the date is unknown).
    """
    similarities = index.similarities(art_id, vec)
    max_sim = 0.0
    duplicates: list[int] = []
    neighbors: list[int] = []
    for other_id, sim in similarities.items():
        if sim > max_sim:
            max_sim = sim
        if sim >= sim_threshold:
            duplicates.append(other_id)
        if sim >= heat_sim_threshold:
            neighbors.append(other_id)

    # Topic activity: how many corpus articles share at least
    # `topic_min_overlap` of this article's most distinctive terms.
    candidates: dict[int, int] = {}
    for term in index.top_terms(vec, topic_terms):
        for other_id, _w in index.postings.get(term, ()):
            if other_id != art_id:
                candidates[other_id] = candidates.get(other_id, 0) + 1
    topic_hits = [o for o, overlap in candidates.items()
                  if overlap >= topic_min_overlap]
    topic_recent = sum(1 for o in topic_hits
                       if (ages.get(o) is not None
                           and ages[o] <= topic_window_days))

    seen = set(neighbors)
    members = neighbors + [o for o in topic_hits if o not in seen]
    member_ages = [ages[o] for o in members if ages.get(o) is not None]
    own_age = ages.get(art_id)
    if own_age is not None:
        member_ages.append(own_age)
    newest = min(member_ages) if member_ages else None

    return Profile(corpus_size=len(index.vectors), max_sim=max_sim,
                   similar_count=len(neighbors), duplicate_count=len(duplicates),
                   topic_recent=topic_recent,
                   newest_member_age_days=newest, members=members)


def _sat(count: float, target: float) -> float:
    """log1p saturation: 0 at 0, 1.0 at ``target``, then capped."""
    if count <= 0:
        return 0.0
    return min(1.0, math.log1p(count) / math.log1p(target))


def novelty_signal(novelty_llm: float | None, max_sim: float,
                   *, llm_weight: float = NOVELTY_LLM_WEIGHT,
                   corpus_weight: float = NOVELTY_CORPUS_WEIGHT) -> float:
    """Compose the stored novelty from the LLM judgement and the corpus.

    The composition was always the documented intent (the ``novelty_llm``
    column comment says so) but was never implemented. Weights renormalize
    when the LLM score is missing, so a row that was never classified still
    gets a corpus-only novelty instead of a NULL.
    """
    corpus_novelty = max(0.0, min(1.0, 1.0 - max_sim))
    if novelty_llm is None or not math.isfinite(float(novelty_llm)):
        return round(corpus_novelty, 3)
    llm = max(0.0, min(1.0, float(novelty_llm)))
    total = llm_weight + corpus_weight
    if total <= 0:
        return round(corpus_novelty, 3)
    return round((llm_weight * llm + corpus_weight * corpus_novelty) / total, 3)


def topic_heat(*, topic_recent: int, similar_count: int = 0,
               newest_member_age_days: float | None) -> float:
    """How hot this topic is *now*, 0..1.

    ``topic_recent``            corpus articles in the last 90 days on the topic
    ``similar_count``           corpus articles at/above HEAT_SIM_THRESHOLD
    ``newest_member_age_days``  age of the most recent article in the topic
                                (itself or a neighbour); None when unknown
    """
    freshness = 0.0
    if newest_member_age_days is not None and math.isfinite(float(newest_member_age_days)):
        freshness = 0.5 ** (max(0.0, float(newest_member_age_days)) / HEAT_HALF_LIFE_DAYS)
    raw = (HEAT_W_FRESHNESS * freshness
           + HEAT_W_TOPIC * _sat(topic_recent, HEAT_TOPIC_TARGET_SAT)
           + HEAT_W_SIMILAR * _sat(similar_count, HEAT_SIMILAR_TARGET_SAT))
    return round(max(0.0, min(1.0, raw)), 3)
