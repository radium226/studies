import sqlite3
from datetime import date
from pathlib import Path
from typing import Any

from pydantic_ai.messages import ModelRequest, ModelResponse, TextPart, UserPromptPart
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from radium226.chat.activity import Activity
from radium226.chat.db import open_database
from radium226.chat.memory import MemoryService, format_memories, fts_query, parse_when, relative_when
from radium226.chat.store import ConversationStore

from .conftest import FakeEmbedder, failing_model, structured_model


def service(
    sessionmaker: async_sessionmaker[AsyncSession],
    conversations: ConversationStore,
    model: Any = None,
    activities: list[Activity] | None = None,
    **kwargs: Any,
) -> MemoryService:
    return MemoryService(
        sessionmaker,
        conversations,
        model or failing_model(),
        embedder=FakeEmbedder(),
        on_activity=activities.append if activities is not None else (lambda _: None),
        **kwargs,
    )


def test_fts_query_drops_short_and_common_words() -> None:
    assert fts_query("I moved to Lyon, I moved!") == '"moved"* OR "lyon"*'
    assert fts_query("what is the job") == '"job"*'
    assert fts_query("a b") is None


async def test_categorised_first_fact_is_added_without_the_model(sessionmaker, conversations) -> None:
    memory = service(sessionmaker, conversations)
    result = await memory.write("Lives in Paris", source="user", category="identity")
    assert result.action == "ADD"
    assert result.memory is not None and result.memory.category == "identity"
    assert [m.content for m in await memory.search("paris")] == ["Lives in Paris"]


async def test_uncategorised_fact_is_categorised_by_the_model(sessionmaker, conversations) -> None:
    def respond(prompt: str) -> dict[str, Any]:
        assert "EXISTING facts:\n(none)" in prompt
        return {"action": "ADD", "content": "Drinks tea every morning", "category": "preference"}

    memory = service(sessionmaker, conversations, structured_model(respond))
    result = await memory.write("I drink tea every morning", source="user")
    assert result.memory is not None
    assert (result.memory.content, result.memory.category) == ("Drinks tea every morning", "preference")


async def test_update_supersedes_and_keeps_pin_and_category(sessionmaker, conversations) -> None:
    memory = service(sessionmaker, conversations)
    paris = (await memory.write("Lives in Paris", source="user", category="identity", pinned=True)).memory
    assert paris is not None

    update = {"action": "UPDATE", "target_id": paris.id, "content": "Lives in Lyon (moved from Paris)"}
    memory = service(sessionmaker, conversations, structured_model(lambda _: update))
    result = await memory.write("Moved from Paris to Lyon", source="agent", category="identity")

    assert result.action == "UPDATE"
    assert result.memory is not None and result.memory.pinned and result.memory.category == "identity"
    assert [m.content for m in await memory.list_active()] == ["Lives in Lyon (moved from Paris)"]
    old = await memory.get(paris.id)
    assert old is not None and old.superseded_by == result.memory.id
    assert [m.content for m in await memory.search("paris")] == ["Lives in Lyon (moved from Paris)"]


async def test_delete_and_noop(sessionmaker, conversations) -> None:
    memory = service(sessionmaker, conversations)
    cat = (await memory.write("Has a cat named Miso", source="user", category="other")).memory
    assert cat is not None

    noop = service(sessionmaker, conversations, structured_model(lambda _: {"action": "NOOP"}))
    assert (await noop.write("Has a cat called Miso", source="extraction", category="other")).action == "NOOP"

    delete = service(sessionmaker, conversations, structured_model(lambda _: {"action": "DELETE", "target_id": cat.id}))
    assert (await delete.write("No longer has a cat", source="agent", category="other")).action == "DELETE"
    assert await memory.list_active() == []
    assert await memory.search("cat") == []


async def test_unknown_target_falls_back_to_add(sessionmaker, conversations) -> None:
    memory = service(sessionmaker, conversations)
    await memory.write("Likes coffee", source="user", category="preference")
    confused = service(sessionmaker, conversations, structured_model(lambda _: {"action": "UPDATE", "target_id": 999}))
    result = await confused.write("Likes coffee with oat milk", source="agent", category="preference")
    assert result.action == "ADD"
    assert len(await memory.list_active()) == 2


async def test_select_for_turn_finds_relevant_memories_by_meaning(sessionmaker, conversations) -> None:
    memory = service(sessionmaker, conversations)
    for content, category, pinned in [
        ("Name is Alex", "identity", True),
        ("Wants short answers", "preference", False),
        ("Works as a data engineer", "identity", False),
        ("Plays guitar", "other", False),
        ("Has a cat named Miso", "other", False),
    ]:
        await memory.write(content, source="user", category=category, pinned=pinned)

    selection = await memory.select_for_turn("what's my job?", relevant=5, recent=1)

    assert [m.content for m in selection.core] == ["Name is Alex", "Wants short answers"]  # pinned + preference
    [hit] = selection.relevant
    assert hit.memory.content == "Works as a data engineer"
    assert not hit.keyword  # no shared word: found by meaning only
    assert [m.content for m in selection.recent] == ["Has a cat named Miso"]
    assert "relevant #3 (0." in selection.describe()

    # The relevant memory was marked as used, so it now ranks as the most recent one.
    later = await memory.select_for_turn("hello", relevant=5, recent=1)
    assert [m.content for m in later.recent] == ["Works as a data engineer"]


async def test_extract_writes_categorised_facts_and_marks_messages(sessionmaker, conversations) -> None:
    conversation = await conversations.create()
    request = ModelRequest(parts=[UserPromptPart(content="I'm a data engineer and I love Rust")])
    response = ModelResponse(parts=[TextPart(content="Nice!")])
    await conversations.save_turn(conversation.id, [request, response], [request, response])

    def respond(prompt: str) -> dict[str, Any]:
        assert "User: I'm a data engineer" in prompt
        return {
            "memories": [
                {"kind": "fact", "content": "Works as a data engineer", "category": "identity", "pinned": True},
                {"kind": "fact", "content": "Loves Rust", "category": "preference"},
            ]
        }

    memory = service(sessionmaker, conversations, structured_model(respond))
    results = await memory.extract(conversation.id)

    assert [r.action for r in results] == ["ADD", "ADD"]
    assert await conversations.pending_turns(conversation.id) == 0
    active = await memory.list_active()
    assert [(m.content, m.category, m.pinned) for m in active] == [
        ("Works as a data engineer", "identity", True),
        ("Loves Rust", "preference", False),
    ]


async def test_consolidation_merges_removes_and_keeps_pinned(sessionmaker, conversations) -> None:
    memory = service(sessionmaker, conversations, duplicate_threshold=2.0)  # never similar: store all four as is
    for content, category, pinned in [
        ("Lives in Paris", "identity", False),  # 1
        ("Lives in Lyon", "identity", False),  # 2
        ("Likes stuff", "other", False),  # 3
        ("Name is Alex", "identity", True),  # 4
    ]:
        await memory.write(content, source="user", category=category, pinned=pinned)

    plan = {
        "merges": [
            {"ids": [1, 2], "content": "Lives in Lyon (moved from Paris)", "category": "identity"},
            {"ids": [2, 3], "content": "ignored: #2 is already merged", "category": "other"},
        ],
        "rewrites": [{"id": 3, "content": "Likes jazz and hiking", "category": "preference"}],
        "removals": [{"id": 4, "reason": "pinned: must be kept"}, {"id": 42, "reason": "doesn't exist"}],
    }
    activities: list[Activity] = []
    memory = service(sessionmaker, conversations, structured_model(lambda _: plan), activities, consolidate_after=10)

    assert await memory.consolidate() is None  # only 4 memories written: not needed yet
    assert await memory.consolidate(force=True) == 2

    active = {(m.content, m.category) for m in await memory.list_active()}
    assert active == {
        ("Lives in Lyon (moved from Paris)", "identity"),
        ("Likes jazz and hiking", "preference"),
        ("Name is Alex", "identity"),
    }
    texts = [a.text for a in activities if a.kind == "consolidation"]
    assert any(text.startswith("merged #1, #2 → #5") for text in texts)
    assert texts[-1] == "done: 2 change(s)"
    assert await memory.consolidate() is None  # nothing new since


async def test_old_databases_are_migrated_and_backfilled(tmp_path: Path) -> None:
    path = tmp_path / "old.db"
    with sqlite3.connect(path) as connection:  # the schema before categories and embeddings
        connection.execute(
            "CREATE TABLE memories (id INTEGER PRIMARY KEY, content TEXT NOT NULL, pinned BOOLEAN NOT NULL, "
            "source VARCHAR NOT NULL, conversation_id INTEGER, created_at DATETIME NOT NULL, last_used_at DATETIME, "
            "superseded_by INTEGER, deleted_at DATETIME)"
        )
        connection.execute(
            "INSERT INTO memories (content, pinned, source, created_at) "
            "VALUES ('Works as a data engineer', 0, 'agent', '2026-01-01 00:00:00')"
        )

    engine, sessionmaker = await open_database(path)
    try:
        memory = service(sessionmaker, ConversationStore(sessionmaker))
        [old] = await memory.list_active()
        assert old.category == "other"
        assert [m.content for m in await memory.search("my job")] == ["Works as a data engineer"]  # backfilled
    finally:
        await engine.dispose()


# -- Facts and events -------------------------------------------------------------------------------------------------


def test_event_dates_are_shown_relative_to_today() -> None:
    today = date(2026, 12, 10)
    assert relative_when("2026-12-10", today) == "today"
    assert relative_when("2026-12-11", today) == "tomorrow"
    assert relative_when("2026-12-17", today) == "in 7 days"
    assert relative_when("2026-12-07", today) == "3 days ago"
    assert relative_when("2027-06", today) == "in 6 month(s)"
    assert relative_when("2026-12", today) == "this month"
    assert parse_when("not a date") is None


async def test_an_event_is_never_folded_into_a_fact(sessionmaker, conversations) -> None:
    """The bug this split fixes: "promoted" used to UPDATE "works as a data engineer", losing the event."""
    memory = service(sessionmaker, conversations)  # failing model: no reconciliation may happen
    await memory.write("Works as a data engineer", source="user", category="identity")
    result = await memory.write(
        "Promoted from data engineer to staff engineer",
        source="extraction",
        kind="event",
        category="identity",
        happened_on="2026-12-10",
    )
    assert result.action == "ADD"  # compared with events only: there are none
    assert [(m.kind, m.content) for m in await memory.list_active()] == [
        ("fact", "Works as a data engineer"),
        ("event", "Promoted from data engineer to staff engineer"),
    ]


async def test_an_undated_event_is_dated_by_the_reconciler(sessionmaker, conversations) -> None:
    def respond(prompt: str) -> dict[str, Any]:
        assert "Today is" in prompt and "NEW event: Job interview at Datadog next Thursday" in prompt
        return {
            "action": "ADD",
            "content": "Job interview at Datadog",
            "category": "project",
            "happened_on": "2026-12-17",
        }

    memory = service(sessionmaker, conversations, structured_model(respond))
    result = await memory.write("Job interview at Datadog next Thursday", source="agent", kind="event")
    assert result.memory is not None
    assert (result.memory.kind, result.memory.happened_on) == ("event", "2026-12-17")


async def test_events_are_reconciled_with_events_and_never_deleted(sessionmaker, conversations) -> None:
    memory = service(sessionmaker, conversations)
    trip = (
        await memory.write("Trip to Japan", source="user", kind="event", category="other", happened_on="2027-04")
    ).memory
    assert trip is not None

    deleting = service(
        sessionmaker, conversations, structured_model(lambda _: {"action": "DELETE", "target_id": trip.id})
    )
    result = await deleting.write(
        "Trip to Japan with Sarah", source="agent", kind="event", category="other", happened_on="2027-04"
    )
    assert result.action == "ADD"  # a DELETE of an event is turned into an ADD: events are history
    assert len(await memory.list_active()) == 2


async def test_events_close_to_today_are_always_in_view(sessionmaker, conversations) -> None:
    memory = service(sessionmaker, conversations, duplicate_threshold=2.0)
    for content, when in [
        ("Job interview at Datadog", "2026-12-17"),  # in 7 days: timely
        ("Grandmother passed away", "2026-12-06"),  # 4 days ago: timely
        ("Graduated from university", "2019-06"),  # long ago
        ("Wedding with Camille", "2027-06-14"),  # far ahead
    ]:
        await memory.write(content, source="user", kind="event", category="person", happened_on=when)

    selection = await memory.select_for_turn("hello", relevant=5, recent=0, today=date(2026, 12, 10))

    assert [m.content for m in selection.core] == ["Grandmother passed away", "Job interview at Datadog"]
    assert "(event · person · 2026-12-17, in 7 days)" in format_memories(selection.core, today=date(2026, 12, 10))


async def test_consolidation_never_merges_across_kinds_nor_removes_events(sessionmaker, conversations) -> None:
    memory = service(sessionmaker, conversations, duplicate_threshold=2.0)
    await memory.write("Works as a staff engineer", source="user", category="identity")  # 1
    await memory.write(
        "Promoted to staff engineer", source="user", kind="event", category="identity", happened_on="2026-12-10"
    )  # 2
    plan = {
        "merges": [{"ids": [1, 2], "content": "Staff engineer since December 2026", "category": "identity"}],
        "removals": [{"id": 2, "reason": "superseded by the fact"}],
    }
    consolidating = service(sessionmaker, conversations, structured_model(lambda _: plan))
    assert await consolidating.consolidate(force=True) == 0
    assert [m.id for m in await memory.list_active()] == [1, 2]


async def test_remember_text_lets_the_extractor_split_event_and_fact(sessionmaker, conversations) -> None:
    def respond(prompt: str) -> dict[str, Any]:
        assert "Please remember this: I got promoted to staff engineer today" in prompt
        return {
            "memories": [
                {
                    "kind": "event",
                    "content": "Promoted to staff engineer",
                    "category": "identity",
                    "happened_on": "2026-12-10",
                },
                {"kind": "fact", "content": "Works as a staff engineer", "category": "identity"},
            ]
        }

    memory = service(sessionmaker, conversations, structured_model(respond))
    results = await memory.remember_text("I got promoted to staff engineer today", source="user")
    assert [(r.action, r.memory.kind if r.memory else None) for r in results] == [("ADD", "event"), ("ADD", "fact")]


async def test_event_category_of_old_databases_becomes_the_event_kind(tmp_path: Path) -> None:
    path = tmp_path / "old.db"
    engine, sessionmaker = await open_database(path)
    await engine.dispose()
    with sqlite3.connect(path) as connection:  # as written by the previous version: "event" was a category
        connection.execute(
            "INSERT INTO memories (content, pinned, source, created_at, category, kind) "
            "VALUES ('Got married', 0, 'agent', '2026-01-01 00:00:00', 'event', 'fact')"
        )
    engine, sessionmaker = await open_database(path)
    try:
        [migrated] = await service(sessionmaker, ConversationStore(sessionmaker)).list_active()
        assert (migrated.kind, migrated.category) == ("event", "other")
    finally:
        await engine.dispose()


async def test_changing_the_embedding_model_re_embeds_every_memory(sessionmaker, conversations) -> None:
    first = service(sessionmaker, conversations)
    await first.write("Has a cat named Miso", source="user", category="person")
    await first.write("Lives in Lyon", source="user", category="identity")

    same = FakeEmbedder()
    await MemoryService(sessionmaker, conversations, failing_model(), embedder=same).warm_up()
    assert "Has a cat named Miso" not in same.embedded  # same model: stored vectors are reused

    other = FakeEmbedder(name="another-model")
    memory = MemoryService(sessionmaker, conversations, failing_model(), embedder=other)
    await memory.warm_up()
    assert {"Has a cat named Miso", "Lives in Lyon"} <= set(other.embedded)
    assert [m.content for m in await memory.search("cat")] == ["Has a cat named Miso"]


async def test_memories_written_by_another_process_are_searchable(sessionmaker, conversations) -> None:
    """Regression: the vector cache was loaded once, so memories added while the app ran were invisible to search."""
    running = service(sessionmaker, conversations)
    await running.warm_up()
    other = service(sessionmaker, conversations)  # e.g. a script, or a second `chat`
    added = (
        await other.write("Rents a small flat with a balcony, no garden", source="user", category="identity")
    ).memory
    assert added is not None

    assert [m.id for m in await running.search("garden")] == [added.id]
    await other.forget(added.id)
    assert await running.search("garden") == []
