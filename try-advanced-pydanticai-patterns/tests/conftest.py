import re
import zlib
from collections.abc import AsyncIterator, Callable, Sequence
from pathlib import Path
from typing import Any

import numpy as np
import pytest
from pydantic_ai.messages import ModelMessage, ModelResponse, ToolCallPart, UserPromptPart
from pydantic_ai.models.function import AgentInfo, FunctionModel
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from radium226.chat.db import open_database
from radium226.chat.embeddings import Role, Vector, normalize
from radium226.chat.store import ConversationStore


@pytest.fixture
async def sessionmaker(tmp_path: Path) -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    engine, maker = await open_database(tmp_path / "test.db")
    yield maker
    await engine.dispose()


@pytest.fixture
def conversations(sessionmaker: async_sessionmaker[AsyncSession]) -> ConversationStore:
    return ConversationStore(sessionmaker)


def last_prompt(messages: list[ModelMessage]) -> str:
    for message in reversed(messages):
        for part in message.parts:
            if isinstance(part, UserPromptPart) and isinstance(part.content, str):
                return part.content
    return ""


def structured_model(respond: Callable[[str], dict[str, Any]]) -> FunctionModel:
    """A model whose structured output is `respond(prompt)`, sent through the agent's output tool."""

    def call(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        args = respond(last_prompt(messages))
        return ModelResponse(parts=[ToolCallPart(tool_name=info.output_tools[0].name, args=args)])

    return FunctionModel(call)


def failing_model() -> FunctionModel:
    def call(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        raise AssertionError("the model should not have been called")

    return FunctionModel(call)


_SYNONYMS = {"job": "work", "engineer": "work", "habite": "live", "moved": "live", "chat": "cat", "sister": "family"}


class FakeEmbedder:
    """Deterministic stand-in for the embedding model: a bag of words (plurals folded, a few synonyms), so that
    "what's my job?" is close to "Works as a data engineer" without sharing a word."""

    relevance_threshold = 0.28
    duplicate_threshold = 0.35

    def __init__(self, name: str = "fake") -> None:
        self.name = name
        self.calls = 0
        self.embedded: list[str] = []

    async def embed(self, texts: Sequence[str], role: Role = "document") -> list[Vector]:
        self.calls += 1
        self.embedded.extend(texts)
        return [self._vector(text) for text in texts]

    @staticmethod
    def _vector(text: str) -> Vector:
        vector = np.zeros(256, dtype=np.float32)
        for word in re.findall(r"\w+", text.lower()):
            if len(word) < 3:
                continue
            word = word[:-1] if word.endswith("s") and len(word) > 3 else word
            vector[zlib.crc32(_SYNONYMS.get(word, word).encode()) % 256] += 1
        return normalize(vector)
