"""SQLite schema (SQLAlchemy async + aiosqlite).

- `conversations`: one row per named session, with the (possibly compacted) context sent to the model.
- `messages`: the append-only raw log of every message, never compacted.
- `memories`: cross-conversation facts. Rows are never updated in place: an UPDATE inserts a new row and points the
  old one at it (`superseded_by`); a DELETE sets `deleted_at`. `memories_fts` is an FTS5 index kept in sync by triggers;
  `embedding` holds the content's sentence embedding, for semantic search.
- `meta`: small key/value bookkeeping (e.g. when memories were last consolidated).
"""

from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sqlalchemy import ForeignKey, LargeBinary, Text, event, text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


def utcnow() -> datetime:
    return datetime.now(UTC)


class Base(DeclarativeBase):
    pass


class Conversation(Base):
    __tablename__ = "conversations"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str | None] = mapped_column(unique=True)
    created_at: Mapped[datetime] = mapped_column(default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(default=utcnow, onupdate=utcnow)
    context: Mapped[str] = mapped_column(Text, default="[]")
    """The history sent to the model, as `ModelMessagesTypeAdapter` JSON. Compaction rewrites it."""
    extracted_upto: Mapped[int] = mapped_column(default=0)
    """Id of the last raw message that fact extraction has processed."""


class Message(Base):
    __tablename__ = "messages"

    id: Mapped[int] = mapped_column(primary_key=True)
    conversation_id: Mapped[int] = mapped_column(ForeignKey("conversations.id"), index=True)
    created_at: Mapped[datetime] = mapped_column(default=utcnow)
    is_user_turn: Mapped[bool] = mapped_column(default=False)
    """True for a request carrying a user prompt: used to count turns for extraction."""
    content: Mapped[str] = mapped_column(Text)
    """One `ModelMessage`, as JSON."""


class Memory(Base):
    __tablename__ = "memories"

    id: Mapped[int] = mapped_column(primary_key=True)
    content: Mapped[str] = mapped_column(Text)
    pinned: Mapped[bool] = mapped_column(default=False)
    source: Mapped[str]
    """'agent' (remember tool), 'user' (/remember), 'extraction' or 'consolidation' (both in the background)."""
    kind: Mapped[str] = mapped_column(default="fact")
    """'fact': a durable fact, the current state of things (updates replace it). 'event': a notable event, part of
    the user's history (dated, never replaced by a fact)."""
    category: Mapped[str] = mapped_column(default="other")
    """What it's about: identity, preference, project, person or other."""
    happened_on: Mapped[str | None] = mapped_column(default=None)
    """For events: when, as YYYY-MM-DD or YYYY-MM (past or upcoming)."""
    embedding: Mapped[bytes | None] = mapped_column(LargeBinary, default=None, deferred=True)
    """float32 unit vector of `content` (see `embeddings.py`); filled lazily for rows that predate embeddings."""
    conversation_id: Mapped[int | None] = mapped_column(ForeignKey("conversations.id"))
    created_at: Mapped[datetime] = mapped_column(default=utcnow)
    last_used_at: Mapped[datetime | None] = mapped_column(default=None)
    superseded_by: Mapped[int | None] = mapped_column(ForeignKey("memories.id"), default=None)
    deleted_at: Mapped[datetime | None] = mapped_column(default=None)

    @property
    def is_active(self) -> bool:
        return self.superseded_by is None and self.deleted_at is None


class Meta(Base):
    __tablename__ = "meta"

    key: Mapped[str] = mapped_column(primary_key=True)
    value: Mapped[str]


# Columns added after the first release: `create_all` doesn't alter existing tables, so add them by hand.
_ADDED_COLUMNS = {
    "memories": {
        "category": "ALTER TABLE memories ADD COLUMN category VARCHAR NOT NULL DEFAULT 'other'",
        "embedding": "ALTER TABLE memories ADD COLUMN embedding BLOB",
        "kind": "ALTER TABLE memories ADD COLUMN kind VARCHAR NOT NULL DEFAULT 'fact'",
        "happened_on": "ALTER TABLE memories ADD COLUMN happened_on VARCHAR",
    },
}

# Data fixes, idempotent. "event" used to be a category: it's a kind now.
_DATA_MIGRATIONS = ["UPDATE memories SET kind = 'event', category = 'other' WHERE category = 'event'"]


async def _migrate(connection: AsyncConnection) -> None:
    for table, columns in _ADDED_COLUMNS.items():
        existing = {row[1] for row in await connection.execute(text(f"PRAGMA table_info({table})"))}
        for column, ddl in columns.items():
            if column not in existing:
                await connection.execute(text(ddl))
    for statement in _DATA_MIGRATIONS:
        await connection.execute(text(statement))


_FTS_DDL = [
    """
    CREATE VIRTUAL TABLE IF NOT EXISTS memories_fts USING fts5(
        content, content='memories', content_rowid='id', tokenize='unicode61 remove_diacritics 2'
    )
    """,
    """
    CREATE TRIGGER IF NOT EXISTS memories_ai AFTER INSERT ON memories BEGIN
        INSERT INTO memories_fts(rowid, content) VALUES (new.id, new.content);
    END
    """,
    """
    CREATE TRIGGER IF NOT EXISTS memories_ad AFTER DELETE ON memories BEGIN
        INSERT INTO memories_fts(memories_fts, rowid, content) VALUES ('delete', old.id, old.content);
    END
    """,
    """
    CREATE TRIGGER IF NOT EXISTS memories_au AFTER UPDATE OF content ON memories BEGIN
        INSERT INTO memories_fts(memories_fts, rowid, content) VALUES ('delete', old.id, old.content);
        INSERT INTO memories_fts(rowid, content) VALUES (new.id, new.content);
    END
    """,
]


def _set_pragmas(dbapi_connection: Any, _: Any) -> None:
    cursor = dbapi_connection.cursor()
    cursor.execute("PRAGMA journal_mode=WAL")  # background extraction writes while the REPL reads
    cursor.execute("PRAGMA foreign_keys=ON")
    cursor.close()


async def open_database(path: Path | str) -> tuple[AsyncEngine, async_sessionmaker[AsyncSession]]:
    if str(path) != ":memory:":
        Path(path).parent.mkdir(parents=True, exist_ok=True)
    engine = create_async_engine(f"sqlite+aiosqlite:///{path}", connect_args={"timeout": 30})
    event.listen(engine.sync_engine, "connect", _set_pragmas)
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
        await _migrate(connection)
        fts_query = text("SELECT 1 FROM sqlite_master WHERE name = 'memories_fts'")
        fts_existed = (await connection.execute(fts_query)).first() is not None
        for statement in _FTS_DDL:
            await connection.execute(text(statement))
        if not fts_existed:  # index the memories that predate the full-text table
            await connection.execute(text("INSERT INTO memories_fts(memories_fts) VALUES ('rebuild')"))
    return engine, async_sessionmaker(engine, expire_on_commit=False)
