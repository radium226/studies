"""`chat`: a terminal chatbot with a long-term memory, that can analyze its own code from a BoxLite micro-VM.

chat                      resume the most recent conversation (or start one)
chat --new [--name NAME]  start a new conversation
chat --session REF        resume a conversation by id or name
chat --plain              plain REPL instead of the two-pane TUI (also used when stdin isn't a terminal)
chat --jailer             also jail BoxLite's host-side shim (bwrap + seccomp; fails on some hosts)
chat sessions             list conversations
chat memories             list active memories
"""

import asyncio
import os
import sys
from collections.abc import AsyncGenerator, Callable, Coroutine
from contextlib import asynccontextmanager

import click

from .activity import discard
from .agent import build_chat_agent
from .box import find_project_dir, open_self_box
from .db import open_database
from .embeddings import make_embedder
from .memory import MemoryService, format_memories
from .session import ChatSession
from .settings import Settings
from .store import ConversationStore


@asynccontextmanager
async def _services(settings: Settings) -> AsyncGenerator[tuple[ConversationStore, MemoryService]]:
    engine, sessionmaker = await open_database(settings.db_path)
    try:
        conversations = ConversationStore(sessionmaker)
        memory = MemoryService(
            sessionmaker,
            conversations,
            settings.memory_model,
            embedder=make_embedder(settings.embedding_model),
            relevance_threshold=settings.relevance_threshold,
            duplicate_threshold=settings.duplicate_threshold,
            consolidate_after=settings.consolidate_after,
        )
        yield conversations, memory
    finally:
        await engine.dispose()


def _run(main: Callable[[], Coroutine[None, None, int]]) -> None:
    try:
        sys.exit(asyncio.run(main()))
    except KeyboardInterrupt:
        sys.exit(130)


@click.group(invoke_without_command=True)
@click.option("--new", "new", is_flag=True, help="Start a new conversation.")
@click.option("--session", "session_ref", metavar="REF", help="Resume a conversation by id or name.")
@click.option("--name", "name", help="Name of the new conversation (with --new).")
@click.option("--plain", "plain", is_flag=True, help="Plain REPL instead of the two-pane TUI.")
@click.option(
    "--jailer/--no-jailer",
    "jailer",
    default=False,
    show_default=True,
    help="Also jail BoxLite's host-side shim with bwrap + seccomp (fails on some hosts).",
)
@click.pass_context
def app(ctx: click.Context, new: bool, session_ref: str | None, name: str | None, plain: bool, jailer: bool) -> None:
    """A terminal chatbot with a long-term memory, that can analyze its own code from a BoxLite micro-VM."""
    os.environ.setdefault("PYDANTIC_AI_NO_BANNER", "1")
    if ctx.invoked_subcommand is not None:
        return
    if new and session_ref:
        raise click.UsageError("--new and --session are mutually exclusive.")
    _run(lambda: _chat(new=new, session_ref=session_ref, name=name, plain=plain, jailer=jailer))


async def _chat(*, new: bool, session_ref: str | None, name: str | None, plain: bool, jailer: bool) -> int:
    settings = Settings.from_env()
    if "anthropic:" in settings.chat_model + settings.memory_model and not os.environ.get("ANTHROPIC_API_KEY"):
        click.echo("ANTHROPIC_API_KEY isn't set (see mise-tasks/chat).", err=True)
        return 2
    async with _services(settings) as (conversations, memory):
        if session_ref:
            conversation = await conversations.resolve(session_ref)
            if conversation is None:
                click.echo(f"No conversation {session_ref!r}.", err=True)
                return 1
        elif new:
            conversation = await conversations.create(name)
        else:
            conversation = await conversations.latest() or await conversations.create(name)

        click.echo("Booting a BoxLite micro-VM with my own code mounted read-only…", err=True)
        async with open_self_box(find_project_dir(), jailer=jailer) as box:
            session = ChatSession(
                agent=build_chat_agent(settings.chat_model, compact_tokens=settings.compact_tokens),
                conversations=conversations,
                memory=memory,
                settings=settings,
                conversation=conversation,
                on_activity=discard,  # each UI plugs in its own sink
                workspace=box,
            )
            if plain or not (sys.stdin.isatty() and sys.stdout.isatty()):
                from .repl import run_repl

                await run_repl(session)
            else:
                from .tui import run_tui

                await run_tui(session)
            click.echo("Destroying the box…", err=True)
    return 0


@app.command()
def sessions() -> None:
    """List conversations."""

    async def main() -> int:
        async with _services(Settings.from_env()) as (conversations, _):
            for info in await conversations.list_all():
                click.echo(f"{info.label:<24} {info.turns:>4} turns   {info.updated_at}")
        return 0

    _run(main)


@app.command()
def memories() -> None:
    """List active memories."""

    async def main() -> int:
        async with _services(Settings.from_env()) as (_, memory):
            click.echo(format_memories(await memory.list_active()) or "(no memories)")
        return 0

    _run(main)
