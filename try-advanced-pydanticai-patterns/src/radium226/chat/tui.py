"""The two-pane TUI (Textual): the chat on the left; memories and live activity on the right."""

from datetime import date
from typing import ClassVar

from pydantic_ai.messages import CompactionPart, ModelMessage, TextPart, UserPromptPart
from rich.text import Text
from textual import on, work
from textual.app import App, ComposeResult
from textual.binding import Binding, BindingType
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.widgets import Footer, Header, Input, Markdown, RichLog, Static

from .activity import Activity
from .agent import Deps
from .commands import is_command, run_command
from .db import Memory
from .memory import is_timely, relative_when
from .session import ChatSession
from .shell import split_shell_output

_STYLES = {
    "recall": "yellow",
    "consolidation": "bright_magenta",
    "tool-call": "cyan",
    "tool-result": "dim cyan",
    "memory": "green",
    "extraction": "magenta",
    "compaction": "blue",
    "usage": "dim",
    "info": "dim",
    "error": "bold red",
}
_LABELS = {
    "recall": "recall",
    "consolidation": "tidy",
    "tool-call": "tool",
    "tool-result": "  ↳",
    "memory": "memory",
    "extraction": "extract",
    "compaction": "compact",
    "usage": "usage",
    "info": "info",
    "error": "error",
}


_CATEGORY_STYLES = {
    "identity": "cyan",
    "preference": "yellow",
    "project": "green",
    "person": "magenta",
    "event": "blue",
}


_LEGEND = Text.assemble(
    ("in last prompt: ", "dim"),
    ("C", "bold green"),
    (" core  ", "dim"),
    ("R", "bold yellow"),
    (" relevant (score)  ", "dim"),
    ("N", "bold cyan"),
    (" recent  ", "dim"),
    ("T", "bold magenta"),
    (" recall tool\n", "dim"),
    ("vector in db: ", "dim"),
    ("✓", "green"),
    (" yes  ", "dim"),
    ("✗", "bold red"),
    (" no (keyword search only)\n\n", "dim"),
)


def _prompt_badges(turn: Deps | None) -> dict[int, tuple[str, str]]:
    """How each memory reached the last turn's prompt, as a short badge and its style."""
    if turn is None:
        return {}
    badges: dict[int, tuple[str, str]] = {}
    for memory in turn.selection.recent:
        badges[memory.id] = ("N", "bold cyan")
    for hit in turn.selection.relevant:
        badges[hit.memory.id] = (f"R{hit.similarity:.2f}".replace("0.", "."), "bold yellow")
    for memory in turn.selection.core:
        badges[memory.id] = ("C", "bold green")
    for memory_id in turn.recalled:
        if memory_id not in badges:
            badges[memory_id] = ("T", "bold magenta")
    return badges


class ChatMessage(Markdown):
    """One message in the chat pane; `role` is user, bot or system."""

    def __init__(self, role: str, text: str = "") -> None:
        super().__init__(text, classes=f"message {role}")
        self.border_title = {"user": "you", "bot": "bot"}.get(role)


class ChatApp(App[None]):
    TITLE = "chat"
    CSS = """
    #panes { height: 1fr; }
    #left { width: 3fr; }
    #right { width: 2fr; }
    #chat { height: 1fr; padding: 0 1; }
    .message { margin: 1 0 0 0; padding: 0 1; border: round $panel-lighten-2; background: transparent; }
    .message.user { border: round $accent; }
    .message.bot { border: round $success; }
    .message.system { border: none; color: $text-muted; }
    .message > *:last-child { margin-bottom: 0; }
    #prompt { margin: 0 1; }
    #memories { height: 2fr; border: round $primary; padding: 0 1; }
    #activity { height: 3fr; border: round $secondary; padding: 0 1; }
    """
    BINDINGS: ClassVar[list[BindingType]] = [
        Binding("ctrl+q", "save_and_quit", "Quit", priority=True),
        Binding("ctrl+l", "clear_activity", "Clear activity"),
    ]

    def __init__(self, session: ChatSession) -> None:
        super().__init__()
        self.session = session
        self._quitting = False  # not `_closing`: that's a Textual internal (MessagePump)

    # -- Layout -----------------------------------------------------------------------------------------------------

    def compose(self) -> ComposeResult:
        yield Header()
        with Horizontal(id="panes"):
            with Vertical(id="left"):
                yield VerticalScroll(id="chat")
                yield Input(placeholder="Message, !command, or /help for commands", id="prompt")
            with Vertical(id="right"):
                with VerticalScroll(id="memories"):
                    yield Static(id="memory-list")
                yield RichLog(id="activity", wrap=True, markup=False, max_lines=2000, min_width=20)
        yield Footer()

    async def on_mount(self) -> None:
        self.query_one("#memories").border_title = "Memories"
        self.query_one("#activity").border_title = "Activity"
        self.session.on_activity = self.session.memory.on_activity = self.show_activity
        self.session.start()
        await self.redraw_chat()
        self.refresh_memories()
        self.query_one("#prompt", Input).focus()

    # -- Chat pane --------------------------------------------------------------------------------------------------

    async def redraw_chat(self) -> None:
        self.sub_title = f"conversation {self.session.conversation.label}"
        chat = self.query_one("#chat", VerticalScroll)
        await chat.remove_children()
        history = await self.session.conversations.load_context(self.session.conversation.id)
        await chat.mount_all(_history_widgets(history))
        chat.scroll_end(animate=False)

    async def _say(self, role: str, text: str = "") -> ChatMessage:
        chat = self.query_one("#chat", VerticalScroll)
        message = ChatMessage(role, text)
        await chat.mount(message)
        chat.scroll_end(animate=False)
        return message

    @on(Input.Submitted, "#prompt")
    async def submitted(self, event: Input.Submitted) -> None:
        line = event.value.strip()
        event.input.clear()
        if line and not self._quitting:
            self.handle(line)

    @work(exclusive=True, group="turn")
    async def handle(self, line: str) -> None:
        prompt = self.query_one("#prompt", Input)
        prompt.disabled = True
        try:
            if is_command(line):
                await self._command(line)
            else:
                await self._turn(line)
        finally:
            prompt.disabled = False
            prompt.focus()

    async def _command(self, line: str) -> None:
        outcome = await run_command(self.session, line)
        if outcome.quit:
            self.action_save_and_quit()
            return
        if outcome.switched:
            await self.redraw_chat()
        if outcome.text:
            await self._say("system", f"```\n{outcome.text}\n```")

    async def _turn(self, line: str) -> None:
        await self._say("user", line)
        answer = await self._say("bot")
        stream = Markdown.get_stream(answer)
        chat = self.query_one("#chat", VerticalScroll)

        async def on_text(chunk: str) -> None:
            await stream.write(chunk)
            chat.scroll_end(animate=False)

        try:
            await self.session.send(line, on_text)
        except Exception as error:  # keep the app alive on API errors; the turn isn't saved
            self.show_activity(Activity("error", f"turn failed: {error!r}"))
            await self._say("system", f"**error:** {error}")
        finally:
            await stream.stop()

    # -- Right pane -------------------------------------------------------------------------------------------------

    def show_activity(self, activity: Activity) -> None:
        style = _STYLES.get(activity.kind, "")
        line = Text.assemble(
            (activity.at.strftime("%H:%M:%S "), "dim"),
            (f"{_LABELS.get(activity.kind, activity.kind):<8} ", f"bold {style}"),
            (activity.text, style),
        )
        self.query_one("#activity", RichLog).write(line)
        if activity.kind in ("memory", "recall", "tool-result", "info"):
            self.refresh_memories()  # what was written, put in the prompt, recalled or embedded may have changed

    @work(exclusive=True, group="memories")
    async def refresh_memories(self) -> None:
        memories = await self.session.memory.list_active()
        embedded = await self.session.memory.embedded_ids()
        badges = _prompt_badges(self.session.last_turn)
        facts = [m for m in memories if m.kind != "event"]
        events = [m for m in memories if m.kind == "event"]
        today = date.today()
        text = Text()
        text.append_text(_LEGEND)
        if facts:
            text.append("Facts\n", style="bold underline")
        for memory in facts:
            self._memory_prefix(text, memory, badges, embedded)
            text.append("📌 " if memory.pinned else "   ")
            text.append(f"#{memory.id} ", style="bold")
            text.append(f"{memory.category} ", style=f"italic {_CATEGORY_STYLES.get(memory.category, '')}")
            text.append(f"{memory.content}\n", style="" if memory.id in badges or memory.pinned else "dim")
        if events:
            text.append("\nEvents\n" if facts else "Events\n", style="bold underline")
        for memory in events:
            timely = is_timely(memory, today)
            self._memory_prefix(text, memory, badges, embedded)
            text.append("📌 " if memory.pinned else ("⏰ " if timely else "   "))
            text.append(f"#{memory.id} ", style="bold")
            text.append(f"{memory.happened_on or 'undated'} ", style="bold blue" if timely else "blue")
            if memory.happened_on:
                text.append(f"({relative_when(memory.happened_on, today)}) ", style="italic")
            text.append(f"{memory.content}\n", style="" if memory.id in badges or timely or memory.pinned else "dim")
        self.query_one("#memory-list", Static).update(text if memories else Text("(nothing yet)", style="dim"))
        in_prompt = sum(1 for m in memories if m.id in badges)
        missing = sum(1 for m in memories if m.id not in embedded)
        title = f"Memories ({len(memories)} · {in_prompt} in last prompt"
        self.query_one("#memories").border_title = title + (f" · {missing} without vector)" if missing else ")")

    @staticmethod
    def _memory_prefix(text: Text, memory: Memory, badges: dict[int, tuple[str, str]], embedded: set[int]) -> None:
        badge, style = badges.get(memory.id, ("", ""))
        text.append(f"{badge:<5}", style=style)
        text.append("✓ " if memory.id in embedded else "✗ ", style="green" if memory.id in embedded else "bold red")

    def action_clear_activity(self) -> None:
        self.query_one("#activity", RichLog).clear()

    # -- Quit -------------------------------------------------------------------------------------------------------

    def action_save_and_quit(self) -> None:
        if self._quitting:  # pressed again while saving: don't wait for extraction
            self.exit()
            return
        self._quitting = True
        self.query_one("#prompt", Input).disabled = True
        self.show_activity(Activity("info", "saving memories before quitting… (Ctrl-Q again to skip)"))
        self._save_and_exit()

    @work(group="quit")
    async def _save_and_exit(self) -> None:
        try:
            await self.session.close()
        except Exception as error:  # quitting must never get stuck on a failed extraction
            self.show_activity(Activity("error", f"saving memories failed: {error!r}"))
        finally:
            self.exit()


def _history_widgets(history: list[ModelMessage]) -> list[ChatMessage]:
    widgets: list[ChatMessage] = []
    for message in history:
        for part in message.parts:
            if isinstance(part, UserPromptPart) and isinstance(part.content, str):
                commands, prompt = split_shell_output(part.content)
                widgets.extend(
                    ChatMessage("system", f"`$ {command.command}` (exit code {command.exit_code})")
                    for command in commands
                )
                widgets.append(ChatMessage("user", prompt))
            elif isinstance(part, TextPart) and part.content.strip():
                widgets.append(ChatMessage("bot", part.content))
            elif isinstance(part, CompactionPart):
                widgets.append(ChatMessage("system", "*… earlier messages were compacted …*"))
    return widgets


async def run_tui(session: ChatSession) -> None:
    await ChatApp(session).run_async()
