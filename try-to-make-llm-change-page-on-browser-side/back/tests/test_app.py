import time
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from pydantic_ai import ModelMessage

from radium226.page_agent import tools

from .helpers import ToolCall, page_states, post_run, run_input, run_once, scripted, serve


def shown_swirls(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The swirls the page was sent, in order, once each."""
    swirls: dict[str, dict[str, Any]] = {}
    for _, state in page_states(events):
        if swirl := state["swirl"]:
            swirls.setdefault(swirl["id"], swirl)
    return list(swirls.values())


async def test_a_tool_sends_the_new_state_to_the_front(database: Path) -> None:
    background = {"kind": "linear-gradient", "angle_deg": 180, "colors": ["#ff7e5f", "#feb47b"]}
    model = scripted(("set_background", {"background": background}), "Here's a sunset.")

    events = await run_once(model, database, run_input())

    # Only the slice the tool changed travels.
    assert [event["delta"] for event in events if event["type"] == "STATE_DELTA"] == [
        [{"op": "add", "path": "/background", "value": background}]
    ]
    [(_, state)] = page_states(events)
    assert state == {"background": background, "theme": None, "font": None, "banner": None, "swirl": None}
    assert events[-1]["type"] == "RUN_FINISHED"


async def test_the_agent_sees_the_state_the_front_sent(database: Path) -> None:
    seen_instructions: list[str | None] = []
    theme = {"mode": "dark", "accent": "#22d3ee"}

    await run_once(scripted("ok", seen_instructions=seen_instructions), database, run_input(state={"theme": theme}))

    [instructions] = seen_instructions
    assert instructions is not None
    assert '"accent": "#22d3ee"' in instructions


async def test_an_invalid_tool_call_is_retried_without_touching_the_state(database: Path) -> None:
    model = scripted(
        ("set_background", {"background": {"kind": "solid", "color": "red"}}),
        ("set_background", {"background": {"kind": "solid", "color": "#ff0000"}}),
        "Red it is.",
    )

    events = await run_once(model, database, run_input())

    assert [state["background"] for _, state in page_states(events)] == [{"kind": "solid", "color": "#ff0000"}]


async def test_reset_page_clears_every_slice(database: Path) -> None:
    model = scripted(("reset_page", {}), "Back to normal.")
    state = {"theme": {"mode": "dark", "accent": "#22d3ee"}, "font": {"family": "mono", "size_px": 14}}

    events = await run_once(model, database, run_input(state=state))

    [(_, page)] = page_states(events, state)
    assert page == {"background": None, "theme": None, "font": None, "banner": None, "swirl": None}


async def test_the_agent_sees_the_state_as_the_turn_started_after_its_own_changes(database: Path) -> None:
    seen_instructions: list[str | None] = []
    model = scripted(
        ("set_theme", {"theme": {"mode": "light", "accent": "#f43f5e"}}),
        "Done.",
        seen_instructions=seen_instructions,
    )

    await run_once(model, database, run_input(state={"theme": {"mode": "dark", "accent": "#22d3ee"}}))

    # Both requests (before and after the tool call) show the user's page, not the agent's change.
    assert len(seen_instructions) == 2
    for instructions in seen_instructions:
        assert instructions is not None
        assert '"accent": "#22d3ee"' in instructions
        assert "#f43f5e" not in instructions


async def test_the_back_keeps_the_history_so_the_front_sends_only_its_new_turn(database: Path) -> None:
    seen_messages: list[list[ModelMessage]] = []
    model = scripted("Hello! What look do you want?", "Done.", seen_messages=seen_messages)

    async with serve(model, database) as client:
        await post_run(client, run_input("Hi", message_id="message-1"))
        await post_run(client, run_input("Make it blue", message_id="message-2"))

    # The second request only carried "Make it blue": the model still got the whole conversation.
    second = seen_messages[1]
    prompts = [part.content for message in second for part in message.parts if part.part_kind == "user-prompt"]
    assert prompts == ["Hi", "Make it blue"]
    assert any(part.part_kind == "text" for message in second for part in message.parts)


async def test_the_history_survives_a_restart_of_the_back(database: Path) -> None:
    await run_once(scripted("Hello!"), database, run_input("Hi"))

    # A new app, as after `uvicorn --reload`, on the same SQLite file.
    async with serve(scripted(), database) as client:
        response = await client.get("/api/threads/thread-1/messages")

    assert response.status_code == 200
    assert [(message["role"], message["content"]) for message in response.json()] == [
        ("user", "Hi"),
        ("assistant", "Hello!"),
    ]
    assert response.json()[0]["id"] == "message-1", "The front can match the message it sent."


async def test_an_unknown_thread_is_not_found(database: Path) -> None:
    async with serve(scripted(), database) as client:
        response = await client.get("/api/threads/nope/messages")

    assert response.status_code == 404


async def test_swirl_emoji_gives_each_swirl_its_own_id(database: Path) -> None:
    model = scripted(("swirl_emoji", {"emoji": "🎉"}), ("swirl_emoji", {"emoji": "🎉"}), "Party!")

    events = await run_once(model, database, run_input("Celebrate twice"))

    swirls = shown_swirls(events)
    assert [swirl["emoji"] for swirl in swirls] == ["🎉", "🎉"]
    assert swirls[0]["id"] != swirls[1]["id"]


async def test_swirl_emoji_refuses_text(database: Path) -> None:
    model = scripted(("swirl_emoji", {"emoji": "party"}), ("swirl_emoji", {"emoji": "👨‍👩‍👧‍👦"}), "Family!")

    events = await run_once(model, database, run_input("Swirl something"))

    swirls = [swirl["emoji"] for swirl in shown_swirls(events)]
    assert swirls == ["👨‍👩‍👧‍👦"], "The text was rejected and retried; a long ZWJ emoji is fine."


async def test_swirl_emoji_takes_a_bounded_duration(database: Path) -> None:
    model = scripted(
        ("swirl_emoji", {"emoji": "🐢", "duration_ms": 60_000}),
        ("swirl_emoji", {"emoji": "🐢", "duration_ms": 8000}),
        ("swirl_emoji", {"emoji": "⚡"}),
        "Slow, then fast.",
    )

    events = await run_once(model, database, run_input("A slow swirl, then a default one"))

    swirls = shown_swirls(events)
    assert [(swirl["emoji"], swirl["duration_ms"]) for swirl in swirls] == [("🐢", 8000), ("⚡", 2400)]


async def test_swirl_emoji_lasts_until_the_front_confirms(database: Path) -> None:
    seen_results: list[str] = []
    model = scripted(("swirl_emoji", {"emoji": "🌀", "duration_ms": 500}), "Done.", seen_results=seen_results)
    async with serve(model, database) as client:
        events = await post_run(client, run_input("Swirl"))

    types = [event["type"] for event in events]
    states = page_states(events)
    shown = next(index for index, state in states if state["swirl"])
    # The swirl reached the page before the tool ended, and the changes sent with the result clear it.
    assert shown < types.index("TOOL_CALL_RESULT")
    assert states[-1][1]["swirl"] is None
    assert seen_results == ["🌀 swirled across the page for 0.5 s, and is gone."]


async def test_swirl_emoji_gives_up_when_the_front_never_confirms(
    database: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(tools, "SWIRL_GRACE", timedelta(0))
    seen_results: list[str] = []
    model = scripted(("swirl_emoji", {"emoji": "🙈", "duration_ms": 500}), "Oh well.", seen_results=seen_results)

    started = time.monotonic()
    await run_once(model, database, run_input("Swirl"), confirm_swirls=False)

    assert time.monotonic() - started >= 0.5
    assert seen_results == [
        "🙈 was sent to the page, but the page didn't confirm it played (the tab may be hidden or closed)."
    ]


async def test_an_event_nobody_waits_for_is_not_found(database: Path) -> None:
    async with serve(scripted(), database) as client:
        response = await client.post("/api/events/nope", json={})

    assert response.status_code == 404


async def test_a_tool_running_at_the_same_time_leaves_the_swirl_alone(database: Path) -> None:
    """The model calls both tools in one response, so they run concurrently: the banner must not undo the swirl."""
    calls: dict[int, ToolCall] = {
        0: ("show_banner", {"message": "Hello", "level": "info"}),
        1: ("swirl_emoji", {"emoji": "🎉", "duration_ms": 500}),
    }
    seen_results: list[str] = []
    model = scripted(calls, "Both done.", seen_results=seen_results)

    events = await run_once(model, database, run_input("A banner and a swirl"))

    states = page_states(events)
    swirl_result = next(
        index
        for index, event in enumerate(events)
        if event["type"] == "TOOL_CALL_RESULT" and "swirled" in event["content"]
    )
    shown = next(index for index, state in states if state["swirl"])
    # From the moment the swirl shows until the swirl tool ends, every state still has it: nothing removed it.
    assert all(state["swirl"] for index, state in states if shown <= index < swirl_result)
    assert states[-1][1]["banner"] is not None
    assert states[-1][1]["swirl"] is None
    assert "🎉 swirled across the page for 0.5 s, and is gone." in seen_results
