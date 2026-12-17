"""The tools the agent uses to change the page.

A `@page_tool` changes `ctx.deps.state` (the `PageState` the front sent) and returns a short summary for the model.
The decorator sends the slices the tool changed to the front, as an AG-UI `STATE_DELTA` (a JSON Patch): the front
applies it, validates the result with the generated zod schema, and renders it.

Deltas, not the whole state: the model can call several tools at once, which then run concurrently, and their results
reach the front in any order. A whole state, taken when one tool ended, would undo what another tool sent in between (a
banner's would remove a swirl that started after it). A delta only touches what its tool changed.

A tool that shows something lasting (an animation) can also wait for the front to play it, with `until_front_confirms`:
the state goes to the front at once, and the tool returns once the front has confirmed, so it lasts as long on the back
as on the screen.
"""

import functools
from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import timedelta
from typing import Any, Concatenate
from uuid import uuid4

from ag_ui.core import EventType, StateDeltaEvent
from pydantic_ai import CustomEvent, FunctionToolset, RunContext, ToolReturn
from pydantic_ai.external_events import ExternalEventError, wait_for_external_event
from pydantic_ai.ui import StateDeps

from .effects import Background, Banner, BannerLevel, BannerMessage, Emoji, Font, PageState, Swirl, SwirlDuration, Theme


@dataclass
class PageDeps(StateDeps[PageState]):
    """The page state of the run (the adapter sets it from the front's), and that state as the turn started."""

    turn_start_state: PageState | None = None

    def remember_turn_start(self) -> PageState:
        """The state before this run's tools changed it: kept on first call, as the run starts."""
        if self.turn_start_state is None:
            self.turn_start_state = self.state.model_copy(deep=True)
        return self.turn_start_state


PageContext = RunContext[PageDeps]

page_toolset = FunctionToolset[PageDeps]()


@dataclass
class _Sent:
    """The page state as the running tool call last sent it to the front."""

    state: dict[str, Any]


# One per tool call: concurrent tool calls run in their own tasks, each with its own copy of the context.
_sent = ContextVar[_Sent]("_sent")


def _changes(state: PageState) -> StateDeltaEvent | None:
    """The slices of `state` that changed since this tool call last sent it, as a delta, and now count as sent."""
    sent, now = _sent.get(), state.model_dump(mode="json")
    # `add` replaces a slice that's there, and adds one an old front state lacks: `replace` would fail on it.
    delta = [
        {"op": "add", "path": f"/{key}", "value": value} for key, value in now.items() if sent.state.get(key) != value
    ]
    sent.state = now
    if not delta:
        return None
    # Validated from JSON: the patch operation models live in a private module of `ag_ui`.
    return StateDeltaEvent.model_validate({"type": EventType.STATE_DELTA, "delta": delta})


def page_tool[**P](
    func: Callable[Concatenate[PageContext, P], Awaitable[str]],
) -> Callable[Concatenate[PageContext, P], Awaitable[ToolReturn]]:
    """Register `func` as a tool, and send what it changed on the page to the front once it has run."""

    @functools.wraps(func)
    async def wrapper(ctx: PageContext, /, *args: P.args, **kwargs: P.kwargs) -> ToolReturn:
        token = _sent.set(_Sent(ctx.deps.state.model_dump(mode="json")))
        try:
            summary = await func(ctx, *args, **kwargs)
            changes = _changes(ctx.deps.state)
        finally:
            _sent.reset(token)
        return ToolReturn(return_value=summary, metadata=[changes] if changes else None)

    page_toolset.add_function(wrapper, takes_ctx=True)
    return wrapper


@dataclass(kw_only=True)
class PageChanges(CustomEvent):
    """Changes to the page state, sent while a tool still runs. The AG-UI stream passes its payload through as it is."""

    delta: StateDeltaEvent

    def to_payload(self) -> Any:
        return self.delta


async def until_front_confirms(
    ctx: PageContext, name: str, show: Callable[[str], None], *, wait_at_most: timedelta
) -> bool:
    """Show something on the page now, and wait until the front confirms it is done with it.

    `show(token)` changes `ctx.deps.state`, putting the token where the front finds it. The state goes to the front at
    once, and the front posts the token to `POST /api/events/{token}` when it's done. Returns `True` then, or `False`
    after `wait_at_most` (a closed or hidden tab).
    """

    async def start(token: str) -> None:
        show(token)
        if (changes := _changes(ctx.deps.state)) is not None:
            await ctx.emit(PageChanges(delta=changes))

    try:
        await wait_for_external_event(name, ask=start, timeout=wait_at_most)
    except ExternalEventError:
        return False
    return True


@page_tool
async def set_background(ctx: PageContext, background: Background) -> str:
    """Change the background of the page.

    Args:
        background: A solid color, or a linear or radial gradient.
    """
    ctx.deps.state.background = background
    return "The background was updated."


@page_tool
async def set_theme(ctx: PageContext, theme: Theme) -> str:
    """Change the color scheme (light or dark) and the accent color, used by the chat panel and the banner.

    Args:
        theme: The new theme. Repeat the current values of the fields you don't change.
    """
    ctx.deps.state.theme = theme
    return "The theme was updated."


@page_tool
async def set_font(ctx: PageContext, font: Font) -> str:
    """Change the font family and base size of the whole page.

    Args:
        font: The new font. Repeat the current values of the fields you don't change.
    """
    ctx.deps.state.font = font
    return "The font was updated."


@page_tool
async def show_banner(ctx: PageContext, message: BannerMessage, level: BannerLevel) -> str:
    """Show a message in a banner at the top of the page, replacing any banner already shown.

    Args:
        message: The text of the banner.
        level: How the banner looks: `info`, `success` or `warning`.
    """
    ctx.deps.state.banner = Banner(id=str(uuid4()), message=message, level=level)
    return "The banner is shown."


SWIRL_GRACE = timedelta(seconds=5)
"""How long past its duration a swirl waits for the front, for the network and a busy browser."""


@page_tool
async def swirl_emoji(ctx: PageContext, emoji: Emoji, duration_ms: SwirlDuration = 2400) -> str:
    """Make a big emoji swirl in the middle of the page, then disappear. Returns once it's gone from the screen.

    Use it to react, celebrate or set a mood, on its own or along with other changes.

    Args:
        emoji: The emoji, such as 🎉, 🌅 or 🦄.
        duration_ms: How long it lasts, from 500 (a quick flash) to 10000 (a slow, lingering spin). 2400 by default.
    """

    def show(token: str) -> None:
        # The swirl's id is the token: the front posts it back once the animation has ended.
        ctx.deps.state.swirl = Swirl(id=token, emoji=emoji, duration_ms=duration_ms)

    try:
        wait_at_most = timedelta(milliseconds=duration_ms) + SWIRL_GRACE
        played = await until_front_confirms(ctx, "swirl", show, wait_at_most=wait_at_most)
    finally:
        # It's over, whatever happened: the changes sent with the result clear it.
        ctx.deps.state.swirl = None
    if played:
        return f"{emoji} swirled across the page for {duration_ms / 1000:g} s, and is gone."
    return f"{emoji} was sent to the page, but the page didn't confirm it played (the tab may be hidden or closed)."


@page_tool
async def reset_page(ctx: PageContext) -> str:
    """Undo every change: the page goes back to its default look, and the banner is removed."""
    ctx.deps.state = PageState()
    return "The page was reset."
