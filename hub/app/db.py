"""SQLite (WAL) engine, async sessions and Alembic migrations on startup."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
import logging
import time
from pathlib import Path

from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine

from app.config import get_settings

log = logging.getLogger(__name__)

_engine: AsyncEngine | None = None
_sessionmaker: async_sessionmaker[AsyncSession] | None = None


def _set_pragmas(dbapi_conn, _record) -> None:
    cur = dbapi_conn.cursor()
    cur.execute("PRAGMA journal_mode=WAL")
    cur.execute("PRAGMA synchronous=NORMAL")
    cur.execute("PRAGMA foreign_keys=ON")
    # SQLite takes one writer at a time; under a write burst (an import's dozens of downloads + the player's
    # events) a short wait turns into `database is locked` 500s on the user's API. Wait politely instead.
    cur.execute("PRAGMA busy_timeout=60000")
    cur.close()
    # SQLAlchemy starts and ends transactions itself (see _begin_immediate): without this the driver would
    # begin its own deferred transaction first.
    dbapi_conn.isolation_level = None


def _begin_immediate(conn, *_record) -> None:
    # A deferred transaction that reads first and writes later (`SELECT user` then `INSERT ... ON CONFLICT`
    # on login, a play event after a lookup) dies with `database is locked` on the spot (SQLITE_BUSY_SNAPSHOT,
    # busy_timeout is not consulted) whenever another writer committed in between. BEGIN IMMEDIATE takes the
    # write lock up front, so a busy moment waits politely (busy_timeout) instead of 500ing.
    t0 = time.monotonic()
    try:
        conn.exec_driver_sql("BEGIN IMMEDIATE")
    except Exception:
        log.warning("BEGIN IMMEDIATE failed after waiting %.1fs for the write lock", time.monotonic() - t0)
        raise
    dur = time.monotonic() - t0
    if dur > 1:
        log.warning("BEGIN IMMEDIATE waited %.1fs for the write lock (a writer holds it too long)", dur)
    conn.info["txn_started_at"] = t0
    conn.info["txn_first_stmt"] = None


def _remember_stmt(conn, _cursor, statement, *_rest) -> None:
    if conn.info.get("txn_first_stmt") is None:
        conn.info["txn_first_stmt"] = " ".join(statement.split())[:200]


def _log_slow_txn(conn) -> None:
    started = conn.info.pop("txn_started_at", None)
    if started is not None:
        dur = time.monotonic() - started
        if dur > 5:
            log.warning("slow db transaction: %.1fs, first statement: %s", dur,
                        conn.info.get("txn_first_stmt"))


def init_engine(db_path: Path | None = None) -> AsyncEngine:
    global _engine, _sessionmaker
    path = db_path or get_settings().db_path
    path.parent.mkdir(parents=True, exist_ok=True)
    _engine = create_async_engine(f"sqlite+aiosqlite:///{path.as_posix()}", connect_args={"timeout": 60})
    event.listen(_engine.sync_engine, "connect", _set_pragmas)
    event.listen(_engine.sync_engine, "begin", _begin_immediate)
    event.listen(_engine.sync_engine, "before_cursor_execute", _remember_stmt)
    event.listen(_engine.sync_engine, "commit", _log_slow_txn)
    event.listen(_engine.sync_engine, "rollback", _log_slow_txn)
    _sessionmaker = async_sessionmaker(_engine, expire_on_commit=False)
    return _engine


def engine() -> AsyncEngine:
    if _engine is None:
        init_engine()
    assert _engine is not None
    return _engine


def sessionmaker() -> async_sessionmaker[AsyncSession]:
    if _sessionmaker is None:
        init_engine()
    assert _sessionmaker is not None
    return _sessionmaker


@asynccontextmanager
async def session_scope() -> AsyncIterator[AsyncSession]:
    """Session that commits on success and rolls back on error."""
    async with sessionmaker()() as s:
        try:
            yield s
            await s.commit()
        except BaseException:
            await s.rollback()
            raise


async def get_session() -> AsyncIterator[AsyncSession]:
    """FastAPI dependency. Use with `scope="function"`: the commit then happens before the response is sent
    (with the default request scope a client could see a stale state right after a write, e.g. 401 after login),
    and long responses (SSE) don't hold a connection."""
    async with session_scope() as s:
        yield s


def run_migrations(db_path: Path | None = None) -> None:
    """alembic upgrade head (sync, called once at startup before the event loop work starts)."""
    from alembic import command
    from alembic.config import Config

    path = db_path or get_settings().db_path
    path.parent.mkdir(parents=True, exist_ok=True)
    root = Path(__file__).resolve().parent.parent
    cfg = Config(str(root / "alembic.ini"))
    cfg.set_main_option("script_location", str(root / "migrations"))
    cfg.set_main_option("sqlalchemy.url", f"sqlite:///{path.as_posix()}")
    # keep the app's JSON logging (env.py would otherwise apply alembic.ini's logging config)
    cfg.attributes["configure_logger"] = False
    command.upgrade(cfg, "head")


async def dispose() -> None:
    global _engine, _sessionmaker
    if _engine is not None:
        await _engine.dispose()
    _engine = None
    _sessionmaker = None
