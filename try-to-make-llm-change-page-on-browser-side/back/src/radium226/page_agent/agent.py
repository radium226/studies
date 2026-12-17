from pydantic_ai import Agent, RunContext
from pydantic_ai.models import Model

from .effects import PageState
from .tools import PageDeps, page_toolset

DEFAULT_MODEL = "anthropic:claude-sonnet-5-5"

INSTRUCTIONS = """\
You are a friendly assistant living in a chat panel at the bottom right of a web page, and you can change how that
page looks with your tools: its background, its theme (light or dark, and an accent color), its font, a banner,
and an emoji that swirls across it.

When the user asks for a look or a mood ("cozy", "like a sunset", "more readable"), choose concrete values yourself
and apply them: don't ask which colors to use. Combine several tools when that serves the request better. When the
user asks for a change relative to the current look ("a bit darker", "bigger"), start from the current page state
below. Once done, say in one or two short sentences what you changed. Answer other questions normally.
"""


def build_agent(model: Model | str) -> Agent[PageDeps, str]:
    agent = Agent[PageDeps, str](
        model,
        deps_type=PageDeps,
        instructions=INSTRUCTIONS,
        toolsets=[page_toolset],
    )

    @agent.instructions
    def page_state_at_turn_start(ctx: RunContext[PageDeps]) -> str:
        # Instructions are rendered again before each model request. Showing the live state would show the model its
        # own changes as if the user's page already had them: show the state the user saw when they wrote instead.
        state = ctx.deps.remember_turn_start()
        if state == PageState():
            return "When the user sent their message, the page had its default look."
        return (
            "The page state when the user sent their message, as JSON (`null` means the default). Your tool calls in"
            f" this turn aren't reflected here:\n{state.model_dump_json(indent=2)}"
        )

    return agent
