"""What's going on behind the chat: tool calls, memory writes, extraction, compaction, usage.

The session and the memory service emit `Activity` events to a sink; the UIs decide how to show them (the TUI's right
pane, or lines between prompts in the plain REPL).
"""

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Literal

ActivityKind = Literal[
    "recall",
    "tool-call",
    "tool-result",
    "memory",
    "extraction",
    "consolidation",
    "compaction",
    "usage",
    "info",
    "error",
]


@dataclass(frozen=True)
class Activity:
    kind: ActivityKind
    text: str
    at: datetime = field(default_factory=datetime.now)


ActivitySink = Callable[[Activity], None]


def discard(_: Activity) -> None:
    pass


def truncate(text: str, limit: int = 200) -> str:
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: limit - 1] + "…"
