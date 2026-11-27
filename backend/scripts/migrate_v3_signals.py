"""v3 schema migration — adds:

  - new article columns for attention / novelty / audience / cluster
  - article_embeddings table (one row per article, vector blob)
  - article_clusters table (canonical entity grouping)
  - article_cluster_members (m:n article ↔ cluster)
  - user_signals table (view/star/dwell events)

Idempotent. Run once (from the backend/ directory):

    python scripts/migrate_v3_signals.py
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from sqlalchemy import text
from radar.db import mysql_engine
from radar.config import settings


# ----- New columns on `articles` -----

NEW_COLUMNS: list[tuple[str, str]] = [
    # Attention signal: LLM-estimated "this is the kind of article readers open".
    # Independent of usefulness (a tutorial can be unreadable, a listicle can
    # be very readable).
    ("attention_score", "DECIMAL(4,3) DEFAULT NULL"),
    # LLM-suggested "who would care": a free-form label like
    # "junior backend devs", "S/4HANA FI consultants", "agent builders".
    # Stored as a JSON array string to allow multiple labels per article.
    ("audience_tags", "TEXT DEFAULT NULL"),
    # Cluster hint from the LLM — a stable key for "same thing" (SAP note id,
    # GitHub issue, product, release). Clusterer.py builds real clusters on
    # top of these hints at the table level.
    ("cluster_hint", "VARCHAR(128) DEFAULT NULL"),
    # Human-readable cluster display name (filled by clusterer.py, not by LLM).
    ("cluster_label", "VARCHAR(255) DEFAULT NULL"),
    # Which sibling in this cluster is "the best read" (rank among siblings).
    # 1 = best. 0 = not part of any cluster.
    ("cluster_rank", "SMALLINT UNSIGNED DEFAULT 0"),
    # LLM-claimed novelty (0-1). Combined with embedding-similarity novelty
    # to produce `novelty_signal` in the API response.
    ("novelty_llm", "DECIMAL(4,3) DEFAULT NULL"),
    # Embedding-based novelty: 1 - max cosine similarity vs last N days.
    # Computed by attention.py, not the LLM.
    ("novelty_signal", "DECIMAL(4,3) DEFAULT NULL"),
    # Behavior-aggregated score: events (open/star/dwell) rolled up by
    # attention.py. NULL until at least one signal exists.
    ("user_signal_score", "DECIMAL(4,3) DEFAULT NULL"),
    # Index for cluster walks and "for you" feed ordering.
    ("rank_score", "DECIMAL(6,3) DEFAULT NULL"),
]


# ----- New tables -----

NEW_TABLES: dict[str, str] = {
    "article_embeddings": """
        CREATE TABLE IF NOT EXISTS article_embeddings (
            article_id  INT PRIMARY KEY,
            model       VARCHAR(64) NOT NULL,
            dim         SMALLINT UNSIGNED NOT NULL,
            vector      LONGBLOB NOT NULL,
            computed_at DATETIME NOT NULL,
            INDEX idx_computed (computed_at)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    """,
    "article_clusters": """
        CREATE TABLE IF NOT EXISTS article_clusters (
            id              INT AUTO_INCREMENT PRIMARY KEY,
            cluster_key     VARCHAR(128) NOT NULL,
            label           VARCHAR(255) NOT NULL,
            member_count    INT NOT NULL DEFAULT 0,
            best_article_id INT DEFAULT NULL,
            first_seen_at   DATETIME NOT NULL,
            last_seen_at    DATETIME NOT NULL,
            UNIQUE KEY uk_cluster_key (cluster_key),
            INDEX idx_last_seen (last_seen_at),
            INDEX idx_best (best_article_id)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    """,
    "article_cluster_members": """
        CREATE TABLE IF NOT EXISTS article_cluster_members (
            cluster_id   INT NOT NULL,
            article_id   INT NOT NULL,
            rank_in_cluster SMALLINT UNSIGNED NOT NULL DEFAULT 1,
            PRIMARY KEY (cluster_id, article_id),
            INDEX idx_article (article_id),
            INDEX idx_cluster_rank (cluster_id, rank_in_cluster)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    """,
    "user_signals": """
        CREATE TABLE IF NOT EXISTS user_signals (
            id          BIGINT AUTO_INCREMENT PRIMARY KEY,
            article_id  INT NOT NULL,
            event       VARCHAR(16) NOT NULL,   -- view | open | star | dwell | skip
            value       DECIMAL(8,2) DEFAULT NULL,  -- dwell seconds, or 0/1 for view/star
            session     VARCHAR(64) DEFAULT NULL,
            ts          DATETIME(3) NOT NULL,
            INDEX idx_article_ts (article_id, ts),
            INDEX idx_event_ts (event, ts)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    """,
}


# ----- Indexes on `articles` -----

NEW_INDEXES: list[str] = [
    "CREATE INDEX idx_articles_rank ON articles(rank_score)",
    "CREATE INDEX idx_articles_cluster ON articles(cluster_hint, cluster_rank)",
    "CREATE INDEX idx_articles_unclassified_pub ON articles(pub_date, category)",
]


def main():
    print(f"Target: {settings.db_host}/{settings.db_name}")
    print("This migration is idempotent — re-runs are no-ops.")
    confirm = input("Apply ALTER TABLE / CREATE TABLE? (yes/no): ").strip().lower()
    if confirm != "yes":
        print("Aborted.")
        return

    with mysql_engine.connect() as conn:
        existing = {row[0] for row in conn.execute(text(
            "SELECT COLUMN_NAME FROM information_schema.COLUMNS "
            "WHERE TABLE_SCHEMA=:db AND TABLE_NAME='articles'"
        ), {"db": settings.db_name})}
        for col, decl in NEW_COLUMNS:
            if col in existing:
                print(f"  skip column articles.{col} (exists)")
                continue
            sql = f"ALTER TABLE {settings.db_name}.articles ADD COLUMN {col} {decl}"
            print(f"  + {sql}")
            conn.execute(text(sql))

        for name, ddl in NEW_TABLES.items():
            print(f"  + CREATE TABLE {name}")
            conn.execute(text(ddl))

        existing_idx = {row[0] for row in conn.execute(text(
            "SELECT INDEX_NAME FROM information_schema.STATISTICS "
            "WHERE TABLE_SCHEMA=:db AND TABLE_NAME='articles'"
        ), {"db": settings.db_name})}
        for ddl in NEW_INDEXES:
            # ddl looks like "CREATE INDEX idx_articles_rank ON articles(...)"
            idx_name = ddl.split()[2]
            if idx_name in existing_idx:
                print(f"  skip index {idx_name} (exists)")
                continue
            print(f"  + {ddl}")
            conn.execute(text(ddl))

        conn.commit()
    print("Done.")


if __name__ == "__main__":
    main()