import os
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import TypedDict

from pydantic_ai import Agent
from pydantic_ai.exceptions import UserError
from pydantic_ai.external_events import resolve_external_event
from pydantic_ai.ui.ag_ui import AGUIAdapter
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from .agent import DEFAULT_MODEL, build_agent
from .effects import PageState
from .store import SQLiteConversationStore
from .tools import PageDeps

DEFAULT_DATABASE = Path.home() / ".local" / "share" / "radium226-page-agent" / "conversations.db"


class _State(TypedDict):
    store: SQLiteConversationStore


def create_app(agent: Agent[PageDeps, str], *, database: Path) -> Starlette:
    @asynccontextmanager
    async def lifespan(_: Starlette) -> AsyncGenerator[_State]:
        async with SQLiteConversationStore.open(database) as store:
            yield {"store": store}

    async def run_agent(request: Request) -> Response:
        # The conversation is stored under the AG-UI `threadId`: the front only sends its new turn, and the page
        # state, which the adapter validates into `deps.state`.
        return await AGUIAdapter.dispatch_request(
            request,
            agent=agent,
            deps=PageDeps(state=PageState()),
            manage_message_history="server",
            conversation_store=request.state.store,
        )

    async def thread_messages(request: Request) -> Response:
        """The stored conversation as AG-UI messages, for the front to show after a reload."""
        store: SQLiteConversationStore = request.state.store
        conversation = await store.load(request.path_params["thread_id"])
        if conversation is None:
            return JSONResponse({"detail": "Thread not found."}, status_code=404)
        messages = AGUIAdapter.dump_messages(conversation.messages)
        return JSONResponse([message.model_dump(mode="json", by_alias=True, exclude_none=True) for message in messages])

    async def resolve_event(request: Request) -> Response:
        """Ends a tool's wait for the front (see `until_front_confirms`), with the JSON body as its payload."""
        payload = await request.json() if await request.body() else None
        try:
            resolve_external_event(request.path_params["token"], payload)
        except UserError:
            # Unknown, or already over: resolved, timed out, or its run was stopped.
            return JSONResponse({"detail": "No tool is waiting for this event."}, status_code=404)
        return Response(status_code=204)

    async def health(_: Request) -> Response:
        return JSONResponse({"status": "ok"})

    return Starlette(
        routes=[
            Route("/api/agent", run_agent, methods=["POST"]),
            Route("/api/threads/{thread_id}/messages", thread_messages, methods=["GET"]),
            Route("/api/events/{token}", resolve_event, methods=["POST"]),
            Route("/api/health", health, methods=["GET"]),
        ],
        lifespan=lifespan,
    )


def create_app_from_env() -> Starlette:
    """The app `uvicorn` serves: the model is `PAGE_AGENT_MODEL`, the SQLite file `PAGE_AGENT_DATABASE`."""
    return create_app(
        build_agent(os.environ.get("PAGE_AGENT_MODEL", DEFAULT_MODEL)),
        database=Path(os.environ.get("PAGE_AGENT_DATABASE", DEFAULT_DATABASE)),
    )
