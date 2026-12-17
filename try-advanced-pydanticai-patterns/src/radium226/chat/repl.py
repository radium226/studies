"""The plain REPL (`chat --plain`, or when stdin isn't a terminal): `input()` and `print()`."""

import asyncio
import sys
import threading

from .activity import Activity
from .commands import is_command, run_command
from .session import ChatSession

# Tool calls, usage and info lines are only shown in the TUI's activity pane.
_SHOWN = {"memory", "extraction", "consolidation", "compaction", "error"}
_ICONS = {"memory": "💾", "extraction": "🔎", "consolidation": "🧹", "compaction": "🗜", "error": "⚠"}


class Terminal:
    """Prints activities on their own lines; those arriving while waiting at the prompt are held until the next one."""

    def __init__(self) -> None:
        self._mid_line = False
        self._busy = False
        self._held: list[Activity] = []

    def write(self, text: str) -> None:
        if text:
            print(text, end="", flush=True)
            self._mid_line = not text.endswith("\n")

    def end_line(self) -> None:
        if self._mid_line:
            print()
        self._mid_line = False

    def activity(self, activity: Activity) -> None:
        if activity.kind not in _SHOWN:
            return
        if self._busy:
            self._print(activity)
        else:
            self._held.append(activity)

    def _print(self, activity: Activity) -> None:
        self.end_line()
        print(f"  {_ICONS.get(activity.kind, '·')} {activity.text}", file=sys.stderr, flush=True)

    def busy(self, busy: bool) -> None:
        self._busy = busy
        if busy:
            held, self._held = self._held, []
            for activity in held:
                self._print(activity)


async def _input(prompt: str) -> str:
    """`input()` on a daemon thread: unlike `asyncio.to_thread`, Ctrl-C doesn't hang waiting for it to return."""
    loop = asyncio.get_running_loop()
    future: asyncio.Future[str] = loop.create_future()

    def settle(value: str | None, error: BaseException | None) -> None:
        if future.done():
            return
        if error is not None:
            future.set_exception(error)
        else:
            future.set_result(value or "")

    def read() -> None:
        try:
            value = input(prompt)
        except BaseException as error:
            loop.call_soon_threadsafe(settle, None, error)
        else:
            loop.call_soon_threadsafe(settle, value, None)

    threading.Thread(target=read, daemon=True).start()
    return await future


async def run_repl(session: ChatSession) -> None:
    terminal = Terminal()
    session.on_activity = session.memory.on_activity = terminal.activity
    session.start()
    print(f"Conversation {session.conversation.label} · /help for commands · Ctrl-D to quit")
    try:
        await _loop(session, terminal)
    finally:
        terminal.busy(True)
        print("Saving memories…", file=sys.stderr)
        await session.close()


async def _loop(session: ChatSession, terminal: Terminal) -> None:
    while True:
        terminal.busy(True)  # flush what happened while waiting
        terminal.busy(False)
        try:
            line = (await _input("\nyou> ")).strip()
        except EOFError:
            print()
            return
        if not line:
            continue
        terminal.busy(True)
        if is_command(line):
            outcome = await run_command(session, line)
            if outcome.quit:
                return
            if outcome.text:
                print(outcome.text)
            continue
        terminal.write("bot> ")

        async def on_text(chunk: str) -> None:
            terminal.write(chunk)

        try:
            await session.send(line, on_text)
        except Exception as error:  # keep the REPL alive on API errors; the turn isn't saved
            terminal.end_line()
            print(f"error: {error}", file=sys.stderr)
        terminal.end_line()
