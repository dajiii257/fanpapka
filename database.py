"""
Database initialization and connection management using aiosqlite.
"""

import os
import aiosqlite
from pathlib import Path
from dotenv import load_dotenv

load_dotenv()

DB_PATH: str = os.getenv("DB_PATH", "data/analyzer.db")
SCHEMA_PATH: Path = Path(__file__).parent / "schema.sql"


async def init_db() -> None:
    """
    Initialize the SQLite database: create the data directory if needed,
    then execute schema.sql to create all required tables.
    """
    db_path = Path(DB_PATH)
    db_path.parent.mkdir(parents=True, exist_ok=True)

    schema_sql = SCHEMA_PATH.read_text(encoding="utf-8")

    async with aiosqlite.connect(db_path) as db:
        await db.executescript(schema_sql)
        await db.commit()


async def get_db() -> aiosqlite.Connection:
    """
    Return an open aiosqlite connection to the database.

    The caller is responsible for closing the connection, or use it as
    an async context manager::

        async with await get_db() as db:
            ...
    """
    db_path = Path(DB_PATH)
    db_path.parent.mkdir(parents=True, exist_ok=True)

    conn = await aiosqlite.connect(db_path)
    conn.row_factory = aiosqlite.Row
    return conn
