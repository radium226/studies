"""The effects the agent can have on the page.

Each effect is a typed slice of `PageState`. The backend owns these models: `mise run codegen` turns them into zod
schemas in `front/src/generated/page-state.ts`, and the front has one renderer per slice (see `front/src/effects/`).

To add an effect:
1. Define its model here and add an optional slice for it to `PageState`.
2. Add a `@page_tool` that sets it, in `tools.py`.
3. Run `mise run codegen`, then add its renderer to `front/src/effects/index.tsx` (TypeScript fails until you do).
"""

from typing import Annotated, Literal

from pydantic import AfterValidator, BaseModel, ConfigDict, Field

type HexColor = Annotated[
    str,
    Field(pattern=r"^#[0-9a-fA-F]{6}$", description="A color, as `#rrggbb`.", examples=["#1e3a8a"]),
]


class _Effect(BaseModel):
    model_config = ConfigDict(extra="forbid")


# --- Background ------------------------------------------------------------------------------------------------------


class SolidBackground(_Effect):
    """A single color."""

    kind: Literal["solid"]
    color: HexColor


class LinearGradientBackground(_Effect):
    """Colors blended along a straight line."""

    kind: Literal["linear-gradient"]
    angle_deg: Annotated[int, Field(ge=0, le=360, description="0 goes upward, 90 to the right.")] = 180
    colors: Annotated[list[HexColor], Field(min_length=2, max_length=6)]


class RadialGradientBackground(_Effect):
    """Colors blended outward from the center."""

    kind: Literal["radial-gradient"]
    shape: Literal["circle", "ellipse"] = "ellipse"
    colors: Annotated[list[HexColor], Field(min_length=2, max_length=6)]


type Background = Annotated[
    SolidBackground | LinearGradientBackground | RadialGradientBackground,
    Field(discriminator="kind"),
]


# --- Theme -----------------------------------------------------------------------------------------------------------


class Theme(_Effect):
    """The color scheme of the page and of the chat panel."""

    mode: Literal["light", "dark"]
    accent: HexColor


# --- Font ------------------------------------------------------------------------------------------------------------


class Font(_Effect):
    """The typography of the whole page."""

    family: Literal["system", "serif", "mono", "rounded", "handwritten"]
    size_px: Annotated[int, Field(ge=12, le=24, description="The base font size.")] = 16


# --- Banner ----------------------------------------------------------------------------------------------------------


type BannerLevel = Literal["info", "success", "warning"]
type BannerMessage = Annotated[str, Field(min_length=1, max_length=200)]


class Banner(_Effect):
    """A message shown at the top of the page until the user dismisses it."""

    id: str = Field(description="Set by the server, so that the front can tell two banners apart.")
    message: BannerMessage
    level: BannerLevel


# --- Swirl -----------------------------------------------------------------------------------------------------------


def _is_emoji(value: str) -> str:
    # Checked here, not in the JSON Schema: zod counts UTF-16 units and Python code points, so a `maxLength` would
    # disagree on long emoji (families, flags…). The front trusts the back for it.
    if any(character.isascii() and character.isalnum() for character in value):
        raise ValueError("an emoji, not text")
    if len(value.encode("utf-16-le")) > 2 * 16:
        raise ValueError("one emoji (at most 16 UTF-16 code units)")
    return value


type Emoji = Annotated[str, Field(min_length=1, description="A single emoji."), AfterValidator(_is_emoji)]


type SwirlDuration = Annotated[
    int, Field(ge=500, le=10_000, description="How long the swirl lasts, in milliseconds, from appearing to gone.")
]


class Swirl(_Effect):
    """An emoji that swirls in the middle of the page, then disappears. The tool waits for the front to play it."""

    id: str = Field(
        description="Set by the server, so that the same emoji twice swirls twice. The front posts it to"
        " `/api/events/{id}` once the swirl has played: the tool waits for it."
    )
    emoji: Emoji
    duration_ms: SwirlDuration = 2400


# --- The page --------------------------------------------------------------------------------------------------------


class PageState(BaseModel):
    """Everything the agent has changed on the page. A `null` slice means the page's default."""

    background: Background | None = None
    theme: Theme | None = None
    font: Font | None = None
    banner: Banner | None = None
    swirl: Swirl | None = None
