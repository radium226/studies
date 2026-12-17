"""Slash commands, shared by the TUI and the plain REPL: they return text and let the UI display it."""

from dataclasses import dataclass

from .activity import Activity
from .memory import format_memories
from .session import ChatSession
from .shell import SHELL_PREFIX


def is_command(line: str) -> bool:
    """Whether a line is a `/command` or a `!command` rather than a message for the agent."""
    return line.startswith(("/", SHELL_PREFIX))


HELP = """\
/new [name]      start a new conversation        /sessions        list conversations
/switch <ref>    switch conversation (id/name)   /memories        list memories
/remember <fact> store a memory                  /forget <id>     forget a memory
/pin <id>        pin a memory                    /unpin <id>      unpin a memory
/compact         compact this conversation now   /consolidate     tidy up all memories now
!<command>       run a shell command in the box; its output goes with your next message
/quit            exit"""


@dataclass(frozen=True)
class Outcome:
    text: str = ""
    quit: bool = False
    switched: bool = False
    """The session moved to another conversation: the UI should redraw the chat."""


async def run_command(session: ChatSession, line: str) -> Outcome:
    try:
        return await _run_command(session, line)
    except Exception as error:  # a failing command (an API error while compacting…) must never break the chat
        session.on_activity(Activity("error", f"{line.split(' ')[0]} failed: {error!r}"))
        return Outcome(f"error: {error}")


async def _run_command(session: ChatSession, line: str) -> Outcome:
    if line.startswith(SHELL_PREFIX):
        return await _run_shell(session, line.removeprefix(SHELL_PREFIX).strip())
    name, _, arg = line.partition(" ")
    arg = arg.strip()
    memory, conversations = session.memory, session.conversations
    match name:
        case "/quit" | "/exit":
            return Outcome(quit=True)
        case "/help":
            return Outcome(HELP)
        case "/new":
            await session.switch(await conversations.create(arg or None))
            return Outcome(f"Started conversation {session.conversation.label}.", switched=True)
        case "/sessions":
            lines = [
                f"{'*' if info.id == session.conversation.id else ' '} {info.label:<24} {info.turns:>4} turns   "
                f"{info.updated_at}"
                for info in await conversations.list_all()
            ]
            return Outcome("\n".join(lines))
        case "/switch" if arg:
            target = await conversations.resolve(arg)
            if target is None:
                return Outcome(f"No conversation {arg!r}.")
            await session.switch(target)
            return Outcome(f"Switched to {target.label}.", switched=True)
        case "/memories":
            return Outcome(format_memories(await memory.list_active()) or "(no memories)")
        case "/remember" if arg:
            results = await memory.remember_text(arg, source="user", conversation_id=session.conversation.id)
            return Outcome("\n".join(result.describe() for result in results))
        case "/forget" | "/pin" | "/unpin" if arg.removeprefix("#").isdigit():
            memory_id = int(arg.removeprefix("#"))
            found = (
                await memory.forget(memory_id)
                if name == "/forget"
                else await memory.set_pinned(memory_id, name == "/pin")
            )
            return Outcome(f"{name[1:]} #{memory_id}: {found.content}" if found else f"No active memory #{memory_id}.")
        case "/consolidate":
            changes = await session.consolidate()
            return Outcome(f"Consolidation made {changes or 0} change(s): see the activity log.")
        case "/compact":
            count = await session.compact()
            return Outcome("Compacted." if count else "Nothing to compact.")
        case _:
            return Outcome(f"Unknown command or missing argument: {line}\n{HELP}")


async def _run_shell(session: ChatSession, command: str) -> Outcome:
    if not command:
        return Outcome(f"Usage: {SHELL_PREFIX}<command>")
    result = await session.run_shell(command)
    output = "\n".join(part for part in (result.stdout.rstrip(), result.stderr.rstrip()) if part)
    return Outcome(f"$ {command}\n{output}\n[exit code {result.exit_code}, sent with your next message]".strip())
