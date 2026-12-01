"""Async SQLAlchemy engine (SQLite, WAL) and declarative base."""

import json
import logging
from pathlib import Path

from sqlalchemy import event
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase

from core.categories import ALL_CATEGORY_KEYS

logger = logging.getLogger(__name__)


class Base(DeclarativeBase):
    """Declarative base for all ORM models."""


def _ensure_sqlite_dir(database_url: str) -> None:
    url = make_url(database_url)
    if url.get_backend_name() == "sqlite" and url.database and url.database != ":memory:":
        Path(url.database).parent.mkdir(parents=True, exist_ok=True)


def create_engine(database_url: str, echo: bool = False) -> AsyncEngine:
    _ensure_sqlite_dir(database_url)
    engine = create_async_engine(database_url, echo=echo)

    if make_url(database_url).get_backend_name() == "sqlite":

        @event.listens_for(engine.sync_engine, "connect")
        def _set_sqlite_pragmas(dbapi_connection, _record) -> None:  # noqa: ANN001
            cursor = dbapi_connection.cursor()
            cursor.execute("PRAGMA journal_mode=WAL;")
            cursor.execute("PRAGMA synchronous=NORMAL;")
            cursor.execute("PRAGMA foreign_keys=ON;")
            cursor.execute("PRAGMA busy_timeout=10000;")
            cursor.close()

    return engine


def create_session_factory(engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(engine, expire_on_commit=False)


# SQLite `PRAGMA user_version` marks one-off data migrations as applied, so they never run twice.
_USER_VERSION_FINANCE = 1


def _with_finance(raw: str | None) -> str | None:
    """Stored category selection with "finance" added next to "economy", or None if unchanged.

    "all" already covers new categories. An explicit selection that has "economy" used to receive
    finance news (markets, banks, currency) under economy, so it gets "finance" too; a selection
    without "economy" opted out of economic news and is left alone.
    """
    raw = (raw or "all").strip()
    if raw == "all":
        return None
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        parsed = [part.strip() for part in raw.split(",")]
    if not isinstance(parsed, list) or "economy" not in parsed or "finance" in parsed:
        return None
    selected = [key for key in ALL_CATEGORY_KEYS if key in parsed or key == "finance"]
    return "all" if len(selected) == len(ALL_CATEGORY_KEYS) else json.dumps(selected)


def _backfill_finance_category(connection) -> None:  # noqa: ANN001
    rows = connection.exec_driver_sql("SELECT id, categories, world_categories FROM users;").fetchall()
    updated = 0
    for user_id, categories, world_categories in rows:
        new_categories = _with_finance(categories)
        new_world = _with_finance(world_categories)
        if new_categories is None and new_world is None:
            continue
        connection.exec_driver_sql(
            "UPDATE users SET categories = ?, world_categories = ? WHERE id = ?;",
            (new_categories or categories, new_world or world_categories, user_id),
        )
        updated += 1
    if updated:
        logger.info("Enabled the finance category for %d users who follow economy", updated)


def _migrate_sqlite_schema(connection) -> None:  # noqa: ANN001
    """Lightweight schema migration for existing SQLite databases."""
    try:
        user_rows = connection.exec_driver_sql("PRAGMA table_info(users);").fetchall()
        user_cols = {row[1] for row in user_rows}
        if user_cols:
            if "tech_subcategories" not in user_cols:
                connection.exec_driver_sql("ALTER TABLE users ADD COLUMN tech_subcategories TEXT DEFAULT 'all';")
            if "is_world_active" not in user_cols:
                connection.exec_driver_sql("ALTER TABLE users ADD COLUMN is_world_active BOOLEAN DEFAULT 0;")
            if "world_categories" not in user_cols:
                connection.exec_driver_sql("ALTER TABLE users ADD COLUMN world_categories TEXT DEFAULT 'all';")
            if connection.exec_driver_sql("PRAGMA user_version;").scalar() < _USER_VERSION_FINANCE:
                _backfill_finance_category(connection)
                connection.exec_driver_sql(f"PRAGMA user_version = {_USER_VERSION_FINANCE};")

        news_rows = connection.exec_driver_sql("PRAGMA table_info(news_items);").fetchall()
        news_cols = {row[1] for row in news_rows}
        if news_cols:
            if "scope" not in news_cols:
                connection.exec_driver_sql("ALTER TABLE news_items ADD COLUMN scope TEXT DEFAULT 'ua';")
            connection.exec_driver_sql(
                "CREATE INDEX IF NOT EXISTS ix_news_items_scope_published ON news_items(scope, published_at);"
            )
            # Ensure articles from known world sources have scope='world'
            connection.exec_driver_sql(
                "UPDATE news_items SET scope = 'world' WHERE source IN "
                "('BBC World', 'The Guardian', 'DW World', 'The Verge', 'TechCrunch', 'Ars Technica', 'Wired', "
                "'CNBC Economy', 'Yahoo Finance', 'Nature News', 'Phys.org', 'BBC Culture', 'Variety') "
                "AND (scope IS NULL OR scope != 'world');"
            )
    except Exception:
        logger.exception("Schema migration check failed")


async def init_db(engine: AsyncEngine) -> None:
    """Create all tables (idempotent)."""
    from db import models  # noqa: F401  (register models on Base.metadata)

    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        if engine.url.get_backend_name() == "sqlite":
            await conn.run_sync(_migrate_sqlite_schema)
    logger.info("Database initialised")
