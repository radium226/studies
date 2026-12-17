import os
from dataclasses import dataclass, field
from pathlib import Path

from .embeddings import DEFAULT_MODEL


def _default_db_path() -> Path:
    """Outside the project folder, which is mounted into the agent's box: `$XDG_DATA_HOME/radium226-chat/`."""
    data_home = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share")
    return data_home / "radium226-chat" / "memory.db"


@dataclass(frozen=True)
class Settings:
    """Runtime knobs, read from `CHAT_*` environment variables.

    The API key is never read here: PydanticAI's Anthropic provider takes `ANTHROPIC_API_KEY` from the environment,
    which `mise run chat` expects to be injected (it is never stored in this project).
    """

    db_path: Path = field(default_factory=_default_db_path)
    chat_model: str = "anthropic:claude-sonnet-5-5"
    memory_model: str = "anthropic:claude-haiku-5-5"
    extract_every: int = 5
    """Run background fact extraction every N user turns (pending turns are also flushed on exit/switch)."""
    extract_idle_seconds: float = 120
    """Also run it once the user has been idle this long with turns pending (0 disables)."""
    compact_tokens: int = 120_000
    """Compact the conversation's context once a request would exceed this many input tokens."""
    recent_memories: int = 10
    """How many other memories (most recently created or used) also go into the instructions."""
    relevant_memories: int = 8
    """At most this many memories relevant to the user's message (hybrid search) go into the instructions."""
    relevance_threshold: float | None = None
    """Minimum embedding similarity for a memory to count as relevant to a message (None: the model's default)."""
    duplicate_threshold: float | None = None
    """Minimum embedding similarity for an existing memory to be compared with a new one (None: the model's)."""
    consolidate_after: int = 10
    """Consolidate memories at startup once this many were written since the last consolidation."""
    embedding_model: str = DEFAULT_MODEL

    @classmethod
    def from_env(cls) -> "Settings":
        default = cls()
        return cls(
            db_path=Path(os.environ.get("CHAT_DB", str(default.db_path))),
            chat_model=os.environ.get("CHAT_MODEL", default.chat_model),
            memory_model=os.environ.get("CHAT_MEMORY_MODEL", default.memory_model),
            extract_every=int(os.environ.get("CHAT_EXTRACT_EVERY", default.extract_every)),
            extract_idle_seconds=float(os.environ.get("CHAT_EXTRACT_IDLE_SECONDS", default.extract_idle_seconds)),
            compact_tokens=int(os.environ.get("CHAT_COMPACT_TOKENS", default.compact_tokens)),
            recent_memories=int(os.environ.get("CHAT_RECENT_MEMORIES", default.recent_memories)),
            relevant_memories=int(os.environ.get("CHAT_RELEVANT_MEMORIES", default.relevant_memories)),
            relevance_threshold=_optional_float(os.environ.get("CHAT_RELEVANCE_THRESHOLD")),
            duplicate_threshold=_optional_float(os.environ.get("CHAT_DUPLICATE_THRESHOLD")),
            consolidate_after=int(os.environ.get("CHAT_CONSOLIDATE_AFTER", default.consolidate_after)),
            embedding_model=os.environ.get("CHAT_EMBEDDING_MODEL", default.embedding_model),
        )


def _optional_float(value: str | None) -> float | None:
    return float(value) if value else None
