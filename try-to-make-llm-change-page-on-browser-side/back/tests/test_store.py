from pathlib import Path

import pytest
from pydantic_ai import ModelRequest, ModelResponse, TextPart, UserPromptPart
from pydantic_ai.conversation_store import ConversationConflict, ConversationEntry, ConversationRecord

from radium226.page_agent.store import SQLiteConversationStore


def chain(*texts: str, parent_id: str | None = None) -> list[ConversationEntry]:
    """Entries alternating a user prompt and a response, each after the one before."""
    entries: list[ConversationEntry] = []
    for index, text in enumerate(texts):
        message = (
            ModelRequest(parts=[UserPromptPart(text)]) if index % 2 == 0 else ModelResponse(parts=[TextPart(text)])
        )
        entries.append(ConversationEntry(parent_id=entries[-1].id if entries else parent_id, message=message))
    return entries


async def save(
    store: SQLiteConversationStore, conversation_id: str, entries: list[ConversationEntry]
) -> ConversationRecord:
    record = ConversationRecord(conversation_id=conversation_id, head_id=entries[-1].id)
    await store.write_record(record, new_entries=entries, expected_revision=None)
    return record


async def test_a_record_and_its_history_round_trip(database: Path) -> None:
    entries = chain("Hi", "Hello!", "Make it blue", "Done.")
    async with SQLiteConversationStore.open(database) as store:
        record = await save(store, "c", entries)

        assert await store.read_record("c") == record
        assert await store.read_history(record.head_id) == entries
        assert await store.read_history(record.head_id, limit=2) == entries[-2:]
        assert await store.read_entry(entries[1].id) == entries[1]


async def test_a_stale_revision_is_a_conflict(database: Path) -> None:
    async with SQLiteConversationStore.open(database) as store:
        record = await save(store, "c", chain("Hi"))

        with pytest.raises(ConversationConflict):
            await store.write_record(record, expected_revision="not-the-revision")
        with pytest.raises(ConversationConflict):
            await store.write_record(record, expected_revision=None)  # It exists already.


async def test_a_failed_write_leaves_nothing_behind(database: Path) -> None:
    async with SQLiteConversationStore.open(database) as store:
        await save(store, "c", chain("Hi"))
        orphans = chain("Lost")

        with pytest.raises(ConversationConflict):
            record = ConversationRecord(conversation_id="c", head_id=orphans[-1].id)
            await store.write_record(record, new_entries=orphans, expected_revision="stale")

        with pytest.raises(KeyError):
            await store.read_entry(orphans[0].id)


async def test_deleting_a_conversation_keeps_the_entries_a_fork_still_uses(database: Path) -> None:
    async with SQLiteConversationStore.open(database) as store:
        original = chain("Hi", "Hello!")
        record = await save(store, "original", original)
        # The fork shares the first entry and adds its own.
        fork = chain("Bonjour", parent_id=original[0].id)
        await save(store, "fork", fork)

        await store.delete_record("original", expected_revision=record.revision)

        assert await store.read_record("original") is None
        assert await store.read_history(fork[-1].id) == [original[0], *fork]
        with pytest.raises(KeyError):
            await store.read_entry(original[1].id)


async def test_conversations_survive_reopening_the_file(database: Path) -> None:
    entries = chain("Hi", "Hello!")
    async with SQLiteConversationStore.open(database) as store:
        await save(store, "c", entries)

    async with SQLiteConversationStore.open(database) as store:
        conversation = await store.load("c")

    assert conversation is not None
    assert conversation.messages == [entry.message for entry in entries]
