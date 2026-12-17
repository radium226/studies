"""Conversations: named sessions, their raw message log and the context sent to the model."""

from collections.abc import Sequence
from dataclasses import dataclass

from pydantic_ai.messages import (
    CompactionPart,
    ModelMessage,
    ModelMessagesTypeAdapter,
    ModelRequest,
    ModelResponse,
    TextPart,
    UserPromptPart,
)
from pydantic_core import to_json
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from .db import Conversation, Message
from .shell import split_shell_output


@dataclass(frozen=True)
class ConversationInfo:
    id: int
    name: str | None
    turns: int
    updated_at: str

    @property
    def label(self) -> str:
        return f"#{self.id}" + (f" ({self.name})" if self.name else "")


def _info(conversation: Conversation, turns: int) -> ConversationInfo:
    updated_at = conversation.updated_at.strftime("%Y-%m-%d %H:%M")
    return ConversationInfo(conversation.id, conversation.name, turns, updated_at)


def _dump_one(message: ModelMessage) -> str:
    return ModelMessagesTypeAdapter.dump_json([message]).decode()[1:-1]


def _load_one(content: str) -> ModelMessage:
    return ModelMessagesTypeAdapter.validate_json(f"[{content}]")[0]


def is_compaction(message: ModelMessage) -> bool:
    return isinstance(message, ModelResponse) and any(isinstance(part, CompactionPart) for part in message.parts)


def is_user_turn(message: ModelMessage) -> bool:
    return isinstance(message, ModelRequest) and any(isinstance(part, UserPromptPart) for part in message.parts)


def render_transcript(messages: Sequence[ModelMessage]) -> str:
    """The user/assistant text of some messages, for the extractor (tool chatter and summaries are left out).

    Each user turn is dated, so that relative dates ("next Thursday") can be resolved. The output of the user's `!`
    commands is left out too: it's context for the model, not something the user said about themselves."""
    lines: list[str] = []
    for message in messages:
        for part in message.parts:
            if isinstance(part, UserPromptPart):
                content = part.content if isinstance(part.content, str) else to_json(part.content).decode()
                _, content = split_shell_output(content)
                if not content:
                    continue
                lines.append(f"[{part.timestamp.astimezone():%Y-%m-%d %a}] User: {content}")
            elif isinstance(part, TextPart) and part.content.strip():
                lines.append(f"Assistant: {part.content}")
    return "\n".join(lines)


class ConversationStore:
    def __init__(self, sessionmaker: async_sessionmaker[AsyncSession]) -> None:
        self._sessionmaker = sessionmaker

    async def create(self, name: str | None = None) -> ConversationInfo:
        async with self._sessionmaker.begin() as session:
            conversation = Conversation(name=name)
            session.add(conversation)
            await session.flush()
            return _info(conversation, 0)

    async def list_all(self) -> list[ConversationInfo]:
        turns = (
            select(Message.conversation_id, func.count().label("turns"))
            .where(Message.is_user_turn)
            .group_by(Message.conversation_id)
            .subquery()
        )
        query = (
            select(Conversation, func.coalesce(turns.c.turns, 0))
            .outerjoin(turns, turns.c.conversation_id == Conversation.id)
            .order_by(Conversation.updated_at.desc(), Conversation.id.desc())
        )
        async with self._sessionmaker() as session:
            rows = (await session.execute(query)).all()
        return [_info(conversation, turns) for conversation, turns in rows]

    async def resolve(self, ref: str) -> ConversationInfo | None:
        """Find a conversation by id (`12` or `#12`) or by name."""
        conversations = await self.list_all()
        ref = ref.removeprefix("#")
        for conversation in conversations:
            if conversation.name == ref or (ref.isdigit() and conversation.id == int(ref)):
                return conversation
        return None

    async def latest(self) -> ConversationInfo | None:
        conversations = await self.list_all()
        return conversations[0] if conversations else None

    async def load_context(self, conversation_id: int) -> list[ModelMessage]:
        async with self._sessionmaker() as session:
            conversation = await session.get_one(Conversation, conversation_id)
            return ModelMessagesTypeAdapter.validate_json(conversation.context)

    async def save_turn(
        self, conversation_id: int, context: Sequence[ModelMessage], new_messages: Sequence[ModelMessage]
    ) -> None:
        """Replace the context with the run's (maybe compacted) history and append its new messages to the raw log."""
        async with self._sessionmaker.begin() as session:
            conversation = await session.get_one(Conversation, conversation_id)
            conversation.context = ModelMessagesTypeAdapter.dump_json(list(context)).decode()  # bumps updated_at
            for message in new_messages:
                if is_compaction(message):
                    continue  # summaries live in the context only: the raw log keeps what they summarised
                session.add(
                    Message(
                        conversation_id=conversation_id,
                        is_user_turn=is_user_turn(message),
                        content=_dump_one(message),
                    )
                )

    async def replace_context(self, conversation_id: int, context: Sequence[ModelMessage]) -> None:
        async with self._sessionmaker.begin() as session:
            conversation = await session.get_one(Conversation, conversation_id)
            conversation.context = ModelMessagesTypeAdapter.dump_json(list(context)).decode()

    async def pending_turns(self, conversation_id: int) -> int:
        """User turns not yet processed by fact extraction."""
        async with self._sessionmaker() as session:
            conversation = await session.get_one(Conversation, conversation_id)
            query = select(func.count()).where(
                Message.conversation_id == conversation_id,
                Message.is_user_turn,
                Message.id > conversation.extracted_upto,
            )
            return (await session.execute(query)).scalar_one()

    async def pending_messages(self, conversation_id: int) -> tuple[list[ModelMessage], int]:
        """Raw messages not yet processed by extraction, and the id to mark as processed once they are."""
        async with self._sessionmaker() as session:
            conversation = await session.get_one(Conversation, conversation_id)
            query = (
                select(Message)
                .where(Message.conversation_id == conversation_id, Message.id > conversation.extracted_upto)
                .order_by(Message.id)
            )
            rows = (await session.execute(query)).scalars().all()
        upto = rows[-1].id if rows else conversation.extracted_upto
        return [_load_one(row.content) for row in rows], upto

    async def mark_extracted(self, conversation_id: int, upto: int) -> None:
        async with self._sessionmaker.begin() as session:
            conversation = await session.get_one(Conversation, conversation_id)
            conversation.extracted_upto = max(conversation.extracted_upto, upto)
