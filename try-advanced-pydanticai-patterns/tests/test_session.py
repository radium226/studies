import asyncio
import json
import tempfile
from collections.abc import AsyncIterator
from typing import Any

from pydantic_ai.messages import ModelMessage, ModelResponse, TextPart, ToolCallPart, ToolReturnPart
from pydantic_ai.models.function import AgentInfo, DeltaToolCall, DeltaToolCalls, FunctionModel
from pydantic_ai.workspaces import LocalWorkspaceBackend, WorkspaceBackend

from radium226.chat.activity import Activity
from radium226.chat.agent import build_chat_agent
from radium226.chat.memory import MemoryService
from radium226.chat.session import ChatSession
from radium226.chat.settings import Settings

from .conftest import FakeEmbedder, structured_model


def _answered_tool(messages: list[ModelMessage]) -> bool:
    return any(isinstance(part, ToolReturnPart) for part in messages[-1].parts)


_REMEMBER_ARGS = {"fact": "Lives in Lyon", "category": "identity"}


def chat_model() -> FunctionModel:
    """First asks to remember a fact, then answers once the tool has returned."""

    def call(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        if _answered_tool(messages):
            return ModelResponse(parts=[TextPart(content="Noted, Lyon it is!")])
        return ModelResponse(parts=[ToolCallPart(tool_name="remember", args=_REMEMBER_ARGS)])

    async def stream(messages: list[ModelMessage], info: AgentInfo) -> AsyncIterator[str | DeltaToolCalls]:
        if _answered_tool(messages):
            for chunk in ["Noted, ", "Lyon it is!"]:
                yield chunk
        else:
            yield {0: DeltaToolCall(name="remember", json_args=json.dumps(_REMEMBER_ARGS))}

    return FunctionModel(call, stream_function=stream)


def make_session(
    sessionmaker,
    conversations,
    conversation,
    activities: list[Activity],
    settings: Settings | None = None,
    workspace: WorkspaceBackend | None = None,
) -> ChatSession:
    def memory_model(prompt: str) -> dict[str, Any]:
        if "CONVERSATION:" in prompt:  # extraction
            return {"memories": [{"kind": "fact", "content": "Prefers short answers", "category": "preference"}]}
        return {"action": "NOOP"}  # reconciliation with an already-known fact

    memory = MemoryService(
        sessionmaker,
        conversations,
        structured_model(memory_model),
        embedder=FakeEmbedder(),
        on_activity=activities.append,
    )
    settings = settings or Settings(extract_every=1)
    return ChatSession(
        agent=build_chat_agent(chat_model(), compact_tokens=settings.compact_tokens),
        conversations=conversations,
        memory=memory,
        settings=settings,
        conversation=conversation,
        on_activity=activities.append,
        # A local folder stands in for the BoxLite box: the tests don't boot VMs.
        workspace=workspace or LocalWorkspaceBackend(tempfile.mkdtemp(prefix="chat-workspace-")),
    )


async def test_turn_remembers_saves_and_extracts(sessionmaker, conversations) -> None:
    activities: list[Activity] = []
    session = make_session(sessionmaker, conversations, await conversations.create("test"), activities)
    memory = session.memory

    streamed: list[str] = []

    async def on_text(chunk: str) -> None:
        streamed.append(chunk)

    output = await session.send("I live in Lyon now, keep it short", on_text)

    assert output == "Noted, Lyon it is!"
    assert "".join(streamed) == "Noted, Lyon it is!"
    assert [(a.kind, a.text) for a in activities if a.kind not in ("usage", "info")] == [
        ("recall", "no memories yet"),
        ("tool-call", 'remember({"fact":"Lives in Lyon","category":"identity"})'),
        ("memory", "[agent] ADD · remembered #1 (identity): Lives in Lyon"),
        ("tool-result", "remember → remembered #1 (identity): Lives in Lyon"),
    ]
    assert any(a.kind == "usage" for a in activities)
    activities.clear()
    assert len(await conversations.load_context(session.conversation.id)) == 4  # prompt, tool call, return, answer

    await session.close()  # waits for the background extraction spawned by extract_every=1
    assert [a.kind for a in activities] == ["extraction", "extraction", "memory"]
    assert activities[-1].text == "[extraction] ADD · remembered #2 (preference): Prefers short answers"
    assert [m.content for m in await memory.list_active()] == ["Lives in Lyon", "Prefers short answers"]
    assert await conversations.pending_turns(session.conversation.id) == 0


async def _ignore(_: str) -> None:
    pass


async def test_idle_timeout_triggers_extraction(sessionmaker, conversations) -> None:
    activities: list[Activity] = []
    settings = Settings(extract_every=10, extract_idle_seconds=0.05)
    session = make_session(sessionmaker, conversations, await conversations.create(), activities, settings)

    await session.send("I live in Lyon now", _ignore)
    assert await conversations.pending_turns(session.conversation.id) == 1
    await asyncio.sleep(0.2)
    await session.wait_for_extractions()

    assert await conversations.pending_turns(session.conversation.id) == 0
    texts = [a.text for a in activities]
    assert "extraction in 9 turn(s) or after 0.05s idle" in texts
    assert "idle for 0.05s: extracting" in texts
    assert "[extraction] ADD · remembered #2 (preference): Prefers short answers" in texts
    await session.close()


async def test_new_turn_resets_the_idle_timer(sessionmaker, conversations) -> None:
    settings = Settings(extract_every=10, extract_idle_seconds=0.3)
    session = make_session(sessionmaker, conversations, await conversations.create(), [], settings)
    conversation_id = session.conversation.id

    await session.send("first", _ignore)
    await asyncio.sleep(0.15)
    await session.send("second", _ignore)  # re-arms the timer for another 0.3s
    await asyncio.sleep(0.2)  # 0.35s after the first turn, 0.2s after the second
    assert await conversations.pending_turns(conversation_id) == 2

    await asyncio.sleep(0.25)
    await session.wait_for_extractions()
    assert await conversations.pending_turns(conversation_id) == 0
    await session.close()
