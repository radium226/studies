"""A `ConversationStore` in SQLite, through `aiosqlite`, so conversations survive a restart of the back.

Each record and entry is stored as the JSON Pydantic writes for it, next to the few columns the queries need. The
store follows `InMemoryConversationStore`: a write checks the revision, and deleting a record deletes the entries no
other record reaches.

One connection serves every request, so an `asyncio.Lock` keeps one transaction at a time: enough for one process.
"""

import asyncio
import dataclasses
import sqlite3
from collections.abc import AsyncGenerator, Sequence
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Self

import aiosqlite
from pydantic import TypeAdapter
from pydantic_ai.conversation_store import (
    ConversationConflict,
    ConversationDetails,
    ConversationEntry,
    ConversationRecord,
    ConversationStore,
)

_RECORD = TypeAdapter(ConversationRecord)
_ENTRY = TypeAdapter(ConversationEntry)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS entries (
    id        TEXT PRIMARY KEY,
    parent_id TEXT REFERENCES entries (id),
    data      TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS records (
    conversation_id TEXT PRIMARY KEY,
    revision        TEXT NOT NULL,
    scope           TEXT,
    updated_at      TEXT NOT NULL,
    data            TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS records_by_update ON records (scope, updated_at DESC);
"""

# Every entry some record's history (its head, or a branch it left) still reaches.
_REACHABLE = """
WITH RECURSIVE
    tips (id) AS (
        SELECT json_extract(data, '$.head_id') FROM records
        UNION SELECT branch.value FROM records, json_each(records.data, '$.branches') AS branch
    ),
    reachable (id) AS (
        SELECT id FROM tips WHERE id IS NOT NULL
        UNION SELECT entries.parent_id FROM entries JOIN reachable ON entries.id = reachable.id
        WHERE entries.parent_id IS NOT NULL
    )
SELECT id FROM reachable
"""

# The entries from `head_id` back to the first one, newest first, at most `limit` (-1: all) of them.
_HISTORY = """
WITH RECURSIVE history (id, parent_id, data, depth) AS (
    SELECT id, parent_id, data, 0 FROM entries WHERE id = :head_id
    UNION ALL
    SELECT entries.id, entries.parent_id, entries.data, history.depth + 1
    FROM entries JOIN history ON entries.id = history.parent_id
)
SELECT id, parent_id, data FROM history ORDER BY depth LIMIT :limit
"""


class SQLiteConversationStore(ConversationStore):
    """Conversations in one SQLite file. Open it with `SQLiteConversationStore.open(path)`."""

    def __init__(self, connection: aiosqlite.Connection) -> None:
        self._connection = connection
        self._lock = asyncio.Lock()

    @classmethod
    @asynccontextmanager
    async def open(cls, path: Path) -> AsyncGenerator[Self]:
        """The store in `path`, created with its parent directories if missing, and closed on exit."""
        path.parent.mkdir(parents=True, exist_ok=True)
        # `isolation_level=None`: no implicit transactions, the store opens its own with `BEGIN IMMEDIATE`.
        async with aiosqlite.connect(path, isolation_level=None) as connection:
            await connection.execute("PRAGMA journal_mode = WAL")
            await connection.execute("PRAGMA foreign_keys = ON")
            await connection.executescript(_SCHEMA)
            yield cls(connection)

    @asynccontextmanager
    async def _transaction(self) -> AsyncGenerator[aiosqlite.Connection]:
        async with self._lock:
            await self._connection.execute("BEGIN IMMEDIATE")
            try:
                yield self._connection
            except BaseException:
                await self._connection.execute("ROLLBACK")
                raise
            await self._connection.execute("COMMIT")

    async def _fetch_record(self, connection: aiosqlite.Connection, conversation_id: str) -> ConversationRecord | None:
        query = "SELECT data FROM records WHERE conversation_id = ?"
        async with connection.execute(query, (conversation_id,)) as cursor:
            row = await cursor.fetchone()
        return None if row is None else _RECORD.validate_json(row[0])

    # --- Reads ---------------------------------------------------------------------------------------------------

    async def read_record(self, conversation_id: str) -> ConversationRecord | None:
        async with self._lock:
            return await self._fetch_record(self._connection, conversation_id)

    async def read_records(self, *, scope: str | None = None, limit: int | None = None) -> Sequence[ConversationRecord]:
        query = "SELECT data FROM records WHERE ? IS NULL OR scope = ? ORDER BY updated_at DESC LIMIT ?"
        async with (
            self._lock,
            self._connection.execute(query, (scope, scope, -1 if limit is None else limit)) as cursor,
        ):
            rows = await cursor.fetchall()
        return [_RECORD.validate_json(data) for (data,) in rows]

    async def read_entry(self, entry_id: str) -> ConversationEntry:
        async with self._lock, self._connection.execute("SELECT data FROM entries WHERE id = ?", (entry_id,)) as cursor:
            row = await cursor.fetchone()
        if row is None:
            raise KeyError(entry_id)
        return _ENTRY.validate_json(row[0])

    async def read_history(self, head_id: str | None, *, limit: int | None = None) -> list[ConversationEntry]:
        """The whole history in one recursive query, rather than one query per entry."""
        if head_id is None:
            return []
        parameters = {"head_id": head_id, "limit": -1 if limit is None else limit}
        async with self._lock, self._connection.execute(_HISTORY, parameters) as cursor:
            rows = list(await cursor.fetchall())
        if not rows or (rows[-1][1] is not None and len(rows) != limit):
            # The chain stops at an entry that is gone: a concurrent delete released it.
            raise KeyError(rows[-1][1] if rows else head_id)
        return [_ENTRY.validate_json(data) for (_, _, data) in reversed(rows)]

    # --- Writes --------------------------------------------------------------------------------------------------

    async def write_record(
        self,
        record: ConversationRecord,
        *,
        new_entries: Sequence[ConversationEntry] = (),
        expected_revision: str | None,
    ) -> None:
        async with self._transaction() as connection:
            stored = await self._fetch_record(connection, record.conversation_id)
            if (stored.revision if stored is not None else None) != expected_revision:
                raise ConversationConflict(record.conversation_id)
            new_ids = {entry.id for entry in new_entries}
            if record.head_id is not None and record.head_id not in new_ids:
                async with connection.execute("SELECT 1 FROM entries WHERE id = ?", (record.head_id,)) as cursor:
                    if await cursor.fetchone() is None:
                        raise ConversationConflict(record.conversation_id)
            try:
                await connection.executemany(
                    "INSERT INTO entries (id, parent_id, data) VALUES (?, ?, ?)",
                    [(entry.id, entry.parent_id, _ENTRY.dump_json(entry).decode()) for entry in new_entries],
                )
            except sqlite3.IntegrityError as error:
                # A new entry continues one that a concurrent delete released.
                raise ConversationConflict(record.conversation_id) from error
            if stored is not None:
                # `update` owns the title and the metadata: a save never changes them.
                record = dataclasses.replace(record, title=stored.title, metadata=stored.metadata)
            await self._put_record(connection, record)

    async def write_details(
        self,
        conversation_id: str,
        details: ConversationDetails,
        *,
        expected_revision: str,
        expected: ConversationDetails | None = None,
    ) -> ConversationRecord:
        async with self._transaction() as connection:
            stored = await self._fetch_record(connection, conversation_id)
            if stored is None or stored.revision != expected_revision:
                raise ConversationConflict(conversation_id)
            if expected and any(getattr(stored, key) != value for key, value in expected.items()):
                raise ConversationConflict(conversation_id)
            if "title" in details:
                stored.title = details["title"]
            if "metadata" in details:
                stored.metadata = details["metadata"]
            await self._put_record(connection, stored)
            return stored

    async def delete_record(self, conversation_id: str, *, expected_revision: str) -> None:
        async with self._transaction() as connection:
            stored = await self._fetch_record(connection, conversation_id)
            if stored is None or stored.revision != expected_revision:
                raise ConversationConflict(conversation_id)
            await connection.execute("DELETE FROM records WHERE conversation_id = ?", (conversation_id,))
            # One statement: SQLite checks the `parent_id` foreign key once it has deleted them all.
            await connection.execute(f"DELETE FROM entries WHERE id NOT IN ({_REACHABLE})")

    async def _put_record(self, connection: aiosqlite.Connection, record: ConversationRecord) -> None:
        await connection.execute(
            "INSERT OR REPLACE INTO records (conversation_id, revision, scope, updated_at, data)"
            " VALUES (?, ?, ?, ?, ?)",
            (
                record.conversation_id,
                record.revision,
                record.scope,
                record.updated_at.isoformat(),
                _RECORD.dump_json(record).decode(),
            ),
        )
