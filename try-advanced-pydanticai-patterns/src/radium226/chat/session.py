"""One chat session: runs turns in the current conversation and schedules background memory extraction.

Kept apart from the UIs so it can be driven (and tested) without a terminal. Everything that happens besides the
answer's text is reported as `Activity` events to `on_activity`.
"""

import asyncio
from collections.abc import Awaitable, Callable, Coroutine
from typing import Any

from pydantic_ai import Agent, AgentRunResultEvent
from pydantic_ai.messages import (
    CompactionEndEvent,
    CompactionStartEvent,
    FunctionToolCallEvent,
    FunctionToolResultEvent,
    PartDeltaEvent,
    PartStartEvent,
    TextPart,
    TextPartDelta,
)
from pydantic_ai.usage import RunUsage
from pydantic_ai.workspaces import CommandResult, Workspace, WorkspaceBackend

from .activity import Activity, ActivityKind, ActivitySink, truncate
from .agent import Deps
from .memory import MemoryService, Selection
from .settings import Settings
from .shell import SHELL_TIMEOUT, format_shell_output
from .store import ConversationInfo, ConversationStore


class ChatSession:
    def __init__(
        self,
        *,
        agent: Agent[Deps, str],
        conversations: ConversationStore,
        memory: MemoryService,
        settings: Settings,
        conversation: ConversationInfo,
        on_activity: ActivitySink,
        workspace: WorkspaceBackend,
    ) -> None:
        self.agent = agent
        self.conversations = conversations
        self.memory = memory
        self.settings = settings
        self.conversation = conversation
        self.on_activity = on_activity
        self.workspace = workspace
        """Where the agent's coding tools and the user's `!` commands run (the BoxLite box)."""
        self.shell_outputs: list[str] = []
        """`!` commands run since the last turn, sent at the start of the next prompt."""
        self._tasks: set[asyncio.Task[None]] = set()
        self._idle_timer: asyncio.TimerHandle | None = None
        self.last_turn: Deps | None = None
        """The last turn's memories: those put in its instructions, and those the agent fetched with `recall`."""

    def _emit(self, kind: ActivityKind, text: str) -> None:
        self.on_activity(Activity(kind, text))

    def _deps(self, selection: Selection | None = None) -> Deps:
        return Deps(memory=self.memory, conversation_id=self.conversation.id, selection=selection or Selection())

    def start(self) -> None:
        """Background startup work: load the embedding model, and consolidate memories if enough changed."""
        self._spawn(self._startup())

    async def _startup(self) -> None:
        try:
            await self.memory.warm_up()
            await self.memory.consolidate()
        except Exception as error:  # never block the chat on housekeeping
            self._emit("error", f"consolidation failed: {error!r}")

    async def consolidate(self) -> int | None:
        return await self.memory.consolidate(force=True)

    @property
    def extracting(self) -> bool:
        return bool(self._tasks)

    async def run_shell(self, command: str) -> CommandResult:
        """Run a `!` command in the workspace; its output goes to the model with the next prompt."""
        self._emit("tool-call", f"! {command}")
        result = await Workspace(self.workspace).run(command, shell=True, timeout=SHELL_TIMEOUT)
        self._emit("tool-result", f"! → exit code {result.exit_code}")
        self.shell_outputs.append(format_shell_output(command, result))
        return result

    async def send(self, prompt: str, on_text: Callable[[str], Awaitable[None]]) -> str:
        """Run one turn, streaming the answer's text to `on_text`. Returns the final output."""
        self._disarm_idle_timer()  # the user is active again
        history = await self.conversations.load_context(self.conversation.id)
        # Memories are selected from what the user typed, not from the `!` outputs that go with it.
        selection = await self.memory.select_for_turn(
            prompt, relevant=self.settings.relevant_memories, recent=self.settings.recent_memories
        )
        self.last_turn = deps = self._deps(selection)
        self._emit("recall", selection.describe())
        output = ""
        full_prompt = "\n\n".join([*self.shell_outputs, prompt])
        events = self.agent.run_stream_events(full_prompt, message_history=history, deps=deps, workspace=self.workspace)
        async with events as stream:
            async for event in stream:
                if isinstance(event, PartStartEvent) and isinstance(event.part, TextPart):
                    await on_text(event.part.content)
                elif isinstance(event, PartDeltaEvent) and isinstance(event.delta, TextPartDelta):
                    await on_text(event.delta.content_delta)
                elif isinstance(event, FunctionToolCallEvent):
                    call = event.part
                    self._emit("tool-call", f"{call.tool_name}({truncate(call.args_as_json_str(), 160)})")
                elif isinstance(event, FunctionToolResultEvent):
                    content = event.content if event.content is not None else event.part.content
                    self._emit("tool-result", f"{event.part.tool_name} → {truncate(str(content))}")
                elif isinstance(event, CompactionStartEvent):
                    self._emit("compaction", "compacting the conversation…")
                elif isinstance(event, CompactionEndEvent):
                    self._emit("compaction", _describe_compaction(event))
                elif isinstance(event, AgentRunResultEvent):
                    result = event.result
                    output = result.output
                    await self.conversations.save_turn(
                        self.conversation.id, result.all_messages(), result.new_messages()
                    )
                    self.shell_outputs = []  # sent, and saved with the turn
                    self._emit("usage", _describe_usage(result.usage))
        await self._maybe_extract()
        return output

    async def compact(self) -> int:
        """Compact the current conversation's context now. Returns the number of compactions made."""
        history = await self.conversations.load_context(self.conversation.id)
        if not history:
            return 0
        self._emit("compaction", "compacting the conversation on request…")
        result = await self.agent.compact_history(history, deps=self._deps())
        if result.compactions:
            await self.conversations.replace_context(self.conversation.id, result.all_messages())
            record = result.compactions[-1]
            self._emit("compaction", f"{record.messages_before} messages → {record.messages_after}")
        else:
            self._emit("compaction", "nothing was compacted")
        return len(result.compactions)

    async def switch(self, conversation: ConversationInfo) -> None:
        """Move to another conversation, extracting what's pending in the one we leave in the background."""
        if conversation.id != self.conversation.id:
            self._disarm_idle_timer()
            self._spawn_extraction(self.conversation.id)
            self.conversation = conversation
            self.last_turn = None
            self.shell_outputs = []
            self._emit("info", f"switched to conversation {conversation.label}")

    # -- Background extraction ------------------------------------------------------------------------------------

    async def _maybe_extract(self) -> None:
        pending = await self.conversations.pending_turns(self.conversation.id)
        if pending >= self.settings.extract_every:
            self._spawn_extraction(self.conversation.id)
        elif pending > 0:
            left = self.settings.extract_every - pending
            idle = self.settings.extract_idle_seconds
            self._emit("info", f"extraction in {left} turn(s)" + (f" or after {idle:g}s idle" if idle > 0 else ""))
            self._arm_idle_timer()

    def _arm_idle_timer(self) -> None:
        """Extract the current conversation's pending turns if nothing happens for `extract_idle_seconds`."""
        self._disarm_idle_timer()
        idle = self.settings.extract_idle_seconds
        if idle > 0:
            conversation_id = self.conversation.id
            self._idle_timer = asyncio.get_running_loop().call_later(idle, self._on_idle, conversation_id)

    def _disarm_idle_timer(self) -> None:
        if self._idle_timer is not None:
            self._idle_timer.cancel()
            self._idle_timer = None

    def _on_idle(self, conversation_id: int) -> None:
        self._idle_timer = None
        self._emit("info", f"idle for {self.settings.extract_idle_seconds:g}s: extracting")
        self._spawn_extraction(conversation_id)

    def _spawn_extraction(self, conversation_id: int) -> None:
        self._spawn(self._extract(conversation_id))

    def _spawn(self, coroutine: Coroutine[Any, Any, None]) -> None:
        task = asyncio.create_task(coroutine)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _extract(self, conversation_id: int) -> None:
        try:
            await self.memory.extract(conversation_id)
        except Exception as error:  # a failed extraction must never break the chat: the turns stay pending
            self._emit("error", f"extraction of conversation #{conversation_id} failed: {error!r}")

    async def wait_for_extractions(self) -> None:
        """Wait until the background work running now (extractions, startup consolidation) is done."""
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)

    async def close(self) -> None:
        """Wait for background extraction, then extract whatever is still pending in the current conversation."""
        self._disarm_idle_timer()
        await self.wait_for_extractions()
        if await self.conversations.pending_turns(self.conversation.id) > 0:
            await self._extract(self.conversation.id)


def _describe_usage(usage: RunUsage) -> str:
    cached = f", {usage.cache_read_tokens} cached" if usage.cache_read_tokens else ""
    return (
        f"{usage.input_tokens} in{cached} / {usage.output_tokens} out tokens · "
        f"{usage.requests} request(s), {usage.tool_calls} tool call(s)"
    )


def _describe_compaction(event: CompactionEndEvent) -> str:
    record = event.record
    tokens = f" ({event.tokens_before} → {event.summary_tokens} tokens)" if event.tokens_before else ""
    return f"compacted {record.messages_before} messages → {record.messages_after}{tokens}"
