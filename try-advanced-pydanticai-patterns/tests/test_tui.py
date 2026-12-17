from textual.widgets import Input, RichLog, Static

from radium226.chat.activity import Activity
from radium226.chat.tui import ChatApp, ChatMessage

from .test_session import make_session


async def test_two_panes_show_chat_activity_and_memories(sessionmaker, conversations) -> None:
    session = make_session(sessionmaker, conversations, await conversations.create("tui"), list[Activity]())
    app = ChatApp(session)

    async with app.run_test(size=(140, 40)) as pilot:
        prompt = app.query_one("#prompt", Input)
        prompt.value = "I live in Lyon now"
        await pilot.press("enter")
        await app.workers.wait_for_complete()
        await session.close()  # let the background extraction finish
        await app.workers.wait_for_complete()
        await pilot.pause()

        messages = list(app.query(ChatMessage))
        assert [m.border_title for m in messages] == ["you", "bot"]
        assert messages[-1].source == "Noted, Lyon it is!"

        # The log wraps at spaces: rejoin its lines to search the text.
        activity = " ".join(line.text.strip() for line in app.query_one("#activity", RichLog).lines)
        for expected in ["remember(", "ADD · remembered #1 (identity): Lives in Lyon", "extract", "remembered #2"]:
            assert expected in activity

        memories = str(app.query_one("#memory-list", Static).render())
        assert "Lives in Lyon" in memories and "Prefers short answers" in memories
        assert app.query_one("#memories").border_title == "Memories (2 · 0 in last prompt)"
        assert "✓ " in memories and "✗" not in memories.split("\n\n", 1)[1]  # both stored with a vector

        # The next turn's prompt holds both: the preference as core, the other as relevant or recent.
        prompt.value = "Where do I live?"
        await pilot.press("enter")
        await app.workers.wait_for_complete()
        await pilot.pause()
        memories = str(app.query_one("#memory-list", Static).render())
        assert app.query_one("#memories").border_title.startswith("Memories (2 · 2 in last prompt")
        assert "C    ✓" in memories


async def test_switching_conversation_redraws_history(sessionmaker, conversations) -> None:
    first = await conversations.create("first")
    session = make_session(sessionmaker, conversations, first, list[Activity]())

    async def ignore(_: str) -> None:
        pass

    await session.send("I live in Lyon now", ignore)
    second = await conversations.create("second")
    session.conversation = second
    app = ChatApp(session)

    async with app.run_test(size=(140, 40)) as pilot:
        assert list(app.query(ChatMessage)) == []
        app.query_one("#prompt", Input).value = "/switch first"
        await pilot.press("enter")
        await app.workers.wait_for_complete()
        await pilot.pause()
        roles = [m.border_title for m in app.query(ChatMessage)]
        assert roles[:2] == ["you", "bot"]
        assert app.sub_title == "conversation #1 (first)"


async def test_ctrl_q_saves_and_quits(sessionmaker, conversations) -> None:
    """Regression: the app used to hang on quit (leaving the terminal in raw mode)."""
    session = make_session(sessionmaker, conversations, await conversations.create(), list[Activity]())
    app = ChatApp(session)

    async def ignore(_: str) -> None:
        pass

    await session.send("I live in Lyon now", ignore)  # leaves a turn to extract on quit
    async with app.run_test() as pilot:
        await pilot.press("ctrl+q")
        await app.workers.wait_for_complete()
        await pilot.pause()
        assert not app.is_running
    assert await conversations.pending_turns(session.conversation.id) == 0


def test_prompt_badges_say_how_each_memory_reached_the_prompt() -> None:
    from radium226.chat.agent import Deps
    from radium226.chat.db import Memory
    from radium226.chat.memory import Hit, Selection
    from radium226.chat.tui import _prompt_badges

    core, relevant, recent = (Memory(id=i, content=f"m{i}") for i in range(1, 4))
    selection = Selection(core=[core], relevant=[Hit(relevant, 0.42, keyword=False)], recent=[recent])
    turn = Deps(memory=None, conversation_id=1, selection=selection, recalled={4, 1})  # type: ignore[arg-type]

    assert {id_: badge for id_, (badge, _) in _prompt_badges(turn).items()} == {1: "C", 2: "R.42", 3: "N", 4: "T"}
    assert _prompt_badges(None) == {}
