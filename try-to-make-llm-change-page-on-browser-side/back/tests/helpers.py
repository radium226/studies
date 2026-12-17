import asyncio
import json
from collections.abc import AsyncGenerator, AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import httpx
import jsonpatch
import uvicorn
from pydantic_ai import ModelMessage
from pydantic_ai.models.function import AgentInfo, DeltaToolCall, DeltaToolCalls, FunctionModel

from radium226.page_agent.agent import build_agent
from radium226.page_agent.app import create_app
from radium226.page_agent.effects import PageState

type ToolCall = tuple[str, dict[str, Any]]
type Step = str | ToolCall | dict[int, ToolCall]
"""What the model answers to one request: some text, a call to a tool with its arguments, or several calls at once."""


def scripted(
    *steps: Step,
    seen_instructions: list[str | None] | None = None,
    seen_messages: list[list[ModelMessage]] | None = None,
    seen_results: list[str] | None = None,
) -> FunctionModel:
    """A streaming model that answers each request with the next step, and records what it was sent."""
    remaining = list(steps)

    async def stream(messages: list[ModelMessage], info: AgentInfo) -> AsyncIterator[str | DeltaToolCalls]:
        if seen_instructions is not None:
            seen_instructions.append(info.instructions)
        if seen_messages is not None:
            seen_messages.append(list(messages))
        if seen_results is not None and messages:
            # The tool results in the request the model is answering: the last one.
            last = messages[-1]
            seen_results.extend(str(part.content) for part in last.parts if part.part_kind == "tool-return")
        match remaining.pop(0):
            case str(text):
                yield text
            case (name, args):
                yield {0: DeltaToolCall(name=name, json_args=json.dumps(args))}
            case dict(calls):
                yield {
                    index: DeltaToolCall(name=name, json_args=json.dumps(args)) for index, (name, args) in calls.items()
                }

    return FunctionModel(stream_function=stream)


@asynccontextmanager
async def serve(model: FunctionModel, database: Path) -> AsyncGenerator[httpx.AsyncClient]:
    """A client of the app, served by uvicorn on a free port.

    A real server, not `httpx.ASGITransport`: that one returns a response once the app is done with it, and a test
    must read the stream while a tool still waits, to confirm a swirl as the front does.
    """
    app = create_app(build_agent(model), database=database)
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=0, log_level="warning"))
    serving = asyncio.create_task(server.serve())
    while not server.started:
        if serving.done():
            serving.result()  # Raises what stopped it.
        await asyncio.sleep(0.01)
    port = server.servers[0].sockets[0].getsockname()[1]
    try:
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}", timeout=30) as client:
            yield client
    finally:
        server.should_exit = True
        await serving


def run_input(
    content: str = "Make it look like a sunset",
    *,
    state: dict[str, Any] | None = None,
    thread_id: str = "thread-1",
    message_id: str = "message-1",
) -> dict[str, Any]:
    """A run that sends only its new turn, as the front does."""
    return {
        "threadId": thread_id,
        "runId": f"run-{message_id}",
        "state": state or {},
        "messages": [{"id": message_id, "role": "user", "content": content}],
    }


def page_states(
    events: list[dict[str, Any]], initial: dict[str, Any] | None = None
) -> list[tuple[int, dict[str, Any]]]:
    """The page states the front goes through, applying each state event as it does: `(event index, state)` pairs.

    `initial` is the state the run was sent, filled with the defaults as the front's zod schema does.
    """
    state = PageState.model_validate(initial or {}).model_dump(mode="json")
    states: list[tuple[int, dict[str, Any]]] = []
    for index, event in enumerate(events):
        if event["type"] == "STATE_SNAPSHOT":
            state = event["snapshot"]
        elif event["type"] == "STATE_DELTA":
            state = jsonpatch.apply_patch(state, event["delta"])
        else:
            continue
        states.append((index, state))
    return states


async def post_run(
    client: httpx.AsyncClient, body: dict[str, Any], *, confirm_swirls: bool = True
) -> list[dict[str, Any]]:
    """POST a run and return the AG-UI events of its SSE stream.

    Like the front, it confirms each new swirl it's sent, unless `confirm_swirls` is `False` (a hidden tab).
    """
    events: list[dict[str, Any]] = []
    confirmed: set[str] = set()
    async with client.stream("POST", "/api/agent", json=body, headers={"Accept": "text/event-stream"}) as response:
        assert response.status_code == 200, await response.aread()
        async for line in response.aiter_lines():
            if not line.startswith("data: "):
                continue
            events.append(json.loads(line.removeprefix("data: ")))
            states = page_states(events, body.get("state"))
            swirl = states[-1][1]["swirl"] if states and states[-1][0] == len(events) - 1 else None
            if confirm_swirls and swirl and swirl["id"] not in confirmed:
                confirmed.add(swirl["id"])
                assert (await client.post(f"/api/events/{swirl['id']}", json={"played": True})).status_code == 204
    return events


async def run_once(
    model: FunctionModel, database: Path, body: dict[str, Any], *, confirm_swirls: bool = True
) -> list[dict[str, Any]]:
    async with serve(model, database) as client:
        return await post_run(client, body, confirm_swirls=confirm_swirls)
