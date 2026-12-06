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


INITIAL_WORK_CATEGORIES: tuple[tuple[str, str, str, int, int], ...] = (
    (
        "montaz_zapajanie",
        "Montáž / zapájanie",
        "Fyzická montáž, zapájanie rozvádzačov, elektroinštalácia a oživovanie",
        1,
        10,
    ),
    (
        "ele_projekcia",
        "Ele-projekcia",
        "Elektroprojekcia, schémy, EPLAN a projektová dokumentácia",
        1,
        20,
    ),
    (
        "it_development",
        "IT / development",
        "PLC/HMI/SCADA programovanie, skriptovanie, vývoj softvéru a IT",
        1,
        30,
    ),
    (
        "priprava",
        "Príprava / výskum",
        "Príprava projektu, zamýšľanie sa, vyhľadávanie komponentov, štúdium a R&D na internete",
        1,
        40,
    ),
    (
        "cesta_presun",
        "Cesta / presun",
        "Cestovanie a presuny autom na projekt a späť vrátane najazdených km",
        1,
        50,
    ),
)


async def seed_initial_data(conn: aiosqlite.Connection) -> None:
    """Insert initial extensible domains and core work categories idempotently."""
    now_utc = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    domain_rows = [
        (code, display_name_sk, description, is_active, sort_order, now_utc)
        for code, display_name_sk, description, is_active, sort_order in INITIAL_DOMAINS
    ]
    await conn.executemany(
        """
        INSERT OR IGNORE INTO domains (
            code, display_name_sk, description, is_active, sort_order, created_at
        ) VALUES (?, ?, ?, ?, ?, ?)
        """,
        domain_rows,
    )
    category_rows = [
        (code, display_name_sk, description, is_work, sort_order, now_utc)
        for code, display_name_sk, description, is_work, sort_order in INITIAL_WORK_CATEGORIES
    ]
    await conn.executemany(
        """
        INSERT OR IGNORE INTO work_categories (
            code, display_name_sk, description, is_work, sort_order, created_at
        ) VALUES (?, ?, ?, ?, ?, ?)
        """,
        category_rows,
    )
    await conn.commit()
