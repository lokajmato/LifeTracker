"""Idempotent seed data for LifeTracker SQLite database."""

from datetime import UTC, datetime

import aiosqlite

INITIAL_DOMAINS: tuple[tuple[str, str, str, int, int], ...] = (
    (
        "client_work",
        "Pracovné projekty",
        "Client-facing engineering, commissioning, programming, and onsite travel",
        1,
        10,
    ),
    (
        "personal_projects",
        "Osobné projekty",
        "Personal engineering and software projects (e.g., LifeTracker)",
        1,
        20,
    ),
)


async def seed_initial_data(conn: aiosqlite.Connection) -> None:
    """Insert initial extensible domains idempotently.

    Projects and work_categories intentionally start empty and grow organically.
    """
    now_utc = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    rows = [
        (code, display_name_sk, description, is_active, sort_order, now_utc)
        for code, display_name_sk, description, is_active, sort_order in INITIAL_DOMAINS
    ]
    await conn.executemany(
        """
        INSERT OR IGNORE INTO domains (
            code, display_name_sk, description, is_active, sort_order, created_at
        ) VALUES (?, ?, ?, ?, ?, ?)
        """,
        rows,
    )
    await conn.commit()
