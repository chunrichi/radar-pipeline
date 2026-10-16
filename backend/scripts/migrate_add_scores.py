"""Add score columns to the `articles` table. Run ONCE against an existing DB.

Idempotent: skips columns that already exist.
"""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from sqlalchemy import text
from radar.db import mysql_engine
from radar.config import settings


NEW_COLUMNS = [
    ("development_value", "DECIMAL(4,3) DEFAULT NULL"),
    ("novelty",            "DECIMAL(4,3) DEFAULT NULL"),
    ("usefulness",         "DECIMAL(4,3) DEFAULT NULL"),
    ("recommendation",     "DECIMAL(4,3) DEFAULT NULL"),
]


def main():
    print(f"Target: {settings.db_host}/{settings.db_name}")
    confirm = input("Apply ALTER TABLE? (yes/no): ").strip().lower()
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
                print(f"  skip {col} (exists)")
                continue
            sql = f"ALTER TABLE {settings.db_name}.articles ADD COLUMN {col} {decl}"
            print(f"  + {sql}")
            conn.execute(text(sql))
        conn.commit()
    print("Done.")


if __name__ == "__main__":
    main()
