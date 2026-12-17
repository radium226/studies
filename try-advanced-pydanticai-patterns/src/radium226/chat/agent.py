"""The chat agent: memory tools, memory-aware instructions, compaction, and coding tools in a BoxLite micro-VM."""

from dataclasses import dataclass, field, replace
from datetime import date

from pydantic_ai import Agent, RunContext
from pydantic_ai.capabilities import CompactionThreshold, NativeCompaction
from pydantic_ai.messages import ModelResponse
from pydantic_ai.models import KnownModelName, Model, ModelRequestContext
from pydantic_ai.models.wrapper import WrapperModel
from pydantic_ai_harness.boxlite_sandbox import BoxLiteSandbox
from pydantic_ai_harness.coder import Coder
from pydantic_ai_harness.file_system import FileSystem

from .box import SELF_MOUNT_DIR
from .memory import Category, Kind, MemoryService, Selection, format_memories

_BASE_INSTRUCTIONS = f"""\
You are a helpful, concise assistant chatting with the user in a terminal.

You have a long-term memory shared across all your conversations with this user.
There are two kinds of memories:
- facts: durable facts, the current state of things (identity, preferences, projects, people, decisions);
- events: notable events in the user's life, past or upcoming, with their date (health, family, work changes,
  milestones, losses, achievements, appointments, deadlines, trips…), even when mentioned in passing.
Use `remember` for both, when the user tells you something worth keeping or asks you to remember it. Don't store
trivial details. When an event changes a fact (a promotion, a move…), remember both: the event, and the new fact.
When a fact changes, just `remember` the new one: memory links it to the old one and replaces it. Use `forget` only
when the user asks you to forget something, or a memory is plainly wrong. Bring up timely events naturally (e.g.
wish them luck before an interview, ask how it went after).
- Use `recall` when the user refers to something you might know but don't see below.
- Pin sparingly: only when the user asks, or for their name. The memories relevant to each message are found and
  shown to you anyway, so pinning is not needed for a fact to be remembered.
Memories are referenced as [#id], with their category and the date they were recorded: when two disagree, the newer
one wins, and you can say things like "last time (in March) you said…". Follow preferences without being asked.
Don't mention the memory mechanics unless asked.

You also have a workspace: an isolated BoxLite micro-VM (no network, Python but no third-party packages), with
coding tools to read, search and run things in it. YOUR OWN source code, this chat app (the `radium226.chat`
package: memory, sessions, TUI and the agent that is you), is mounted read-only at `{SELF_MOUNT_DIR}/`. When the
user asks about "you", "your code" or "this app", answer by reading it: start with `{SELF_MOUNT_DIR}/src/`,
`{SELF_MOUNT_DIR}/pyproject.toml` and `{SELF_MOUNT_DIR}/README.md`, and ignore `.venv/`, `uv.lock` and the
`.*_cache/` folders. You can't modify `{SELF_MOUNT_DIR}/`: to experiment, copy what you need elsewhere in the
workspace. Quote file paths and line numbers when you explain code. Never store code, file contents or command
output as memories. The user can run shell commands in the workspace themselves with `!command`: their output
reaches you in `<shell-output>` blocks at the start of their next message."""


@dataclass
class Deps:
    memory: MemoryService
    conversation_id: int
    selection: Selection = field(default_factory=Selection)
    """The memories chosen for this turn (see `MemoryService.select_for_turn`)."""
    recalled: set[int] = field(default_factory=set)
    """Memories the agent fetched with `recall` during this turn."""


def _instructions(ctx: RunContext[Deps]) -> str:
    selection = ctx.deps.selection
    sections = [_BASE_INSTRUCTIONS, f"Today is {date.today():%A %Y-%m-%d}."]
    if selection.core:
        sections.append(
            f"## Core memories (pinned, preferences, events close to today)\n{format_memories(selection.core)}"
        )
    if selection.relevant:
        relevant = format_memories(hit.memory for hit in selection.relevant)
        sections.append(f"## Memories relevant to the user's message\n{relevant}")
    if selection.recent:
        sections.append(f"## Recent memories (use `recall` for others)\n{format_memories(selection.recent)}")
    if not (selection.core or selection.relevant or selection.recent):
        sections.append("## Memories\n(nothing yet)")
    return "\n\n".join(sections)


class _ProjectBeforeCompacting(WrapperModel):
    """Works around `AnthropicModel.compact_messages` not projecting the history first (pydantic-ai 2.82.0).

    A normal request goes through `prepare_messages`, which turns the history's instruction windows
    (`InstructionBaselinePart`/`InstructionDeltaPart`, recorded once Coder's capabilities add their own instruction
    blocks) into what the provider can read. Native compaction sends the stored history as is, so the Anthropic
    adapter refuses it ("must be projected before calling this model"), for `/compact` and for the automatic
    compaction alike. Only the compacted prefix is projected: the compaction replaces it.
    """

    async def compact_messages(
        self, request_context: ModelRequestContext, *, instructions: str | None = None
    ) -> ModelResponse:
        messages = self.wrapped.prepare_messages(
            list(request_context.messages), request_context.model_request_parameters
        )
        return await super().compact_messages(replace(request_context, messages=messages), instructions=instructions)


def build_chat_agent(model: Model | KnownModelName | str, *, compact_tokens: int) -> Agent[Deps, str]:
    agent = Agent(
        _ProjectBeforeCompacting(model),
        deps_type=Deps,
        instructions=_instructions,
        capabilities=[
            # Past `compact_tokens`, the history is summarised with the provider's native compaction (Anthropic),
            # before the request is sent. The raw log keeps every message anyway.
            CompactionThreshold(tokens=compact_tokens),
            NativeCompaction(),
            # The coding tools run in the run's workspace: the BoxLite box the session passes to each run.
            BoxLiteSandbox(),
            # read_file, write_file, edit_file, list_files, grep, shell, delegate_task... (no project skills). No loop
            # detection: `DetectLoops` watches the stream in an anyio TaskGroup, which wraps the graph's internal
            # `_Compacted` signal into an exception group and so breaks compaction (harness 0.82.0).
            Coder(skills=False, detect_loops=False),
            # ... plus the FileSystem tools Coder doesn't expose, read-only, to navigate the tree.
            FileSystem(read_only=True, tools=["list_directory", "file_info", "find_files"]),
        ],
    )

    @agent.tool
    async def remember(
        ctx: RunContext[Deps],
        fact: str,
        category: Category,
        kind: Kind = "fact",
        date: str | None = None,
        pin: bool = False,
    ) -> str:
        """Store a fact or a notable event about the user in long-term memory.

        Args:
            fact: One standalone sentence, e.g. "Prefers French for casual chat" or "Job interview at Datadog".
            category: What it's about: identity (name, job, location…), preference (incl. how to answer), project,
                person (people in their life) or other.
            kind: "fact" (durable, current state) or "event" (a notable event, past or upcoming).
            date: For events: when, as YYYY-MM-DD (or YYYY-MM), resolved from today's date.
            pin: Only if the user asks to keep it in view, or for their name. Default False.
        """
        result = await ctx.deps.memory.write(
            fact,
            source="agent",
            kind=kind,
            category=category,
            happened_on=date,
            pinned=pin,
            conversation_id=ctx.deps.conversation_id,
        )
        return result.describe()

    @agent.tool
    async def recall(ctx: RunContext[Deps], query: str) -> str:
        """Search long-term memory (by meaning and by keywords) for memories not shown in your instructions.

        Args:
            query: What you're looking for, e.g. "sister's birthday" or "where does the user work".
        """
        memories = await ctx.deps.memory.search(query, touch=True)
        ctx.deps.recalled.update(memory.id for memory in memories)
        return format_memories(memories) or "No matching memory."

    @agent.tool
    async def forget(ctx: RunContext[Deps], memory_id: int) -> str:
        """Delete a memory that is wrong or that the user wants forgotten.

        Args:
            memory_id: The memory's id, from [#id].
        """
        memory = await ctx.deps.memory.forget(memory_id)
        if memory is None:
            return f"No active memory #{memory_id}."
        return f"Forgot #{memory.id}."

    @agent.tool
    async def pin(ctx: RunContext[Deps], memory_id: int, pinned: bool = True) -> str:
        """Pin (or unpin) a memory so it always stays in your instructions.

        Args:
            memory_id: The memory's id, from [#id].
            pinned: False to unpin.
        """
        memory = await ctx.deps.memory.set_pinned(memory_id, pinned)
        if memory is None:
            return f"No active memory #{memory_id}."
        return "Done."

    return agent
