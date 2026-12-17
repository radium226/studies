from pathlib import Path

from pydantic_ai.messages import ModelRequest, UserPromptPart
from pydantic_ai.workspaces import CommandResult, LocalWorkspaceBackend

from radium226.chat.activity import Activity
from radium226.chat.agent import build_chat_agent
from radium226.chat.commands import is_command, run_command
from radium226.chat.shell import format_shell_output, split_shell_output
from radium226.chat.store import render_transcript
from radium226.chat.tui import _history_widgets

from .test_session import _ignore, chat_model, make_session


def test_shell_output_blocks_round_trip() -> None:
    block = format_shell_output('echo "hi"', CommandResult(exit_code=0, stdout="hi\n", stderr=""))
    other = format_shell_output("false", CommandResult(exit_code=1, stdout="", stderr=""))

    commands, prompt = split_shell_output(f"{block}\n\n{other}\n\nWhat did it print?")

    assert [(c.command, c.exit_code) for c in commands] == [('echo "hi"', 0), ("false", 1)]
    assert prompt == "What did it print?"
    assert split_shell_output("no block here") == ([], "no block here")


def test_bang_and_slash_lines_are_commands() -> None:
    assert is_command("!ls") and is_command("/help")
    assert not is_command("hello !")


async def test_shell_output_goes_with_the_next_prompt_only(sessionmaker, conversations, tmp_path: Path) -> None:
    (tmp_path / "notes.txt").write_text("secret sauce\n")
    activities: list[Activity] = []
    session = make_session(
        sessionmaker,
        conversations,
        await conversations.create(),
        activities,
        workspace=LocalWorkspaceBackend(tmp_path),
    )

    outcome = await run_command(session, "!cat notes.txt")
    assert outcome.text == "$ cat notes.txt\nsecret sauce\n[exit code 0, sent with your next message]"
    assert ("tool-call", "! cat notes.txt") in [(a.kind, a.text) for a in activities]
    assert len(session.shell_outputs) == 1

    await session.send("I live in Lyon now", _ignore)
    assert session.shell_outputs == []

    # The model got the output with the prompt, and it's kept in the conversation's context...
    context = await conversations.load_context(session.conversation.id)
    first_prompt = next(
        part.content for part in context[0].parts if isinstance(part, UserPromptPart) and isinstance(part.content, str)
    )
    assert "secret sauce" in first_prompt and first_prompt.endswith("I live in Lyon now")

    # ... but memory extraction never reads it, and the chat pane shows only the command.
    raw, _ = await conversations.pending_messages(session.conversation.id)
    transcript = render_transcript(raw)
    assert "secret sauce" not in transcript and "User: I live in Lyon now" in transcript
    sources = [(widget.border_title, widget._initial_markdown) for widget in _history_widgets(context)]
    assert sources[:2] == [(None, "`$ cat notes.txt` (exit code 0)"), ("you", "I live in Lyon now")]

    # A follow-up turn sends no stale output.
    await session.send("And now?", _ignore)
    context = await conversations.load_context(session.conversation.id)
    last_request = [m for m in context if isinstance(m, ModelRequest) and isinstance(m.parts[0], UserPromptPart)][-1]
    assert last_request.parts[0].content == "And now?"
    await session.close()


async def test_failed_shell_command_keeps_the_chat_alive(sessionmaker, conversations, tmp_path: Path) -> None:
    session = make_session(
        sessionmaker, conversations, await conversations.create(), [], workspace=LocalWorkspaceBackend(tmp_path)
    )
    outcome = await run_command(session, "!exit 3")
    assert outcome.text.endswith("[exit code 3, sent with your next message]")
    assert (await run_command(session, "!")).text == "Usage: !<command>"
    await session.close()


def test_agent_has_memory_and_coding_tools() -> None:
    agent = build_chat_agent(chat_model(), compact_tokens=100_000)
    capability_types = {type(capability).__name__ for capability in agent.root_capability.capabilities}
    # `Coder` is a combined capability: it shows up as its parts.
    assert {"BoxLiteSandbox", "FileSystem", "Shell", "SubAgents"} <= capability_types
