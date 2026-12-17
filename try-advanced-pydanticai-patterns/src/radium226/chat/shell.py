"""`!command`: the user runs a shell command in the agent's workspace, and its output goes with their next message.

The output is wrapped in `<shell-output>` blocks at the start of the user prompt, so the model reads it as context
for the question. The blocks stay in the conversation's history (the model keeps seeing them), but memory extraction
and the chat pane leave them out: a directory listing is not a fact about the user.
"""

import re
from dataclasses import dataclass

from pydantic_ai.workspaces import CommandResult

SHELL_PREFIX = "!"
SHELL_TIMEOUT = 120
"""Seconds before a `!` command is killed."""
MAX_OUTPUT_CHARS = 20_000
"""What the model gets of a `!` command's stdout, and of its stderr."""

_BLOCK = re.compile(
    r'<shell-output command="(?P<command>[^"]*)" exit-code="(?P<exit_code>-?\d+)">.*?</shell-output>\n*', re.DOTALL
)


@dataclass(frozen=True)
class ShellCommand:
    command: str
    exit_code: int


def _truncate(text: str) -> str:
    if len(text) <= MAX_OUTPUT_CHARS:
        return text
    return text[:MAX_OUTPUT_CHARS] + f"\n[… {len(text) - MAX_OUTPUT_CHARS} more characters truncated]"


def format_shell_output(command: str, result: CommandResult) -> str:
    """The block the model gets for a `!` command."""
    quoted = command.replace('"', "&quot;")
    return (
        f'<shell-output command="{quoted}" exit-code="{result.exit_code}">\n'
        "The user ran this command in your workspace.\n"
        f"<stdout>\n{_truncate(result.stdout)}\n</stdout>\n"
        f"<stderr>\n{_truncate(result.stderr)}\n</stderr>\n"
        "</shell-output>"
    )


def split_shell_output(prompt: str) -> tuple[list[ShellCommand], str]:
    """The `!` commands a prompt carries, and the prompt without their blocks."""
    commands = [
        ShellCommand(match["command"].replace("&quot;", '"'), int(match["exit_code"]))
        for match in _BLOCK.finditer(prompt)
    ]
    return commands, _BLOCK.sub("", prompt).strip()
