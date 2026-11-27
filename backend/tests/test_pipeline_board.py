"""Offline tests for the 管线 board shaping and degradation rules.

No MySQL, no SQLite, no HTTP server: every assertion feeds plain dict rows
through the pure functions, and the few database collectors are exercised
with monkeypatched query/count seams.

Run:

    cd backend && .venv-deepread/bin/python -m pytest tests/test_pipeline_board.py -q
"""
from __future__ import annotations

import os
import sys
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
os.environ.setdefault("DB_NAME", "unused")
os.environ.setdefault("SQLITE_PATH", "/tmp/radar-pipeline-board-test.db")
os.environ.setdefault("APP_TZ", "Asia/Shanghai")

from radar import pipeline_board as pb                         # noqa: E402


FULL_CAPS = {
    "deleted_at", "fetch_status", "content", "recommendation",
    "rank_score", "cluster_hint", "cluster_label", "cluster_rank",
}

CREATED = datetime(2026, 11, 27, 9, 0)
CREATED_ISO = "2026-11-27T09:00:00+08:00"
UPDATED = datetime(2026, 11, 27, 9, 5)


def article_row(**overrides):
    row = {
        "id": 7,
        "source": "Vibe-Coding",
        "title": "Agentic coding in production",
        "link": "https://example.com/a/7",
        "created_at": CREATED,
        "pub_date": datetime(2026, 11, 26, 21, 0),
        "updated_at": UPDATED,
        "category": "开发工具",
        "recommendation": Decimal("0.82"),
        "rank_score": Decimal("0.71"),
        "cluster_hint": "agentic-coding",
        "cluster_label": "Agentic Coding",
        "cluster_card_label": "Agentic Coding",
        "cluster_member_count": 12,
        "cluster_rank": 1,
        "has_body": 1,
        "fetch_status": 200,
    }
    row.update(overrides)
    return row


# ----- page parameters ---------------------------------------------------


@pytest.mark.parametrize("raw,expected", [
    (0, 1),
    (-9, 1),
    (1, 1),
    (30, 30),
    (80, 80),
    (81, 80),
    (10_000, 80),
    (None, 30),
    ("abc", 30),
    ("12", 12),
    (12.9, 12),
    (float("inf"), 30),
])
def test_clamp_limit(raw, expected):
    assert pb.clamp_limit(raw) == expected


@pytest.mark.parametrize("raw,expected", [
    ("all", "all"),
    ("pending", "pending"),
    ("failed", "failed"),
    (" FAILED ", "failed"),
    ("Pending", "pending"),
    (None, "all"),
    ("", "all"),
    ("nonsense", "all"),
    ("failed' OR 1=1", "all"),
])
def test_status_is_whitelisted(raw, expected):
    assert pb.normalize_status(raw) == expected


# ----- stages: fetch / classify -----------------------------------------


@pytest.mark.parametrize("code", [403, 404])
def test_fetch_hard_failure_is_failed_at_created_at(code):
    row = {"created_at": CREATED, "fetch_status": code}
    assert pb.fetch_stage(row, FULL_CAPS) == {"state": "failed", "at": CREATED_ISO}


def test_fetch_done_when_the_row_was_stored():
    row = {"created_at": CREATED, "fetch_status": 200}
    assert pb.fetch_stage(row, FULL_CAPS) == {"state": "done", "at": CREATED_ISO}


def test_fetch_skipped_without_created_at():
    assert pb.fetch_stage({}, FULL_CAPS) == {"state": "skipped", "at": None}


def test_row_may_be_an_attribute_object():
    row = SimpleNamespace(created_at=CREATED, fetch_status=200)
    assert pb.fetch_stage(row, FULL_CAPS) == {"state": "done", "at": CREATED_ISO}


def test_fetch_does_not_guess_when_fetch_status_column_is_absent():
    row = {"created_at": CREATED, "fetch_status": 403}
    assert pb.fetch_stage(row, {"deleted_at"})["state"] == "done"


@pytest.mark.parametrize("code", [403, 404])
def test_classify_skipped_when_fetch_failed(code):
    row = {"created_at": CREATED, "fetch_status": code}
    assert pb.classify_stage(row, None, FULL_CAPS, run_running=True) == {
        "state": "skipped", "value": None, "at": None, "error": None,
    }


def test_classify_pending_without_category_and_without_run():
    assert pb.classify_stage({"id": 1}, None, FULL_CAPS) == {
        "state": "pending", "value": None, "at": None, "error": None,
    }


def test_classify_done_from_category_when_no_run_touched_the_row():
    row = {"category": "开发工具", "updated_at": UPDATED}
    assert pb.classify_stage(row, None, FULL_CAPS) == {
        "state": "done",
        "value": "开发工具",
        "at": "2026-11-27T09:05:00+08:00",
        "error": None,
    }


def test_classify_run_ok_overrides_category():
    overlay = {
        "status": "ok",
        "category": "新分类",
        "error": None,
        "updated_at": "2026-11-27 10:00:00",
    }
    assert pb.classify_stage({"category": "旧分类"}, overlay, FULL_CAPS) == {
        "state": "done",
        "value": "新分类",
        "at": "2026-11-27T10:00:00+08:00",
        "error": None,
    }


def test_classify_run_error_is_failed_and_truncated_to_300_chars():
    overlay = {
        "status": "error",
        "error": "E" * 500,
        "updated_at": "2026-11-27 10:00:00",
    }
    stage = pb.classify_stage({}, overlay, FULL_CAPS)
    assert stage["state"] == "failed"
    assert stage["error"] == "E" * 300
    assert len(stage["error"]) == pb.ERROR_CHARS
    assert stage["at"] == "2026-11-27T10:00:00+08:00"


@pytest.mark.parametrize("item_status", ["pending", "retry"])
@pytest.mark.parametrize("run_running,expected", [
    (True, "running"),
    (False, "pending"),
])
def test_classify_pending_retry_follows_the_task_status(
        item_status, run_running, expected):
    overlay = {
        "status": item_status,
        "error": None,
        "updated_at": "2026-11-27 10:00:00",
    }
    stage = pb.classify_stage({}, overlay, FULL_CAPS, run_running=run_running)
    assert stage["state"] == expected
    assert stage["value"] is None
    assert stage["at"] == "2026-11-27T10:00:00+08:00"


def test_classify_accepts_a_full_article_id_overlay_map():
    full_overlay = {
        1: {"status": "error", "error": "boom",
            "updated_at": "2026-11-27 10:00:00"},
        2: {"status": "ok", "category": "其他"},
    }
    stage = pb.classify_stage({"id": 1}, full_overlay, FULL_CAPS)
    assert stage["state"] == "failed"
    assert stage["error"] == "boom"


def test_classify_overlay_skipped_stays_skipped():
    overlay = {"status": "skipped", "updated_at": "2026-11-27 10:00:00"}
    assert pb.classify_stage({}, overlay, FULL_CAPS)["state"] == "skipped"


# ----- stages: score / cluster ------------------------------------------


def test_score_done_only_when_both_columns_are_measured():
    row = {"rank_score": 0.71, "recommendation": 0.82}
    assert pb.score_stage(row, FULL_CAPS) == {"state": "done", "value": 0.82}


@pytest.mark.parametrize("overrides", [
    {"recommendation": None},
    {"rank_score": None},
    {"recommendation": 0.0},   # a real zero is still measured
    {"rank_score": 0.0},
])
def test_score_zero_is_a_measurement_but_none_is_not(overrides):
    row = {"rank_score": 0.71, "recommendation": 0.82}
    row.update(overrides)
    stage = pb.score_stage(row, FULL_CAPS)
    if None in overrides.values():
        assert stage == {"state": "pending", "value": None}
    else:
        assert stage["state"] == "done"


def test_score_columns_missing_from_schema_stay_pending():
    row = {"rank_score": 0.71, "recommendation": 0.82}
    assert pb.score_stage(row, {"cluster_hint"}) == {
        "state": "pending", "value": None,
    }


def test_cluster_done_with_label_and_members():
    row = {
        "cluster_hint": "agentic-coding",
        "cluster_label": "Agentic Coding",
        "cluster_card_label": "Agentic Coding",
        "cluster_member_count": 12,
    }
    assert pb.cluster_stage(row, FULL_CAPS) == {
        "state": "done", "value": "Agentic Coding", "members": 12,
    }


def test_cluster_falls_back_to_hint_and_null_members_when_cache_row_missing():
    stage = pb.cluster_stage({"cluster_hint": "agentic-coding"}, FULL_CAPS)
    assert stage == {
        "state": "done", "value": "agentic-coding", "members": None,
    }


def test_cluster_members_none_when_article_clusters_value_is_null():
    row = {
        "cluster_hint": "agentic-coding",
        "cluster_card_label": "Agentic Coding",
        "cluster_member_count": None,
    }
    assert pb.cluster_stage(row, FULL_CAPS)["members"] is None


def test_cluster_pending_without_hint():
    assert pb.cluster_stage({}, FULL_CAPS) == {
        "state": "pending", "value": None, "members": None,
    }


def test_cluster_pending_when_hint_column_is_absent():
    row = {"cluster_hint": "agentic-coding"}
    assert pb.cluster_stage(row, {"deleted_at"}) == {
        "state": "pending", "value": None, "members": None,
    }


# ----- item_state --------------------------------------------------------


def test_item_state_failed_beats_running_and_pending():
    assert pb.item_state({
        "fetch": {"state": "failed"},
        "classify": {"state": "running"},
        "score": {"state": "pending"},
    }) == "failed"


def test_item_state_running_beats_pending():
    assert pb.item_state({
        "fetch": {"state": "done"},
        "classify": {"state": "running"},
        "score": {"state": "pending"},
    }) == "running"


def test_item_state_pending_beats_done():
    assert pb.item_state({
        "fetch": {"state": "done"},
        "classify": {"state": "done"},
        "score": {"state": "pending"},
    }) == "pending"


def test_item_state_done_when_everything_is_done_or_skipped():
    assert pb.item_state({
        "fetch": {"state": "done"},
        "classify": {"state": "done"},
        "score": {"state": "done"},
        "cluster": {"state": "skipped"},
    }) == "done"


# ----- shape_item: the response contract --------------------------------


def test_shape_item_has_exact_keys_and_values():
    item = pb.shape_item(article_row(), None, FULL_CAPS)
    assert list(item) == [
        "id", "title", "source", "link", "created_at", "pub_date",
        "has_body", "category", "recommendation", "rank_score",
        "cluster", "stages", "item_state",
    ]
    assert list(item["cluster"]) == ["hint", "label", "members", "rank"]
    assert list(item["stages"]) == ["fetch", "classify", "score", "cluster"]
    assert item == {
        "id": 7,
        "title": "Agentic coding in production",
        "source": "Vibe-Coding",
        "link": "https://example.com/a/7",
        "created_at": CREATED_ISO,
        "pub_date": "2026-11-26T21:00:00+08:00",
        "has_body": True,
        "category": "开发工具",
        "recommendation": 0.82,
        "rank_score": 0.71,
        "cluster": {
            "hint": "agentic-coding",
            "label": "Agentic Coding",
            "members": 12,
            "rank": 1,
        },
        "stages": {
            "fetch": {"state": "done", "at": CREATED_ISO},
            "classify": {
                "state": "done",
                "value": "开发工具",
                "at": "2026-11-27T09:05:00+08:00",
                "error": None,
            },
            "score": {"state": "done", "value": 0.82},
            "cluster": {
                "state": "done", "value": "Agentic Coding", "members": 12,
            },
        },
        "item_state": "done",
    }


def test_shape_item_failed_overlay_wins_the_item_state():
    overlay = {
        "status": "error",
        "error": "boom",
        "updated_at": "2026-11-27 10:00:00",
    }
    item = pb.shape_item(article_row(), overlay, FULL_CAPS)
    assert item["stages"]["classify"]["state"] == "failed"
    assert item["stages"]["classify"]["error"] == "boom"
    assert item["item_state"] == "failed"


def test_shape_item_has_body_false_when_content_column_is_absent():
    row = {
        "id": 1,
        "created_at": CREATED,
        "fetch_status": 200,
    }
    item = pb.shape_item(row, None, {"fetch_status"})
    assert item["has_body"] is False


def test_shape_item_missing_cluster_cache_yields_null_members():
    row = {
        "id": 1,
        "cluster_hint": "agentic-coding",
        "cluster_label": None,
        "cluster_rank": None,
    }
    item = pb.shape_item(row, None, {"cluster_hint", "cluster_label"})
    assert item["cluster"] == {
        "hint": "agentic-coding",
        "label": None,
        "members": None,
        "rank": None,
    }
    assert item["stages"]["cluster"] == {
        "state": "done", "value": "agentic-coding", "members": None,
    }


# ----- run shaping / failure summary ------------------------------------


def test_failure_summary_prefers_fail_reason_rollup():
    extra = '{"fail_reasons": {"模型空响应": 1}}'
    assert pb.failure_summary(extra, "raw upstream text") == "模型空响应×1"


def test_failure_summary_joins_multiple_reasons_in_order():
    extra = {"fail_reasons": {"上游过载": 2, "模型空响应": 1}}
    assert pb.failure_summary(extra, None) == "上游过载×2、模型空响应×1"


def test_failure_summary_falls_back_to_truncated_error():
    assert pb.failure_summary(None, "E" * 500) == "E" * 300
    assert pb.failure_summary("not-json", "plain error") == "plain error"
    assert pb.failure_summary({"fail_reasons": {}}, "fallback") == "fallback"
    assert pb.failure_summary(None, "   ") is None


def test_shape_run_maps_sqlite_row_to_contract():
    task = {
        "id": 42,
        "kind": "classify",
        "source": "Vibe-Coding",
        "status": "running",
        "total": 12,
        "processed": 5,
        "failed": 2,
        "started_at": "2026-11-27 10:00:00",
        "finished_at": None,
        "error": "raw",
        "extra": '{"trigger": "manual", "fail_reasons": {"模型空响应": 1}}',
    }
    run = pb.shape_run(task)
    assert list(run) == [
        "task_id", "kind", "source", "status", "running", "total",
        "processed", "failed", "started_at", "finished_at", "failure",
    ]
    assert run == {
        "task_id": 42,
        "kind": "classify",
        "source": "Vibe-Coding",
        "status": "running",
        "running": True,
        "total": 12,
        "processed": 5,
        "failed": 2,
        "started_at": "2026-11-27T10:00:00+08:00",
        "finished_at": None,
        "failure": "模型空响应×1",
    }


def test_shape_run_not_running_after_finish():
    assert pb.shape_run({"id": 1, "status": "error", "error": "x"})["running"] is False
    assert pb.shape_run(None) is None


# ----- failed ordering / status filters --------------------------------


def test_failed_article_ids_keep_run_order_and_apply_limit():
    overlay = {
        3: {"status": "error", "updated_at": "2026-11-27 10:00:03"},
        1: {"status": "ok"},
        2: {"status": "error", "updated_at": "2026-11-27 10:00:02"},
    }
    assert pb.failed_article_ids(overlay, 10) == [3, 2]
    assert pb.failed_article_ids(overlay, 1) == [3]


def test_failed_status_without_a_run_does_not_query_mysql(monkeypatch):
    def explode(*args, **kwargs):
        raise AssertionError("no run must mean no MySQL lookup")
    monkeypatch.setattr(pb, "_query_articles", explode)
    overlay = {5: {"status": "error", "updated_at": "2026-11-27 10:00:00"}}
    assert pb._collect_items("failed", 30, FULL_CAPS, overlay, None) == []


def test_failed_status_skips_ids_missing_from_mysql(monkeypatch):
    monkeypatch.setattr(pb, "_query_articles", lambda *a, **k: [])
    overlay = {5: {"status": "error", "updated_at": "2026-11-27 10:00:00"}}
    assert pb._collect_items("failed", 30, FULL_CAPS, overlay, None) == []


def test_failed_items_follow_run_order_not_mysql_order(monkeypatch):
    rows = [
        article_row(id=2),
        article_row(id=3),
    ]
    monkeypatch.setattr(pb, "_query_articles", lambda *a, **k: rows)
    overlay = {
        3: {"status": "error", "updated_at": "2026-11-27 10:00:03"},
        2: {"status": "error", "updated_at": "2026-11-27 10:00:02"},
    }
    items = pb._collect_items("failed", 30, FULL_CAPS, overlay,
                              {"running": False})
    assert [item["id"] for item in items] == [3, 2]


def test_all_and_pending_use_the_contract_order(monkeypatch):
    captured = []

    def fake_query(caps, where, params, order, limit):
        captured.append({"where": where, "order": order, "limit": limit})
        return []

    monkeypatch.setattr(pb, "_query_articles", fake_query)
    pb._collect_items("all", 7, FULL_CAPS, {}, None)
    pb._collect_items("pending", 9, FULL_CAPS, {}, None)

    assert captured[0]["order"] == "a.created_at DESC, a.id DESC"
    assert captured[0]["limit"] == 7
    assert captured[0]["where"] == "a.deleted_at IS NULL"
    assert captured[1]["order"] == "a.created_at ASC, a.id ASC"
    assert captured[1]["limit"] == 9
    assert "a.rank_score IS NULL" in captured[1]["where"]


def test_pending_where_guards_optional_columns_and_fetch_failures():
    minimal = pb._pending_where({"deleted_at", "fetch_status"})
    assert "a.deleted_at IS NULL" in minimal
    assert "403" in minimal and "404" in minimal
    assert "rank_score" not in minimal
    assert "cluster_hint" not in minimal

    full = pb._pending_where(FULL_CAPS)
    assert "a.rank_score IS NULL" in full
    assert "a.recommendation IS NULL" in full
    assert "a.cluster_hint" in full


# ----- queue collection degradation ------------------------------------


def test_queue_missing_optional_columns_is_unknown_not_zero(monkeypatch):
    monkeypatch.setattr(pb, "_count_query", lambda sql: 4)
    queue = pb._collect_queue({"deleted_at", "fetch_status"})
    assert queue == {
        "classify": 4, "score": None, "cluster": None, "failed": 0,
    }


def test_queue_query_failure_becomes_null(monkeypatch):
    def boom(sql):
        raise RuntimeError("mysql down")
    monkeypatch.setattr(pb, "_count_query", boom)
    queue = pb._collect_queue(FULL_CAPS)
    assert queue == {
        "classify": None, "score": None, "cluster": None, "failed": 0,
    }


# ----- the assembled board payload -------------------------------------


def test_board_payload_key_order_and_param_normalization(monkeypatch):
    calls = []

    monkeypatch.setattr(pb, "_capabilities", lambda: set())
    monkeypatch.setattr(pb, "_collect_queue", lambda caps: {
        "classify": 3, "score": None, "cluster": None, "failed": 0,
    })
    monkeypatch.setattr(pb, "_collect_run", lambda: (None, {}, 0))

    def fake_items(status, limit, caps, overlay, run):
        calls.append((status, limit))
        return []

    monkeypatch.setattr(pb, "_collect_items", fake_items)

    out = pb.get_board(limit=999, status="nonsense")
    assert list(out) == ["generated_at", "queue", "run", "items"]
    assert list(out["queue"]) == ["classify", "score", "cluster", "failed"]
    assert out["queue"]["failed"] == 0
    assert out["run"] is None
    assert out["items"] == []
    assert isinstance(out["generated_at"], str)
    assert out["generated_at"].endswith("+08:00")
    assert calls == [("all", 80)]

    out = pb.get_board(limit=0, status="FAILED")
    assert calls[-1] == ("failed", 1)
    assert out["queue"]["failed"] == 0


def test_board_payload_contains_shaped_run(monkeypatch):
    task = {
        "id": 9, "kind": "classify", "source": "SAP-RSS", "status": "done",
        "total": 20, "processed": 20, "failed": 0,
        "started_at": "2026-11-27 09:00:00",
        "finished_at": "2026-11-27 09:10:00",
        "error": None, "extra": None,
    }
    monkeypatch.setattr(pb, "_capabilities", lambda: set())
    monkeypatch.setattr(pb, "_collect_queue", lambda caps: {
        "classify": 0, "score": 0, "cluster": 0, "failed": 0,
    })
    monkeypatch.setattr(pb, "_collect_run",
                        lambda: (pb.shape_run(task), {}, 2))
    monkeypatch.setattr(pb, "_collect_items", lambda *a, **k: [])

    out = pb.get_board()
    assert list(out["run"]) == [
        "task_id", "kind", "source", "status", "running", "total",
        "processed", "failed", "started_at", "finished_at", "failure",
    ]
    assert out["run"]["task_id"] == 9
    assert out["run"]["running"] is False
    assert out["run"]["failure"] is None
    assert out["queue"]["failed"] == 2


def test_board_survives_every_block_failing(monkeypatch):
    monkeypatch.setattr(pb, "_capabilities",
                        lambda: (_ for _ in ()).throw(RuntimeError("mysql down")))
    monkeypatch.setattr(pb, "_collect_queue",
                        lambda caps: (_ for _ in ()).throw(RuntimeError("queue down")))
    monkeypatch.setattr(pb, "_collect_run",
                        lambda: (_ for _ in ()).throw(RuntimeError("sqlite down")))
    monkeypatch.setattr(
        pb, "_collect_items",
        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("items down")),
    )

    out = pb.get_board(limit=30, status="pending")
    assert out["queue"] == {
        "classify": None, "score": None, "cluster": None, "failed": 0,
    }
    assert out["run"] is None
    assert out["items"] == []


def test_api_endpoint_delegates_to_the_module(monkeypatch):
    from radar import api
    seen = {}

    def fake_get_board(limit, status):
        seen.update({"limit": limit, "status": status})
        return {"ok": True}

    monkeypatch.setattr(api.pipeline_board, "get_board", fake_get_board)
    assert api.pipeline_board_state(limit=7, status="failed") == {"ok": True}
    assert seen == {"limit": 7, "status": "failed"}


def test_api_route_is_registered():
    from radar import api
    paths = {getattr(route, "path", None) for route in api.app.routes}
    assert "/api/pipeline/board" in paths
    assert api.pipeline_board is pb


# ----- the cluster card lookup (collation / missing-table guard) ---------


def test_query_articles_never_joins_article_clusters(monkeypatch):
    """Production collations differ, so a column-to-column JOIN raises 1267.

    The board fetches cards in a separate IN lookup; this test keeps a future
    edit from reintroducing the join that would blank every row on the RDS.
    """
    captured = {}

    def fake_execute(sql, params):
        captured["sql"] = sql
        return []

    monkeypatch.setattr(pb, "_execute", fake_execute)
    pb._query_articles(FULL_CAPS, "1=1", {}, "a.id DESC", 3)
    assert "article_clusters" not in captured["sql"]
    assert " JOIN " not in captured["sql"].upper()


def test_attach_cluster_cards_fills_members_and_label(monkeypatch):
    rows = [
        article_row(id=7, cluster_hint="agentic-coding"),
        article_row(id=8, cluster_hint="other-topic"),
    ]
    captured = {}

    def fake_execute(sql, params):
        captured["sql"] = sql
        captured["params"] = params
        return [{"cluster_key": "agentic-coding", "label": "Agentic Coding",
                 "member_count": 12}]

    monkeypatch.setattr(pb, "_execute", fake_execute)
    out = pb._attach_cluster_cards(rows, FULL_CAPS)
    assert out[0]["cluster_card_label"] == "Agentic Coding"
    assert out[0]["cluster_member_count"] == 12
    assert out[1]["cluster_card_label"] is None
    assert out[1]["cluster_member_count"] is None
    assert captured["params"]["hints"] == ["agentic-coding", "other-topic"]


def test_attach_cluster_cards_missing_table_leaves_members_unknown(monkeypatch):
    def boom(sql, params):
        raise RuntimeError("Table 'openclaw.article_clusters' doesn't exist")

    monkeypatch.setattr(pb, "_execute", boom)
    rows = [article_row(cluster_card_label=None, cluster_member_count=None)]
    out = pb._attach_cluster_cards(rows, FULL_CAPS)
    assert out is rows
    assert out[0]["cluster_member_count"] is None


def test_collect_items_attaches_cards_for_every_status(monkeypatch):
    called = {"count": 0}

    def fake_attach(rows, caps):
        called["count"] += 1
        return rows

    monkeypatch.setattr(pb, "_query_articles", lambda *a, **k: [article_row()])
    monkeypatch.setattr(pb, "_attach_cluster_cards", fake_attach)
    for status in ("all", "pending"):
        out = pb._collect_items(status, 1, FULL_CAPS, {}, None)
        assert len(out) == 1
        assert out[0]["cluster"]["members"] == 12
    assert called["count"] == 2


def test_collect_items_attaches_cards_for_failed_ids(monkeypatch):
    called = {"count": 0}

    def fake_attach(rows, caps):
        called["count"] += 1
        return rows

    monkeypatch.setattr(pb, "_query_articles", lambda *a, **k: [article_row()])
    monkeypatch.setattr(pb, "_attach_cluster_cards", fake_attach)
    overlay = {7: {"status": "error", "error": "boom", "updated_at": UPDATED}}
    run = {"running": False}
    out = pb._collect_items("failed", 1, FULL_CAPS, overlay, run)
    assert len(out) == 1
    assert called["count"] == 1
    assert out[0]["item_state"] == "failed"
