"""SQLite WAL connection helper and sequential SQL migration runner."""

from datetime import UTC, datetime
from pathlib import Path

import aiosqlite

from app.db.seed import seed_initial_data

MIGRATIONS_DIR = Path(__file__).parent / "migrations"


async def _apply_pragmas(conn: aiosqlite.Connection) -> None:
    """Apply required SQLite performance and integrity pragmas."""
    await conn.execute("PRAGMA journal_mode = WAL;")
    await conn.execute("PRAGMA synchronous = NORMAL;")
    await conn.execute("PRAGMA foreign_keys = ON;")
    await conn.execute("PRAGMA busy_timeout = 5000;")


async def open_connection(db_path: str) -> aiosqlite.Connection:
    """Open an aiosqlite connection with WAL mode and foreign keys enabled."""
    if db_path != ":memory:":
        Path(db_path).expanduser().parent.mkdir(parents=True, exist_ok=True)

    conn = await aiosqlite.connect(db_path)
    conn.row_factory = aiosqlite.Row
    await _apply_pragmas(conn)
    return conn


async def run_migrations(conn: aiosqlite.Connection) -> list[str]:
    """Apply any pending *.sql migrations in alphabetical order and return applied versions."""
    await conn.execute(
        """
        CREATE TABLE IF NOT EXISTS schema_migrations (
            version     TEXT PRIMARY KEY,
            applied_at  TEXT NOT NULL
        );
        """
    )
    await conn.commit()

    async with conn.execute("SELECT version FROM schema_migrations") as cursor:
        applied_versions = {row["version"] for row in await cursor.fetchall()}

    newly_applied: list[str] = []
    for sql_file in sorted(MIGRATIONS_DIR.glob("*.sql")):
        version = sql_file.stem
        if version in applied_versions:
            continue

        sql_text = sql_file.read_text(encoding="utf-8")
        await conn.executescript(sql_text)
        await _apply_pragmas(conn)

        applied_at = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        await conn.execute(
            "INSERT INTO schema_migrations (version, applied_at) VALUES (?, ?)",
            (version, applied_at),
        )
        await conn.commit()
        newly_applied.append(version)

    return newly_applied


async def init_db(db_path: str) -> aiosqlite.Connection:
    """Open SQLite connection, run pending migrations, seed initial data, and return connection."""
    conn = await open_connection(db_path)
    await run_migrations(conn)
    await seed_initial_data(conn)
    return conn
