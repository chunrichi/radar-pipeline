"""Create the MySQL schema on a fresh install.

Idempotent (`CREATE TABLE IF NOT EXISTS`), so it is safe to re-run. Existing
installs keep their tables; the API's own `ensure_*_schema` startup hooks
finish any migration the table still needs.

Run from the backend/ directory (after .env is filled in):
    python scripts/init_db.py
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from sqlalchemy import text

from radar.config import settings
from radar.db import mysql_session

TABLES: dict[str, str] = {
    "articles": """
        CREATE TABLE IF NOT EXISTS articles (
            id              BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
            source          VARCHAR(32) NOT NULL COMMENT 'feed / source name',
            title           VARCHAR(512) NOT NULL,
            link            VARCHAR(1024) NOT NULL,
            link_text       VARCHAR(512) NULL,
            pub_date        DATETIME(3) NULL,
            summary         TEXT NULL,
            tags            VARCHAR(512) NULL COMMENT 'comma separated',
            created_at      DATETIME(3) NOT NULL DEFAULT CURRENT_TIMESTAMP(3),
            updated_at      DATETIME(3) NOT NULL DEFAULT CURRENT_TIMESTAMP(3)
                                    ON UPDATE CURRENT_TIMESTAMP(3),
            content         LONGTEXT NULL COMMENT 'captured original body (markdown)',
            category        VARCHAR(100) NULL,
            seq             INT NULL,
            markdown_len    INT NULL,
            content_lines   INT NULL,
            fetch_status    INT NULL COMMENT 'HTTP status of the body fetch',
            development_value DECIMAL(4,3) NULL,
            novelty         DECIMAL(4,3) NULL,
            usefulness      DECIMAL(4,3) NULL,
            recommendation  DECIMAL(4,3) NULL,
            summary_zh      TEXT NULL,
            category_options JSON NULL,
            attention_score DECIMAL(4,3) NULL,
            audience_tags   TEXT NULL,
            cluster_hint    VARCHAR(128) NULL,
            cluster_label   VARCHAR(255) NULL,
            cluster_rank    SMALLINT UNSIGNED DEFAULT 0,
            novelty_llm     DECIMAL(4,3) NULL,
            novelty_signal  DECIMAL(4,3) NULL,
            user_signal_score DECIMAL(4,3) NULL,
            rank_score      DECIMAL(6,3) NULL,
            personal_score  DECIMAL(4,3) NULL COMMENT 'personalized rank score 0-1',
            deleted_at      DATETIME(3) NULL COMMENT 'soft delete marker; NULL = live',
            delete_reason   VARCHAR(32) NULL COMMENT 'placeholder|llm_failed|body_failed|no_text|manual',
            delete_note     VARCHAR(255) NULL,
            content_summary TEXT NULL COMMENT 'LLM summary/extract of the captured body',
            content_status  VARCHAR(16) NULL COMMENT 'ok|nav_only|blocked|error',
            content_source  VARCHAR(16) NULL COMMENT 'firecrawl|http',
            content_fetched_at DATETIME(3) NULL,
            topic_heat      DECIMAL(4,3) NULL COMMENT 'lexical topic heat 0-1',
            classify_input  VARCHAR(16) NULL COMMENT 'body|teaser — what the LLM actually read',
            prompt_version  VARCHAR(32) NULL COMMENT 'hash of the classify prompt+schema',
            category_raw    VARCHAR(64) NULL COMMENT 'model label before enum snapping',
            PRIMARY KEY (id),
            UNIQUE KEY uk_source_link (source, link(255)),
            KEY idx_source_pub (source, pub_date),
            KEY idx_articles_rank (rank_score),
            KEY idx_articles_personal (personal_score),
            KEY idx_articles_cluster (cluster_hint, cluster_rank),
            KEY idx_articles_unclassified_pub (pub_date, category),
            KEY idx_articles_deleted (deleted_at)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """,
    "user_signals": """
        CREATE TABLE IF NOT EXISTS user_signals (
            id          BIGINT NOT NULL AUTO_INCREMENT,
            article_id  INT NOT NULL,
            event       VARCHAR(16) NOT NULL COMMENT 'view|open|star|dwell|skip',
            value       DECIMAL(8,2) NULL COMMENT 'dwell seconds, or 0/1 for view/star',
            session     VARCHAR(64) NULL,
            ts          DATETIME(3) NOT NULL,
            PRIMARY KEY (id),
            KEY idx_article_ts (article_id, ts),
            KEY idx_event_ts (event, ts)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    """,
    "article_embeddings": """
        CREATE TABLE IF NOT EXISTS article_embeddings (
            article_id  INT NOT NULL,
            model       VARCHAR(64) NOT NULL,
            dim         SMALLINT UNSIGNED NOT NULL,
            vector      LONGBLOB NOT NULL,
            computed_at DATETIME NOT NULL,
            UNIQUE KEY uk_article_model (article_id, model),
            KEY idx_computed (computed_at)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    """,
    "article_clusters": """
        CREATE TABLE IF NOT EXISTS article_clusters (
            id              INT NOT NULL AUTO_INCREMENT,
            cluster_key     VARCHAR(128) NOT NULL,
            label           VARCHAR(255) NOT NULL,
            member_count    INT NOT NULL DEFAULT 0,
            best_article_id BIGINT UNSIGNED NULL,
            first_seen_at   DATETIME NOT NULL,
            last_seen_at    DATETIME NOT NULL,
            PRIMARY KEY (id),
            UNIQUE KEY uk_cluster_key (cluster_key),
            KEY idx_last_seen (last_seen_at),
            KEY idx_best (best_article_id),
            CONSTRAINT fk_ac_best_article FOREIGN KEY (best_article_id)
                REFERENCES articles (id) ON DELETE SET NULL
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    """,
    "article_cluster_members": """
        CREATE TABLE IF NOT EXISTS article_cluster_members (
            cluster_id      INT NOT NULL,
            article_id      BIGINT UNSIGNED NOT NULL,
            rank_in_cluster SMALLINT UNSIGNED NOT NULL DEFAULT 1,
            PRIMARY KEY (cluster_id, article_id),
            KEY idx_article (article_id),
            KEY idx_cluster_rank (cluster_id, rank_in_cluster),
            CONSTRAINT fk_acm_article FOREIGN KEY (article_id)
                REFERENCES articles (id) ON DELETE CASCADE,
            CONSTRAINT fk_acm_cluster FOREIGN KEY (cluster_id)
                REFERENCES article_clusters (id) ON DELETE CASCADE
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    """,
    "pipeline_meta": """
        CREATE TABLE IF NOT EXISTS pipeline_meta (
            k          VARCHAR(64) NOT NULL PRIMARY KEY,
            v          VARCHAR(255) NULL,
            updated_at DATETIME(3) NULL
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    """,
}


def main() -> None:
    print(f"Target: {settings.db_host}:{settings.db_port}/{settings.db_name}")
    with mysql_session() as s:
        # FKs require articles first; dict order above is create-order.
        for name, ddl in TABLES.items():
            s.execute(text(ddl))
            print(f"  ok {name}")
    print("Done. Start the API (`python -m radar`) to run the remaining "
          "idempotent migrations.")


if __name__ == "__main__":
    main()
