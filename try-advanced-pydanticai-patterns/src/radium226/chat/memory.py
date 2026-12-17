"""Cross-conversation memory: hybrid search, per-turn selection, reconcile-on-write, extraction and consolidation.

Search is hybrid: full-text (SQLite FTS5, for exact words and names) and semantic (sentence embeddings, so "what's my
job?" finds "Works as a data engineer", across languages), merged by reciprocal rank fusion.

Every write, whoever makes it (the agent's `remember` tool, the user's `/remember`, background extraction), goes
through `MemoryService.write`: similar active memories are looked up, and a small model decides ADD / UPDATE /
DELETE / NOOP. Consolidation periodically reviews all memories to merge duplicates and resolve contradictions.
Nothing is ever really deleted: replaced rows point at their replacement (`superseded_by`), deleted ones get
`deleted_at`. Writes are serialised by a lock, so writers can't race each other.
"""

import asyncio
import re
import time
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import date
from typing import Literal

import numpy as np
from pydantic import BaseModel, Field
from pydantic_ai import Agent
from pydantic_ai.models import Model
from sqlalchemy import ColumnElement, func, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from .activity import Activity, ActivityKind, ActivitySink, discard, truncate
from .db import Memory, Meta, utcnow
from .embeddings import Embedder, Vector, from_blob, to_blob
from .store import ConversationStore, render_transcript

Source = Literal["agent", "user", "extraction", "consolidation"]
Action = Literal["ADD", "UPDATE", "DELETE", "NOOP"]
Kind = Literal["fact", "event"]
Category = Literal["identity", "preference", "project", "person", "other"]

ALWAYS_INCLUDED: frozenset[str] = frozenset({"preference"})
"""Categories of facts that always go into the instructions, like pinned memories: they shape every answer."""

TIMELY_PAST_DAYS = 14
TIMELY_FUTURE_DAYS = 31
"""Events this close to today (before or after) always go into the instructions, like pinned memories."""

_SIMILAR_LIMIT = 5
_RRF_K = 60
_CONSOLIDATED_UPTO = "consolidated_upto"
_EMBEDDING_MODEL = "embedding_model"

# Words too common to say anything about a memory (English and French): dropped from full-text queries.
_STOPWORDS = frozenset(
    """the and for are but not you your with what who how why when where which this that these those have has had was
    were will would can could should from about into than then them they their there here our out its his her she
    him any all some more most very just also too get got let does did doing done please want like know tell les
    des une est pas que qui quoi pour par sur dans avec mon mes ton tes son ses nos vos leur leurs mais comme tout
    tous fait faire suis sont elle ils elles nous vous cette ces quel quelle quels quelles""".split()  # noqa: SIM905 - a list literal is one line per word
)


# ---------------------------------------------------------------------------------------------------------------------
# LLM outputs and instructions
# ---------------------------------------------------------------------------------------------------------------------

_KIND_HELP = (
    "fact: a durable fact, the current state of things (job, home, people, preferences, ongoing projects…); a newer "
    "fact replaces an older one. event: a notable event in the user's life, past or upcoming (health, family, work "
    "changes, milestones, losses, achievements, appointments, deadlines, trips…), with its date; events are history "
    "and are never replaced by facts."
)
_CATEGORY_HELP = (
    "what it's about: identity (who the user is: name, job, location…), preference (how they like things, incl. how "
    "to answer), project (what they work on), person (people in their life), other."
)
_WORDING_HELP = (
    "Write each memory as one standalone sentence about the user, without guessing their gender: say 'the user', "
    'or use they/them ("their wife", not "his wife").'
)
_DATE_PATTERN = r"^\d{4}-\d{2}(-\d{2})?$"
_DATE_HELP = (
    "For events: when it happened or will happen, as an absolute date YYYY-MM-DD (or YYYY-MM if only the month is "
    "known), resolved from relative words (yesterday, next Thursday…) using the dates given. Null for facts."
)


class Decision(BaseModel):
    """How a new memory relates to the existing memories of the same kind it was compared with."""

    action: Action = Field(
        description=(
            "ADD: genuinely new information (or a different event). "
            "UPDATE: refines, corrects or replaces one existing memory (give target_id and the merged content); "
            "for events, only when it's the same event (e.g. new details, a changed date). "
            "DELETE: facts only: the new fact says one existing memory is no longer true and adds nothing to store. "
            "NOOP: already known."
        )
    )
    target_id: int | None = Field(default=None, description="Id of the existing memory, for UPDATE and DELETE.")
    content: str | None = Field(
        default=None, description="For ADD and UPDATE: the memory to store, one standalone sentence."
    )
    category: Category | None = Field(default=None, description=f"For ADD and UPDATE: {_CATEGORY_HELP}")
    happened_on: str | None = Field(default=None, pattern=_DATE_PATTERN, description=_DATE_HELP)


class ExtractedMemory(BaseModel):
    kind: Kind = Field(description=_KIND_HELP)
    content: str = Field(description=_WORDING_HELP)
    category: Category = Field(description=_CATEGORY_HELP)
    happened_on: str | None = Field(default=None, pattern=_DATE_PATTERN, description=_DATE_HELP)
    pinned: bool = Field(default=False, description="True only for the user's name.")


class Extraction(BaseModel):
    memories: list[ExtractedMemory]


class Merge(BaseModel):
    ids: list[int] = Field(description="Two or more memories of the same kind that say the same thing.")
    content: str = Field(description="The single memory replacing them.")
    category: Category


class Rewrite(BaseModel):
    id: int
    content: str = Field(description="A clearer or more precise wording, keeping its meaning.")
    category: Category


class Removal(BaseModel):
    id: int
    reason: str


class ConsolidationPlan(BaseModel):
    merges: list[Merge] = Field(default_factory=list)
    rewrites: list[Rewrite] = Field(default_factory=list)
    removals: list[Removal] = Field(default_factory=list)


_RECONCILE_INSTRUCTIONS = f"""You maintain a long-term memory about a user, made of two kinds of memories. {_KIND_HELP}
You get a NEW memory and the EXISTING memories of the same kind that resemble it, and decide what to do.
- For facts: prefer UPDATE over ADD when the new fact is about the same subject as an existing one (e.g. a new
  city replaces an old one: UPDATE it with "Lives in Lyon (moved from Paris)"). A newer fact wins over an older one.
- For events: two events are the same only if they are the same happening (same thing, same time). A similar but
  distinct event (another trip, another appointment) is an ADD. Never DELETE an event.
Keep memories concise. Categories: {_CATEGORY_HELP}
{_WORDING_HELP}"""

_EXTRACT_INSTRUCTIONS = f"""You extract long-term memories from a conversation between a user and an assistant.
Each user message is dated.
Return two kinds of memories. {_KIND_HELP}
- Notable events matter as much as facts, even when mentioned in passing in the middle of another topic: anything a
  close friend would remember and ask about later. Date every event with an absolute date.
- When an event changes a fact, return both: e.g. a promotion is an event ("Promoted to staff engineer") AND a fact
  ("Works as a staff engineer"); a move is an event AND a new "Lives in…" fact.
- Ignore small talk, routine actions, one-off requests and facts about the world.
Don't repeat what is already known. Return an empty list when there is nothing worth remembering.
Categories: {_CATEGORY_HELP}
{_WORDING_HELP}"""

_CONSOLIDATE_INSTRUCTIONS = f"""You tidy up a long-term memory about a user, made of two kinds of memories. {_KIND_HELP}
Review all memories and propose, conservatively:
- merges: memories of the same kind that are duplicates (for events: the same happening);
- rewrites: vague, ambiguous or badly categorised memories (same meaning, clearer words, right category);
- removals: facts contradicted by a newer fact (dates are shown), or plainly trivial memories.
Never merge an event into a fact, never remove an event because it's old or superseded by a fact: events are the
user's history. Leave everything else alone, and return empty lists if the memory is already tidy.
Never invent anything. Categories: {_CATEGORY_HELP}
{_WORDING_HELP}"""


# ---------------------------------------------------------------------------------------------------------------------
# Results
# ---------------------------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class WriteResult:
    action: Action
    memory: Memory | None
    """The memory stored (ADD/UPDATE) or kept (NOOP)."""
    target: Memory | None = None
    """The memory replaced (UPDATE) or deleted (DELETE)."""

    def describe(self) -> str:
        match self.action:
            case "ADD":
                assert self.memory
                return f"remembered #{self.memory.id} ({_label(self.memory)}): {self.memory.content}"
            case "UPDATE":
                assert self.memory and self.target
                return f"updated #{self.target.id} → #{self.memory.id} ({_label(self.memory)}): {self.memory.content}"
            case "DELETE":
                assert self.target
                return f"forgot #{self.target.id}: {self.target.content}"
            case "NOOP":
                return "already known" + (f" (#{self.memory.id})" if self.memory else "")


@dataclass(frozen=True)
class Hit:
    memory: Memory
    similarity: float
    """Cosine similarity with the query, from the embeddings (roughly: > 0.3 is related)."""
    keyword: bool
    """Whether full-text search matched too."""

    def describe(self) -> str:
        return f"#{self.memory.id} ({self.similarity:.2f}{', kw' if self.keyword else ''})"


@dataclass(frozen=True)
class Selection:
    """The memories put in the instructions for one turn."""

    core: list[Memory] = field(default_factory=list)
    """Pinned memories, preferences, and events close to today."""
    relevant: list[Hit] = field(default_factory=list)
    """Found by hybrid search with the user's message."""
    recent: list[Memory] = field(default_factory=list)
    """The most recently created or used of the rest."""

    def describe(self) -> str:
        parts = [
            ("core", ", ".join(f"#{m.id}" for m in self.core)),
            ("relevant", ", ".join(hit.describe() for hit in self.relevant)),
            ("recent", ", ".join(f"#{m.id}" for m in self.recent)),
        ]
        return " · ".join(f"{name} {ids}" for name, ids in parts if ids) or "no memories yet"


def parse_when(value: str | None) -> date | None:
    """An event date (YYYY-MM-DD, or YYYY-MM meaning the 1st of the month), or None."""
    if not value:
        return None
    try:
        return date.fromisoformat(value if len(value) == 10 else f"{value}-01")
    except ValueError:
        return None


def relative_when(value: str, today: date) -> str:
    """How far an event date is from today, in words: "today", "in 3 days", "2 months ago"…"""
    when = parse_when(value)
    if when is None:
        return ""
    if len(value) == 7:  # month precision
        months = (when.year - today.year) * 12 + when.month - today.month
        if months == 0:
            return "this month"
        return f"in {months} month(s)" if months > 0 else f"{-months} month(s) ago"
    days = (when - today).days
    if days == 0:
        return "today"
    if days == 1:
        return "tomorrow"
    if days == -1:
        return "yesterday"
    return f"in {days} days" if days > 0 else f"{-days} days ago"


def is_timely(memory: Memory, today: date) -> bool:
    when = parse_when(memory.happened_on)
    if memory.kind != "event" or when is None:
        return False
    return -TIMELY_PAST_DAYS <= (when - today).days <= TIMELY_FUTURE_DAYS


def _label(memory: Memory) -> str:
    return f"event · {memory.happened_on or 'undated'}" if memory.kind == "event" else memory.category


def format_memories(memories: Iterable[Memory], today: date | None = None) -> str:
    """One line per memory, with what the model needs to judge it: id, kind, category, and dates.

    Facts show when they were noted; events show when they happen(ed), and how far that is from today."""
    today = today or date.today()
    lines = []
    for memory in memories:
        if memory.kind == "event":
            when = memory.happened_on or "date unknown"
            relative = relative_when(memory.happened_on, today) if memory.happened_on else ""
            tags = ["event", memory.category, f"{when}, {relative}" if relative else when]
        else:
            tags = ["fact", memory.category, f"noted {memory.created_at:%Y-%m-%d}"]
        if memory.pinned:
            tags.append("pinned")
        lines.append(f"[#{memory.id}] ({' · '.join(tags)}) {memory.content}")
    return "\n".join(lines)


def fts_query(content: str) -> str | None:
    """An FTS5 query matching any significant word of `content` (prefix match), or None if it has none."""
    words = dict.fromkeys(
        word for word in re.findall(r"\w+", content.lower()) if len(word) >= 3 and word not in _STOPWORDS
    )
    return " OR ".join(f'"{word}"*' for word in words) or None


# ---------------------------------------------------------------------------------------------------------------------
# Service
# ---------------------------------------------------------------------------------------------------------------------


class MemoryService:
    def __init__(
        self,
        sessionmaker: async_sessionmaker[AsyncSession],
        conversations: ConversationStore,
        model: Model | str,
        *,
        embedder: Embedder,
        on_activity: ActivitySink = discard,
        relevance_threshold: float | None = None,
        duplicate_threshold: float | None = None,
        consolidate_after: int = 10,
    ) -> None:
        self.on_activity = on_activity
        """Receives every memory write, extraction and consolidation step. Reassignable, e.g. once a UI is up."""
        self.relevance_threshold = relevance_threshold or embedder.relevance_threshold
        """Minimum similarity for a memory to count as relevant to a message (by default, the embedder's)."""
        self.duplicate_threshold = duplicate_threshold or embedder.duplicate_threshold
        """Minimum similarity for an existing memory to be compared with a new one before writing it."""
        self.consolidate_after = consolidate_after
        """Consolidate on startup once this many memories were written since the last consolidation."""
        self._sessionmaker = sessionmaker
        self._conversations = conversations
        self._embedder = embedder
        self._vectors: dict[int, Vector] | None = None  # active memories' embeddings, loaded on first search
        self._vectors_lock = asyncio.Lock()
        self._write_lock = asyncio.Lock()
        self._extract_lock = asyncio.Lock()
        self._reconciler = Agent(model, output_type=Decision, instructions=_RECONCILE_INSTRUCTIONS, retries=2)
        self._extractor = Agent(model, output_type=Extraction, instructions=_EXTRACT_INSTRUCTIONS, retries=2)
        self._consolidator = Agent(
            model, output_type=ConsolidationPlan, instructions=_CONSOLIDATE_INSTRUCTIONS, retries=2
        )

    def _emit(self, kind: ActivityKind, text: str) -> None:
        self.on_activity(Activity(kind, text))

    # -- Embeddings ----------------------------------------------------------------------------------------------------

    async def _ensure_vectors(self) -> dict[int, Vector]:
        """The active memories' embeddings, in sync with the database.

        Loaded once, then kept in sync on every call: another process (a second `chat`, a script) may have added or
        retired memories since. Missing embeddings are computed: rows that predate embeddings, or all of them when
        the embedding model changed (vectors from two models can't be compared).
        """
        async with self._vectors_lock:
            if self._vectors is None:
                started = time.monotonic()
                await self._reset_embeddings_if_model_changed()
                self._vectors = await self._load_vectors(set())
                self._emit(
                    "info", f"semantic memory ready: {len(self._vectors)} memories ({time.monotonic() - started:.1f}s)"
                )
            else:
                self._vectors = await self._load_vectors(set(self._vectors), self._vectors)
            return self._vectors

    async def _reset_embeddings_if_model_changed(self) -> None:
        async with self._sessionmaker.begin() as session:
            stored = await session.get(Meta, _EMBEDDING_MODEL)
            if stored is None or stored.value != self._embedder.name:
                if stored is not None:
                    self._emit("info", f"embedding model changed ({stored.value} → {self._embedder.name})")
                await session.execute(update(Memory).values(embedding=None))
                await session.merge(Meta(key=_EMBEDDING_MODEL, value=self._embedder.name))

    async def _load_vectors(self, cached: set[int], vectors: dict[int, Vector] | None = None) -> dict[int, Vector]:
        """Drop the vectors of memories no longer active; load (or compute) those of active memories not cached."""
        vectors = dict(vectors or {})
        async with self._sessionmaker() as session:
            active = set((await session.execute(select(Memory.id).where(*_active()))).scalars().all())
            new = active - cached
            rows = (
                (
                    await session.execute(select(Memory.id, Memory.content, Memory.embedding).where(Memory.id.in_(new)))
                ).all()
                if new
                else []
            )
        for id_ in cached - active:
            vectors.pop(id_, None)
        vectors.update({id_: from_blob(blob) for id_, _, blob in rows if blob is not None})
        missing = [(id_, content) for id_, content, blob in rows if blob is None]
        if missing:
            self._emit("info", f"embedding {len(missing)} memories (the first run downloads the model)…")
        if missing or not cached:
            computed = await self._embedder.embed([content for _, content in missing] or [""])  # also warms up
        if missing:
            async with self._sessionmaker.begin() as session:
                for (id_, _), vector in zip(missing, computed, strict=True):
                    vectors[id_] = vector
                    await session.execute(update(Memory).where(Memory.id == id_).values(embedding=to_blob(vector)))
        return vectors

    async def warm_up(self) -> None:
        """Load the embedding model and the memories' embeddings now, rather than on the first search."""
        await self._ensure_vectors()

    def _forget_vector(self, memory_id: int) -> None:
        if self._vectors is not None:
            self._vectors.pop(memory_id, None)

    # -- Reads ---------------------------------------------------------------------------------------------------------

    async def get(self, memory_id: int) -> Memory | None:
        async with self._sessionmaker() as session:
            return await session.get(Memory, memory_id)

    async def list_active(self) -> list[Memory]:
        """Facts first (pinned, then by category), then events in chronological order."""
        async with self._sessionmaker() as session:
            query = select(Memory).where(*_active())
            memories = list((await session.execute(query.order_by(Memory.id))).scalars().all())
        facts = sorted((m for m in memories if m.kind != "event"), key=lambda m: (not m.pinned, m.category, m.id))
        events = sorted((m for m in memories if m.kind == "event"), key=lambda m: (m.happened_on or "", m.id))
        return facts + events

    async def embedded_ids(self) -> set[int]:
        """Active memories whose embedding is stored in the database (so semantic search can find them)."""
        async with self._sessionmaker() as session:
            query = select(Memory.id).where(*_active(), Memory.embedding.is_not(None))
            return set((await session.execute(query)).scalars().all())

    async def _keyword_ids(self, query: str, limit: int) -> list[int]:
        match = fts_query(query)
        if match is None:
            return []
        statement = text(
            "SELECT rowid FROM memories_fts WHERE memories_fts MATCH :match ORDER BY bm25(memories_fts) LIMIT :limit"
        )
        async with self._sessionmaker() as session:
            return list((await session.execute(statement, {"match": match, "limit": limit})).scalars().all())

    async def _ids_of_other_kinds(self, kind: Kind) -> list[int]:
        async with self._sessionmaker() as session:
            query = select(Memory.id).where(*_active(), Memory.kind != kind)
            return list((await session.execute(query)).scalars().all())

    async def hybrid_search(
        self,
        query: str,
        *,
        limit: int,
        min_similarity: float,
        exclude: Iterable[int] = (),
        kind: Kind | None = None,
    ) -> list[Hit]:
        """Active memories related to `query` (of one `kind`, if given), best first.

        A memory qualifies when its embedding is similar enough, or when full-text search matches and its embedding
        is at least half as similar (which filters out matches on incidental words). Qualifying memories are ranked
        by reciprocal rank fusion of both rankings.
        """
        vectors = await self._ensure_vectors()
        excluded = set(exclude) | set(await self._ids_of_other_kinds(kind) if kind else ())
        ids = [id_ for id_ in vectors if id_ not in excluded]
        if not ids or not query.strip():
            return []
        [query_vector] = await self._embedder.embed([query], role="query")
        similarities = dict(zip(ids, (np.stack([vectors[i] for i in ids]) @ query_vector).tolist(), strict=True))
        semantic = sorted(ids, key=lambda i: -similarities[i])
        keyword = [i for i in await self._keyword_ids(query, limit * 4) if i in similarities]  # also drops inactive

        candidates = {i for i in semantic[: limit * 4] if similarities[i] >= min_similarity}
        candidates |= {i for i in keyword if similarities[i] >= min_similarity / 2}
        semantic_rank = {id_: rank for rank, id_ in enumerate(semantic)}
        keyword_rank = {id_: rank for rank, id_ in enumerate(keyword)}

        def fused(id_: int) -> float:
            score = 1 / (_RRF_K + semantic_rank[id_])
            return score + (1 / (_RRF_K + keyword_rank[id_]) if id_ in keyword_rank else 0)

        best = sorted(candidates, key=fused, reverse=True)[:limit]
        if not best:
            return []
        async with self._sessionmaker() as session:
            # Re-check activity: the vector cache may lag behind another writer.
            rows = (await session.execute(select(Memory).where(Memory.id.in_(best), *_active()))).scalars().all()
        by_id = {memory.id: memory for memory in rows}
        return [Hit(by_id[i], similarities[i], i in keyword_rank) for i in best if i in by_id]

    async def search(self, query: str, limit: int = 10, *, touch: bool = False) -> list[Memory]:
        """Memories relevant to `query` (the agent's `recall` tool). `touch` marks them as used, so they rank as
        recent for the next turns."""
        hits = await self.hybrid_search(query, limit=limit, min_similarity=self.relevance_threshold)
        if touch:
            await self._touch(hit.memory.id for hit in hits)
        return [hit.memory for hit in hits]

    async def select_for_turn(self, prompt: str, *, relevant: int, recent: int, today: date | None = None) -> Selection:
        """The memories to put in the instructions for a turn answering `prompt`."""
        today = today or date.today()
        async with self._sessionmaker() as session:
            candidates_query = select(Memory).where(
                *_active(), Memory.pinned | Memory.category.in_(ALWAYS_INCLUDED) | (Memory.kind == "event")
            )
            candidates = (await session.execute(candidates_query.order_by(Memory.id))).scalars().all()
        core_facts = [m for m in candidates if m.kind != "event" and (m.pinned or m.category in ALWAYS_INCLUDED)]
        core_events = sorted(
            (m for m in candidates if m.kind == "event" and (m.pinned or is_timely(m, today))),
            key=lambda m: m.happened_on or "",
        )
        core = core_facts + core_events
        hits = await self.hybrid_search(
            prompt, limit=relevant, min_similarity=self.relevance_threshold, exclude=[m.id for m in core]
        )
        shown = {m.id for m in core} | {hit.memory.id for hit in hits}
        recency = func.coalesce(Memory.last_used_at, Memory.created_at)
        async with self._sessionmaker() as session:
            recent_query = (
                select(Memory)
                .where(*_active(), Memory.id.not_in(shown))
                .order_by(recency.desc(), Memory.id.desc())
                .limit(recent)
            )
            recent_memories = list((await session.execute(recent_query)).scalars().all())
        await self._touch(hit.memory.id for hit in hits)
        return Selection(core, hits, recent_memories)

    async def _touch(self, ids: Iterable[int]) -> None:
        ids = list(ids)
        if ids:
            async with self._sessionmaker.begin() as session:
                await session.execute(update(Memory).where(Memory.id.in_(ids)).values(last_used_at=utcnow()))

    # -- Writes --------------------------------------------------------------------------------------------------------

    async def write(
        self,
        content: str,
        *,
        source: Source,
        kind: Kind = "fact",
        category: Category | None = None,
        happened_on: str | None = None,
        pinned: bool = False,
        conversation_id: int | None = None,
    ) -> WriteResult:
        """Store a memory, reconciling it with similar existing memories of the same kind (and categorising it, and
        dating an event, if not given). Facts are only compared with facts, events with events: an event can never
        be folded into a fact."""
        content = content.strip()
        happened_on = happened_on if parse_when(happened_on) else None
        async with self._write_lock:
            hits = await self.hybrid_search(
                content, limit=_SIMILAR_LIMIT, min_similarity=self.duplicate_threshold, kind=kind
            )
            similar = [hit.memory for hit in hits]
            undated_event = kind == "event" and happened_on is None
            if not similar and category is not None and not undated_event:
                decision = Decision(action="ADD", content=content, category=category, happened_on=happened_on)
            else:
                given = [f"Category: {category}"] if category else []
                given += [f"Date: {happened_on}"] if happened_on else []
                details = "".join(f"\n{line}" for line in given)
                existing = format_memories(similar) or "(none)"
                prompt = (
                    f"Today is {date.today():%A %Y-%m-%d}.\n\nNEW {kind}: {content}{details}\n\n"
                    f"EXISTING {kind}s:\n{existing}"
                )
                decision = (await self._reconciler.run(prompt)).output
            result = await self._apply(
                decision, content, kind, category, happened_on, similar, source, pinned, conversation_id
            )
        compared = f" · compared with {', '.join(hit.describe() for hit in hits)}" if hits else ""
        self._emit("memory", f"[{source}] {result.action} · {result.describe()}{compared}")
        return result

    async def _apply(
        self,
        decision: Decision,
        content: str,
        kind: Kind,
        category: Category | None,
        happened_on: str | None,
        similar: Sequence[Memory],
        source: Source,
        pinned: bool,
        conversation_id: int | None,
    ) -> WriteResult:
        candidates = {memory.id: memory for memory in similar}
        target = candidates.get(decision.target_id) if decision.target_id is not None else None
        action = decision.action
        if action in ("UPDATE", "DELETE") and target is None:
            action = "ADD"  # the model pointed at nothing we showed it: keep the memory rather than lose it
        if action == "DELETE" and kind == "event":
            action = "ADD"  # events are history: a new event never deletes an old one
        match action:
            case "NOOP":
                kept = target or (similar[0] if similar else None)
                if kept is not None:
                    async with self._sessionmaker.begin() as session:
                        await session.execute(
                            update(Memory)
                            .where(Memory.id == kept.id)
                            .values(last_used_at=utcnow(), pinned=kept.pinned or pinned)
                        )
                return WriteResult("NOOP", kept)
            case "DELETE":
                assert target is not None
                await self._retire([target.id])
                return WriteResult("DELETE", None, target)
            case "ADD" | "UPDATE":
                when = decision.happened_on or happened_on or (target.happened_on if target else None)
                memory = await self._insert(
                    content=(decision.content or content).strip(),
                    kind=kind,
                    category=decision.category or category or (target.category if target else "other"),
                    happened_on=when if kind == "event" else None,
                    pinned=pinned or (target.pinned if target else False),
                    source=source,
                    conversation_id=conversation_id,
                    supersedes=[target.id] if target is not None and action == "UPDATE" else [],
                )
                return WriteResult(action if target is not None else "ADD", memory, target)

    async def _insert(
        self,
        *,
        content: str,
        kind: str,
        category: str,
        happened_on: str | None,
        pinned: bool,
        source: Source,
        conversation_id: int | None,
        supersedes: Sequence[int] = (),
    ) -> Memory:
        """Insert a memory (with its embedding), retiring the ones it replaces."""
        await self._ensure_vectors()
        [vector] = await self._embedder.embed([content])
        async with self._sessionmaker.begin() as session:
            memory = Memory(
                content=content,
                kind=kind,
                category=category,
                happened_on=happened_on,
                pinned=pinned,
                source=source,
                conversation_id=conversation_id,
                embedding=to_blob(vector),
            )
            session.add(memory)
            await session.flush()
            if supersedes:
                await session.execute(update(Memory).where(Memory.id.in_(supersedes)).values(superseded_by=memory.id))
        if self._vectors is not None:
            self._vectors[memory.id] = vector
        for id_ in supersedes:
            self._forget_vector(id_)
        return memory

    async def _retire(self, ids: Sequence[int]) -> None:
        async with self._sessionmaker.begin() as session:
            await session.execute(update(Memory).where(Memory.id.in_(ids)).values(deleted_at=utcnow()))
        for id_ in ids:
            self._forget_vector(id_)

    async def forget(self, memory_id: int) -> Memory | None:
        async with self._write_lock:
            memory = await self.get(memory_id)
            if memory is None or not memory.is_active:
                return None
            await self._retire([memory_id])
        self._emit("memory", f"forgot #{memory.id}: {memory.content}")
        return memory

    async def set_pinned(self, memory_id: int, pinned: bool) -> Memory | None:
        async with self._write_lock, self._sessionmaker.begin() as session:
            memory = await session.get(Memory, memory_id)
            if memory is None or not memory.is_active:
                return None
            memory.pinned = pinned
        self._emit("memory", f"{'pinned' if pinned else 'unpinned'} #{memory.id}: {memory.content}")
        return memory

    # -- Extraction ----------------------------------------------------------------------------------------------------

    async def extract(self, conversation_id: int) -> list[WriteResult]:
        """Extract facts and events from the conversation's raw messages not processed yet, and write them."""
        async with self._extract_lock:
            messages, upto = await self._conversations.pending_messages(conversation_id)
            transcript = render_transcript(messages)
            results: list[WriteResult] = []
            if not transcript:
                self._emit("extraction", f"conversation #{conversation_id}: nothing new to extract")
            else:
                turns = transcript.count("User: ")
                self._emit("extraction", f"conversation #{conversation_id}: reading {turns} turn(s)…")
                known = format_memories(await self.list_active()) or "(nothing yet)"
                prompt = (
                    f"Today is {date.today():%A %Y-%m-%d}.\n\nALREADY KNOWN:\n{known}\n\nCONVERSATION:\n{transcript}"
                )
                extracted = (await self._extractor.run(prompt)).output.memories
                found = "; ".join(f"{m.kind}: {truncate(m.content, 70)}" for m in extracted) or "nothing worth keeping"
                self._emit("extraction", f"conversation #{conversation_id}: {len(extracted)} memories: {found}")
                for item in extracted:
                    results.append(
                        await self.write(
                            item.content,
                            source="extraction",
                            kind=item.kind,
                            category=item.category,
                            happened_on=item.happened_on,
                            pinned=item.pinned,
                            conversation_id=conversation_id,
                        )
                    )
            await self._conversations.mark_extracted(conversation_id, upto)
            return results

    async def remember_text(
        self, text: str, *, source: Source, conversation_id: int | None = None
    ) -> list[WriteResult]:
        """Store what the user asked to remember (`/remember`), letting the extractor tell facts from events, pick
        categories and resolve dates. Falls back on storing the text as a fact if the extractor finds nothing."""
        line = f"[{date.today():%Y-%m-%d %a}] User: Please remember this: {text}"
        prompt = f"Today is {date.today():%A %Y-%m-%d}.\n\nALREADY KNOWN:\n(not needed)\n\nCONVERSATION:\n{line}"
        extracted = (await self._extractor.run(prompt)).output.memories
        if not extracted:
            return [await self.write(text, source=source, conversation_id=conversation_id)]
        return [
            await self.write(
                item.content,
                source=source,
                kind=item.kind,
                category=item.category,
                happened_on=item.happened_on,
                pinned=item.pinned,
                conversation_id=conversation_id,
            )
            for item in extracted
        ]

    # -- Consolidation -------------------------------------------------------------------------------------------------

    async def consolidate(self, *, force: bool = False) -> int | None:
        """Review all memories to merge duplicates, clarify and drop contradicted facts.

        Without `force`, only runs once `consolidate_after` memories were written since the last run. Returns the
        number of changes made, or None when it didn't run.
        """
        async with self._write_lock:
            async with self._sessionmaker() as session:
                meta = await session.get(Meta, _CONSOLIDATED_UPTO)
                upto = int(meta.value) if meta else 0
                last_id = (await session.execute(select(func.coalesce(func.max(Memory.id), 0)))).scalar_one()
            written = last_id - upto
            if not force and written < self.consolidate_after:
                self._emit("consolidation", f"not needed yet ({written}/{self.consolidate_after} new memories)")
                return None
            memories = await self.list_active()
            changes = 0
            if len(memories) >= 2:
                self._emit("consolidation", f"reviewing {len(memories)} memories…")
                prompt = f"Today is {date.today():%A %Y-%m-%d}.\n\nMEMORIES:\n{format_memories(memories)}"
                plan = (await self._consolidator.run(prompt)).output
                changes = await self._apply_plan(plan, {m.id: m for m in memories})
            await self._set_meta(_CONSOLIDATED_UPTO, str(await self._max_memory_id()))
        self._emit("consolidation", f"done: {changes} change(s)" if changes else "done: memory already tidy")
        return changes

    async def _apply_plan(self, plan: ConsolidationPlan, active: dict[int, Memory]) -> int:
        """Apply a consolidation plan, skipping whatever breaks the rules: unknown ids, a memory in two changes,
        merges across kinds, removing a pinned memory or an event."""
        used: set[int] = set()

        def valid(ids: Sequence[int]) -> bool:
            return bool(ids) and all(i in active and i not in used for i in ids) and len(set(ids)) == len(ids)

        changes = 0
        for merge in plan.merges:
            if len(merge.ids) < 2 or not valid(merge.ids) or len({active[i].kind for i in merge.ids}) > 1:
                continue
            used.update(merge.ids)
            merged_memories = [active[i] for i in merge.ids]
            kind = merged_memories[0].kind
            dates = sorted(m.happened_on for m in merged_memories if m.happened_on)
            memory = await self._insert(
                content=merge.content,
                kind=kind,
                category=merge.category,
                happened_on=dates[-1] if kind == "event" and dates else None,
                pinned=any(m.pinned for m in merged_memories),
                source="consolidation",
                conversation_id=None,
                supersedes=merge.ids,
            )
            merged = ", ".join(f"#{i}" for i in merge.ids)
            self._emit("consolidation", f"merged {merged} → #{memory.id} ({_label(memory)}): {memory.content}")
            changes += 1
        for rewrite in plan.rewrites:
            old = active.get(rewrite.id)
            if old is None or not valid([rewrite.id]):
                continue
            if rewrite.content.strip() == old.content and rewrite.category == old.category:
                continue
            used.add(rewrite.id)
            memory = await self._insert(
                content=rewrite.content,
                kind=old.kind,
                category=rewrite.category,
                happened_on=old.happened_on,
                pinned=old.pinned,
                source="consolidation",
                conversation_id=old.conversation_id,
                supersedes=[old.id],
            )
            self._emit("consolidation", f"rewrote #{old.id} → #{memory.id} ({_label(memory)}): {memory.content}")
            changes += 1
        for removal in plan.removals:
            if not valid([removal.id]):
                continue
            removed = active[removal.id]
            if removed.pinned or removed.kind == "event":  # pinned: the user's call; events: history
                continue
            used.add(removal.id)
            await self._retire([removal.id])
            self._emit("consolidation", f"removed #{removal.id}: {removed.content} ({removal.reason})")
            changes += 1
        if changes:
            self._emit("memory", f"consolidation made {changes} change(s)")  # lets UIs refresh their memory list
        return changes

    async def _max_memory_id(self) -> int:
        async with self._sessionmaker() as session:
            return (await session.execute(select(func.coalesce(func.max(Memory.id), 0)))).scalar_one()

    async def _set_meta(self, key: str, value: str) -> None:
        async with self._sessionmaker.begin() as session:
            await session.merge(Meta(key=key, value=value))


def _active() -> tuple[ColumnElement[bool], ...]:
    return (Memory.superseded_by.is_(None), Memory.deleted_at.is_(None))
