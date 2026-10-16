"""Unit tests for the curation / ordering / body-quality rules.

Plain asserts, no pytest needed — runs anywhere the backend deps are importable:

    cd backend && PYTHONPATH=. python tests/test_curation_logic.py

Covers the three rules that decide what gets deleted, because a wrong rule here
deletes real articles:
  * detect_junk must never mark a real article just because its pub_date is
    broken (58 Vibe-Coding rows carry the 1970 epoch date);
  * looks_like_nav must not call a long real post "navigation";
  * _rank_order must always be deterministic (that bug is what put the leftover
    "verify" row first).
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from radar.curation import detect_junk                    # noqa: E402
from radar.enrich import count_lines, looks_like_nav      # noqa: E402


def _row(**kw) -> dict:
    base = {
        "id": 1, "source": "SAP-RSS", "title": "A real article",
        "link": "https://community.sap.com/t5/x/y", "summary": "s" * 200,
        "summary_zh": "中" * 100, "content": None, "markdown_len": None,
        "content_lines": None, "fetch_status": None, "pub_date": None,
        "category": "Integration",
    }
    base.update(kw)
    return base


def test_placeholder_rows() -> None:
    assert detect_junk(_row(title="verify", link="http://verify.example.com",
                            summary="verify"))["reason"] == "placeholder"
    assert detect_junk(_row(title="Test Article",
                            link="https://example.com/test"))["reason"] == "placeholder"
    assert detect_junk(_row(title="Test", link="https://community.sap.com/t5/q/test/qaq-p/1",
                            summary="Test"))["reason"] == "placeholder"
    assert detect_junk(_row(title="test title", summary="x"))["reason"] == "placeholder"


def test_llm_failure_summary_is_junk() -> None:
    """The Vibe-Coding importer persisted LLM failures into `summary`."""
    v = detect_junk(_row(source="Vibe-Coding",
                         title="RAG vs Fine-Tuning: Which One Should You Actually Use",
                         summary="LLM调用失败: HTTP Error 402: Payment Required",
                         pub_date=None))
    assert v and v["reason"] == "llm_failed", v
    assert detect_junk(_row(summary="处理失败: timeout"))["reason"] == "llm_failed"


def test_body_fetch_failure_is_junk() -> None:
    assert detect_junk(_row(fetch_status=403, summary="x" * 61))["reason"] == "body_failed"
    assert detect_junk(_row(fetch_status=404, summary="x" * 36))["reason"] == "body_failed"


def test_no_text_needs_every_signal() -> None:
    v = detect_junk(_row(title="xyz9", summary="", summary_zh="", content=None,
                         markdown_len=None))
    assert v and v["reason"] == "no_text", v
    # a short title with a real summary is fine
    assert detect_junk(_row(title="xyz9", summary="a" * 200)) is None
    # a long title with no text is left for a human, not auto-deleted
    assert detect_junk(_row(title="A reasonably long title", summary="",
                            summary_zh="")) is None


def test_nav_only_from_enrichment() -> None:
    assert detect_junk(_row(content_status="nav_only"))["reason"] == "nav_only"


def test_real_articles_are_never_junk() -> None:
    """Regression guard: 58 rows have pub_date=1970 but real content."""
    real = _row(source="Vibe-Coding",
                title="Detailed JavaScript Event Loop and Concurrency Model",
                link="https://dev.to/sharique/detailed-js-event-loop-3lf5",
                summary="这是一篇讲 JavaScript 事件循环与并发模型的文章。",
                pub_date=None, fetch_status=0)
    assert detect_junk(real) is None, detect_junk(real)
    with_body = _row(content="# Title\n\n" + "real text " * 200, markdown_len=2000)
    assert detect_junk(with_body) is None


def test_recovered_rows_stop_being_junk() -> None:
    """After enrich.py captured the body, the legacy error text in `summary`
    must not keep the row flagged as 原文丢失 (that caused an un-delete /
    re-mark oscillation with the daily curate pass)."""
    recovered = _row(source="Vibe-Coding", fetch_status=200,
                     summary="LLM调用失败: HTTP Error 402: Payment Required",
                     content="# RAG vs Fine-Tuning\n\n" + "body " * 300,
                     markdown_len=1500, content_status="ok",
                     deleted_at=None, delete_reason=None)
    assert detect_junk(recovered) is None, detect_junk(recovered)
    # and a 403/404 marker also stops mattering once the body is captured
    fetched = dict(recovered, fetch_status=403)
    assert detect_junk(fetched) is None, detect_junk(fetched)


def test_looks_like_nav() -> None:
    nav = ("[Skip to main content](https://x/skip) "
           "[Sign in](https://x/login) [Register now](https://x/reg) "
           "[Cookie settings](https://x/cookies) [Privacy policy](https://x/p) "
           "[Home](https://x) [Products](https://x/p) [Support](https://x/s) "
           "[Community](https://x/c) ") * 12
    assert looks_like_nav(nav) is True
    assert looks_like_nav("short") is True

    real = ("# Monitoring Dashboards in SAP Cloud ALM\n\n"
            "This post walks through the setup of monitoring dashboards, the "
            "prerequisites in the BTP cockpit, and the exact steps to wire an "
            "alert channel to a Teams webhook so on-call engineers get paged. " * 4 +
            "\n\n## Prerequisites\n\n"
            "You need an SAP Cloud ALM tenant, the monitoring role assigned, and "
            "a Teams webhook URL. Create the webhook first, then paste it into "
            "the alert configuration panel described below. " * 4)
    assert looks_like_nav(real) is False
    assert count_lines("# a\n\n\nb\n") == 2


def test_candidate_prefilter_sql_is_parameterized() -> None:
    """The scan query must use bound params for titles, never string splicing."""
    from radar.curation import PLACEHOLDER_TITLES, _candidate_sql
    sql, params = _candidate_sql(None)
    bound = {params[k] for k in params if k.startswith("t")}
    assert bound == set(PLACEHOLDER_TITLES), bound ^ set(PLACEHOLDER_TITLES)
    assert "fetch_status IN (403, 404)" in sql
    assert "REGEXP" in sql
    # source filter is bound too
    sql2, params2 = _candidate_sql("SAP-RSS")
    assert params2["src"] == "SAP-RSS"


def test_rank_order_is_deterministic() -> None:
    from radar.api import _TIEBREAK, _rank_order
    cols = {"rank_score", "recommendation", "attention_score",
            "novelty_signal", "user_signal_score", "topic_heat", "pub_date"}
    for sort in ("rank_score", "rec", "attention", "novelty", "heat", "user"):
        order = _rank_order(sort, cols)
        assert order.endswith(_TIEBREAK), order
        assert "IS NULL ASC" in order, order
    assert _rank_order("pub_date", cols) == _TIEBREAK
    # unknown sort and missing columns both degrade to the tiebreak
    assert _rank_order("nonsense", cols) == _TIEBREAK
    assert _rank_order("rank_score", {"pub_date"}) == _TIEBREAK
    assert _rank_order("heat", {"pub_date"}) == _TIEBREAK


def test_quota_reset_lands_on_fixed_beijing_boundaries() -> None:
    """Token Plan windows reset at 00/05/10/15/20 Beijing time, not now+5h."""
    from datetime import datetime, timedelta, timezone

    from radar.classifier import next_quota_reset

    # naive input is read as Beijing wall clock
    assert next_quota_reset(datetime(2026, 10, 10, 22, 11)).isoformat() == \
        "2026-10-11T00:00:00+08:00"
    assert next_quota_reset(datetime(2026, 10, 10, 23, 59)).isoformat() == \
        "2026-10-11T00:00:00+08:00"
    # exactly on a boundary → the *next* one
    assert next_quota_reset(datetime(2026, 10, 11, 0, 0)).isoformat() == \
        "2026-10-11T05:00:00+08:00"
    assert next_quota_reset(datetime(2026, 10, 11, 0, 30)).isoformat() == \
        "2026-10-11T05:00:00+08:00"
    assert next_quota_reset(datetime(2026, 10, 11, 5, 50)).isoformat() == \
        "2026-10-11T10:00:00+08:00"
    # UTC-aware input gives the same instant
    assert next_quota_reset(
        datetime(2026, 10, 10, 14, 11, tzinfo=timezone.utc)
    ).isoformat() == "2026-10-11T00:00:00+08:00"
    # always in the future and never more than 5h away
    for hour in range(0, 24):
        now = datetime(2026, 10, 10, hour, 33)
        delta = next_quota_reset(now) - now.replace(tzinfo=next_quota_reset(now).tzinfo)
        assert timedelta(0) < delta <= timedelta(hours=5, minutes=1), (hour, delta)


def test_clock_is_beijing_and_serializes_with_offset() -> None:
    from datetime import datetime, timezone

    from radar import clock

    assert clock.now().utcoffset().total_seconds() == 8 * 3600
    assert clock.now_naive().tzinfo is None
    # naive values are Beijing wall clock
    assert clock.iso(datetime(2026, 10, 10, 22, 49)) == "2026-10-10T22:49:00+08:00"
    # aware values keep the same instant, expressed in Beijing
    assert clock.iso(datetime(2026, 10, 10, 14, 49, tzinfo=timezone.utc)) == \
        "2026-10-10T22:49:00+08:00"
    # the API hands out an offset, and a client can round-trip it
    parsed = clock.parse("2026-10-11T00:00:00+08:00")
    assert parsed.isoformat() == "2026-10-11T00:00:00+08:00"
    # legacy 'Z' strings (old scheduler.json) were UTC
    assert clock.parse("2026-10-10T14:11:19Z").isoformat() == "2026-10-10T22:11:19+08:00"
    # legacy naive values in state files were UTC too
    assert clock.parse_legacy_utc("2026-10-10T16:00:00").isoformat() == \
        "2026-10-11T00:00:00+08:00"
    assert clock.day(datetime(2026, 10, 10, 23, 30)) == "2026-10-10"
    assert clock.day(datetime(2026, 10, 10, 17, 30, tzinfo=timezone.utc)) == "2026-10-11"
    assert clock.to_jsonable({"t": datetime(2026, 10, 10, 22, 49)}) == \
        {"t": "2026-10-10T22:49:00+08:00"}


def test_body_extractor_finds_the_article_container() -> None:
    """The SAP extractor must prefer the message body over page chrome."""
    from radar.enrich import _extract_body, _looks_like_listing
    page = ("<html><head><title>Post</title></head><body>"
            "<nav>" + "<a href='/x'>menu</a>" * 60 + "</nav>"
            "<div class='lia-message-body-content'><h2>Heading</h2>"
            "<p>" + "real paragraph text. " * 40 + "</p>"
            "<ul><li>one</li><li>two</li></ul></div></body></html>")
    body, has_container = _extract_body(page)
    assert has_container is True
    assert "real paragraph text" in body
    assert body.count("menu") == 0
    assert "- one" in body and "## Heading" in body

    listing = "<html><body>" + "<article><h2>teaser</h2></article>" * 6 + "</body></html>"
    body2, has2 = _extract_body(listing)
    assert has2 is False
    assert _looks_like_listing(listing) is True
    assert _looks_like_listing(page) is False


def test_fetcher_registry_covers_both_sources() -> None:
    from radar import fetchers
    assert set(fetchers.REGISTRY) == {"SAP-RSS", "Vibe-Coding"}
    for fn in fetchers.REGISTRY.values():
        assert callable(fn)


def test_devto_fetch_shape() -> None:
    from radar.fetchers.devto import DEFAULT_TAGS, configured_tags, normalize_link
    assert normalize_link("https://dev.to/u/slug?utm=x#y") == "https://dev.to/u/slug"
    assert normalize_link("https://dev.to/u/slug/?a=1") == "https://dev.to/u/slug"
    assert normalize_link("") == ""
    # dev.to tags are lowercase alphanumeric — no hyphens
    assert all(t.isalnum() and t.islower() for t in configured_tags())
    assert "vibecoding" in configured_tags() and set(configured_tags()) <= set(DEFAULT_TAGS)


def test_classify_contract_carries_the_extraction() -> None:
    """The digest must come out of the classification call, not a second pass."""
    from radar.classifier import ClassifyResult, JSON_SCHEMA, SYSTEM_PROMPT
    assert "content_summary" in JSON_SCHEMA["properties"]
    assert "content_summary" in JSON_SCHEMA["required"]
    assert "content_summary" in SYSTEM_PROMPT
    assert "content_summary" in ClassifyResult.model_fields
    # defaulting: a model that omits the field must not break the run
    from radar.classifier import Classifier
    clf = Classifier.__new__(Classifier)
    data = clf._normalize_fields({
        "development_value": 0.5, "novelty_llm": 0.5, "usefulness": 0.5,
        "recommendation": 0.5, "attention_score": 0.5, "audience_tags": ["x"],
        "cluster_hint": "topic-a", "category": "Tutorial",
        "category_options": [{"category": "Tutorial", "probability": 1.0}],
        "rationale": "r", "summary": "s",
    })
    assert data["content_summary"] == ""
    # …and an alias is accepted
    data2 = clf._normalize_fields({
        "development_value": 0.5, "novelty_llm": 0.5, "usefulness": 0.5,
        "recommendation": 0.5, "attention_score": 0.5, "audience_tags": ["x"],
        "cluster_hint": "topic-a", "category": "Tutorial",
        "category_options": [{"category": "Tutorial", "probability": 1.0}],
        "rationale": "r", "summary": "s", "digest": "摘要：x",
    })
    assert data2["content_summary"] == "摘要：x"


def test_classify_queue_puts_captured_rows_first() -> None:
    """Rate matching: classification must chase the capture, not outrun it."""
    import inspect
    import radar
    src = inspect.getsource(radar._list_pending_articles)
    assert "CHAR_LENGTH(content) > 0) DESC" in src
    assert "pub_date DESC, id DESC" in src


def test_classify_prefers_the_captured_body() -> None:
    """Wiring check: a row with a captured original must classify on the body,
    not on the 100-character teaser (that is the whole point of enrich)."""
    import json as _json
    from radar.classifier import Classifier

    clf = Classifier.__new__(Classifier)          # no client, no network
    clf.use_cache = False
    clf._anthropic = None
    seen: dict = {}

    def fake_call_once(messages, max_tokens=None):
        seen["messages"] = messages
        return _json.dumps({
            "development_value": 0.5, "novelty_llm": 0.5, "usefulness": 0.5,
            "recommendation": 0.5, "attention_score": 0.5,
            "audience_tags": ["dev"], "cluster_hint": "topic-x",
            "category": "Vibe-Coding",
            "category_options": [{"category": "Vibe-Coding", "probability": 1.0}],
            "rationale": "r", "summary": "s",
        })

    clf._call_once = fake_call_once                   # type: ignore[assignment]
    import radar.classifier as mod
    original = mod.read_quota_state
    mod.read_quota_state = lambda: None               # type: ignore[assignment]
    try:
        clf.classify(title="T", summary="SHORT TEASER",
                     tags="ai", content="BODY-MARKER " * 50)
    finally:
        mod.read_quota_state = original               # type: ignore[assignment]

    user = seen["messages"][1]["content"]
    assert "BODY-MARKER" in user and "SHORT TEASER" in user
    # body before the teaser, and the system prompt is untouched (cache-safe)
    assert user.index("BODY-MARKER") < user.index("SHORT TEASER")
    assert seen["messages"][0]["content"].startswith("你是一个技术内容评估助手")


def test_devto_api_url_mapping() -> None:
    from radar.enrich import _devto_slug
    assert _devto_slug("https://dev.to/user/some-post-3lf5") == "user/some-post-3lf5"
    assert _devto_slug("https://www.dev.to/user/some-post/?utm=x") == "user/some-post"
    assert _devto_slug("https://community.sap.com/t5/x/y") == ""


# ----- novelty / topic heat (2026-10-11: embeddings → lexical) -------------

def test_lexical_tokens_cover_english_and_chinese() -> None:
    from radar.lexical import tokenize
    toks = tokenize("Prompt Caching in SAP BTP 中文标题测试")
    assert "prompt" in toks and "caching" in toks and "sap" in toks
    # han is cut into bigrams; single characters are not discriminative
    assert {"中文", "文标", "标题", "题测", "测试"} <= set(toks)
    # token names survive: c#, node.js, gpt-4o, prompt_cache
    assert "gpt-4o" in tokenize("GPT-4o is here")
    assert "node.js" in tokenize("Use node.js for this")
    # sentence punctuation must not invent a second token: "performance." and
    # "performance" have to be the same term or every prose summary matches worse
    assert "performance" in tokenize("Caching improves performance.")
    assert "performance." not in tokenize("Caching improves performance.")
    assert tokenize("A test.").count("test") == 1
    # one-letter latin and empty input are noise, not tokens
    assert tokenize("a b c") == []
    assert tokenize("") == []


def test_lexical_index_matches_reposts_not_strangers() -> None:
    from radar.lexical import LexicalIndex, profile, tfidf_vectors
    docs = [
        (1, "SAP Cloud ALM Libraries: Your Solution Inventory, Connected to BTP"),
        (2, "SAP Cloud ALM Libraries: Your Solution Inventory, Connected to BTP"),
        (3, "Cooking pasta with garlic, olive oil and a little chilli"),
    ]
    vecs = tfidf_vectors(docs)
    idx = LexicalIndex(vecs)
    ages = {1: 1.0, 2: 2.0, 3: 900.0}

    repost = profile(idx, 1, vecs[1], ages)
    stranger = profile(idx, 3, vecs[3], ages)
    assert repost.max_sim > 0.9, repost          # same story twice
    assert repost.duplicate_count == 1, repost
    assert stranger.max_sim < 0.1, stranger      # unrelated article
    assert stranger.duplicate_count == 0, stranger
    # the repost is more recent than the stranger, so it is also hotter
    from radar.lexical import topic_heat
    heat_repost = topic_heat(topic_recent=repost.topic_recent,
                             similar_count=repost.similar_count,
                             newest_member_age_days=repost.newest_member_age_days)
    heat_stranger = topic_heat(topic_recent=stranger.topic_recent,
                               similar_count=stranger.similar_count,
                               newest_member_age_days=stranger.newest_member_age_days)
    assert heat_repost > heat_stranger, (heat_repost, heat_stranger)


def test_novelty_signal_composes_llm_and_corpus() -> None:
    from radar.lexical import novelty_signal
    # a repost the LLM liked: corpus says 0.4 novel, LLM says 0.8 → 0.6
    assert novelty_signal(0.8, max_sim=0.6) == 0.6
    # a story nobody else covers: corpus novelty ≈ 1.0
    assert novelty_signal(0.8, max_sim=0.0) == 0.9
    # a row the LLM never scored still gets the corpus half, not a NULL
    assert novelty_signal(None, max_sim=0.2) == 0.8
    # out-of-range inputs are clamped, never propagated
    assert novelty_signal(2.0, max_sim=-1.0) == 1.0
    assert novelty_signal(-1.0, max_sim=2.0) == 0.0
    assert 0.0 <= novelty_signal(0.5, max_sim=0.5) <= 1.0


def test_topic_heat_orders_cold_recent_and_hot() -> None:
    from radar.lexical import topic_heat
    cold = topic_heat(topic_recent=0, similar_count=0, newest_member_age_days=120)
    fresh = topic_heat(topic_recent=0, similar_count=0, newest_member_age_days=0)
    hot = topic_heat(topic_recent=12, similar_count=4, newest_member_age_days=0)
    assert 0.0 <= cold < fresh < hot <= 1.0, (cold, fresh, hot)
    assert hot > 0.9, hot
    # an unknown date is not treated as "now": only the activity terms remain,
    # so with no neighbours the score is exactly 0 (never a fabricated value)
    unknown = topic_heat(topic_recent=0, similar_count=0,
                         newest_member_age_days=None)
    assert unknown == 0.0, unknown


def test_high_df_boilerplate_is_dropped_from_vectors() -> None:
    """The classifier's summary template puts 文章 in 81% of documents and
    价值/参考/适合/内容 in 30-48%. Those terms say nothing about whether two
    articles are the same story, so they must not carry weight."""
    from radar.lexical import tfidf_vectors, MAX_DF_MIN_DOCS

    docs = [(i, f"boilerplate text token{i}") for i in range(MAX_DF_MIN_DOCS + 10)]
    vecs = tfidf_vectors(docs)
    terms = set().union(*[set(v) for v in vecs.values()])
    assert "boilerplate" not in terms and "text" not in terms
    # each document keeps its distinctive term, and then shares nothing
    assert all(len(v) == 1 for v in vecs.values()), [len(v) for v in vecs.values()]

    # on a corpus too small to tell boilerplate from signal, nothing is dropped
    small = tfidf_vectors([(i, "sap cloud") for i in range(5)])
    assert "sap" in set().union(*[set(v) for v in small.values()])


def test_rank_pass_drains_unranked_rows_first() -> None:
    """Regression guard: the UPDATE bumps updated_at, so a plain pub_date
    ordering lets one run's rows crowd the next run's never-ranked tail out of
    the LIMIT forever (that is how a post-reset corpus stays part-NULL)."""
    import inspect
    from radar import attention
    src = inspect.getsource(attention.recompute_rank_scores)
    assert "(rank_score IS NULL) DESC" in src
    # the force sweep keeps the stable order the OFFSET paging depends on
    assert "pub_date DESC, id DESC" in src
    assert attention.REFRESH_RECENT_DAYS > 0


def test_followup_rescoring_recent_rows() -> None:
    """topic_heat decays, so a value written once must not be the last word."""
    import inspect
    from radar import attention
    src = inspect.getsource(attention.run_rank_pass)
    assert "refresh_recent_days=REFRESH_RECENT_DAYS" in src
    assert "refresh_recent_days" in inspect.getsource(attention.compute_corpus_scores)


def test_heat_weights_are_normalized() -> None:
    from radar import lexical as lx
    total = lx.HEAT_W_FRESHNESS + lx.HEAT_W_TOPIC + lx.HEAT_W_SIMILAR
    assert abs(total - 1.0) < 1e-9, total
    assert abs(lx.NOVELTY_LLM_WEIGHT + lx.NOVELTY_CORPUS_WEIGHT - 1.0) < 1e-9


def test_attention_never_calls_embeddings_again() -> None:
    """Regression guard for the silent-placeholder incident: the attention
    stage must stay offline (MiniMax embeddings need a separate balance and
    the OpenAI-shaped call never worked — see radar/lexical.py)."""
    import inspect
    import radar.attention as attention
    src = inspect.getsource(attention)
    assert "openai" not in src
    assert "_embed_text" not in src and "article_embeddings" not in src
    # the corpus pass is the replacement, and it is local
    assert "lexical" in src


def test_plan_cap_2067_is_a_persisted_quota_state() -> None:
    """2026-10-11: classification died with HTTP 402 / code 2067 (Token Plan
    usage cap). The detector only knew 2056/2057/2062, so nothing was
    persisted, /api/quota said "fine", and every 30-minute timer run fired
    ~40 requests that could not succeed."""
    from radar.classifier import _detect_quota_error

    class PlanCap(Exception):
        body = {"type": "error", "http_code": "402", "error": {
            "type": "insufficient_balance_error",
            "message": "当前已达到 Token Plan 用量上限。为避免调用中断，请升级 Token Plan "
                       "套餐，或购买积分补充用量并开启积分自动消耗。 (2067)"}}

    err = _detect_quota_error(PlanCap("402"))
    assert err is not None, "2067 must be recognised, not raised as a per-row failure"
    assert err.code == "2067" and err.kind == "plan", err
    assert err.reset_at is not None

    # …and the neighbours still classify correctly
    class RateLimited(Exception):
        body = {"error": {"message": "rate limit (2062)"}}

    assert _detect_quota_error(RateLimited("x")).kind == "rate_limit"

    class Other(Exception):
        body = {"error": {"message": "some unrelated failure (2999)"}}

    assert _detect_quota_error(Other("x")) is None


def test_backfill_pages_past_unscoreable_rows() -> None:
    """A chunk whose rows include one with no scoreable text must not end the
    sweep: `scored` counts updates, the SELECT counts rows. The first version
    broke on `scored < chunk` and exited 0 having swept exactly one page."""
    import importlib.util
    import io
    import sys as _sys
    from contextlib import redirect_stdout
    from pathlib import Path as _Path

    path = _Path(__file__).resolve().parent.parent / "scripts" / "backfill_scores.py"
    spec = importlib.util.spec_from_file_location("backfill_under_test", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    class FakeAttention:
        def __init__(self, pages):
            self.pages = list(pages)
            self.calls = []

        def compute_corpus_scores(self, **kw):
            self.calls.append(kw)
            return self.pages.pop(0) if self.pages else {"scored": 0, "targets": 0}

        def recompute_rank_scores(self, **kw):
            return 0

    class FakeSchema:
        @staticmethod
        def capabilities(refresh=False):
            return {"novelty_signal", "topic_heat"}

        @staticmethod
        def ensure_score_schema(verbose=False):
            return {"added_columns": []}

    original = (mod.attention, mod.schema, mod.count_targets, _sys.argv)
    try:
        # incremental: page 1 has one unscoreable row (500 selected, 499 written),
        # page 2 is only unscoreable rows → the loop must reach page 2.
        fake = FakeAttention([
            {"scored": 499, "targets": 500, "corpus": 10},
            {"scored": 0, "targets": 1, "corpus": 10},
        ])
        mod.attention, mod.schema = fake, FakeSchema
        mod.count_targets = lambda *a, **k: 500
        _sys.argv = ["backfill_scores.py", "--chunk", "500", "--no-rank"]
        with redirect_stdout(io.StringIO()):
            assert mod.main() == 0
        assert len(fake.calls) == 2, fake.calls

        # force: 90% of each page has no text — the sweep still walks to the end
        fake = FakeAttention([
            {"scored": 50, "targets": 500, "corpus": 10},
            {"scored": 50, "targets": 500, "corpus": 10},
            {"scored": 0, "targets": 0, "corpus": 10},
        ])
        mod.attention, mod.schema = fake, FakeSchema
        mod.count_targets = lambda *a, **k: 1000
        _sys.argv = ["backfill_scores.py", "--chunk", "500", "--force", "--no-rank"]
        with redirect_stdout(io.StringIO()):
            assert mod.main() == 0
        assert [c["offset"] for c in fake.calls] == [0, 500, 1000], fake.calls
    finally:
        mod.attention, mod.schema, mod.count_targets, _sys.argv = original


def test_backfill_rejects_a_zero_chunk() -> None:
    """--chunk 0 drops both LIMIT and OFFSET; with --force the offset never
    advances and the sweep re-tokenizes the whole corpus forever."""
    import importlib.util
    import sys as _sys
    from pathlib import Path as _Path

    path = _Path(__file__).resolve().parent.parent / "scripts" / "backfill_scores.py"
    spec = importlib.util.spec_from_file_location("backfill_under_test2", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    original = _sys.argv
    try:
        _sys.argv = ["backfill_scores.py", "--chunk", "0", "--force"]
        try:
            mod.main()
            raise AssertionError("--chunk 0 must be rejected")
        except SystemExit as e:
            assert e.code not in (0, None), e.code
    finally:
        _sys.argv = original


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
            except Exception as e:  # import / runtime problems are failures too
                failures += 1
                print(f"  ERR  {name}: {type(e).__name__}: {e}")
    print(f"{'FAILED' if failures else 'PASSED'} ({failures} failure(s))")
    sys.exit(1 if failures else 0)
