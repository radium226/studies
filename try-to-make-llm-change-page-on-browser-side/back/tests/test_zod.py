from pathlib import Path
from typing import Annotated, Literal

import pytest
from pydantic import BaseModel, Field

from radium226.page_agent.effects import PageState
from radium226.page_agent.zod import UnsupportedSchemaError, emit_zod

GENERATED = Path(__file__).parents[2] / "front" / "src" / "generated" / "page-state.ts"


def test_the_front_schemas_are_up_to_date() -> None:
    assert GENERATED.read_text() == emit_zod(PageState), "Run `mise run codegen`."


class Leaf(BaseModel):
    name: Annotated[str, Field(min_length=1)]
    size: Annotated[float, Field(gt=0)] = 1.0


class Root(BaseModel):
    leaf: Leaf | None = None
    tags: list[Literal["a", "b"]]
    flag: bool


def test_a_definition_is_declared_before_it_is_used() -> None:
    output = emit_zod(Root)

    assert output.index("export const LeafSchema") < output.index("export const RootSchema")
    assert "leaf: LeafSchema.nullable().default(null)," in output
    assert 'tags: z.array(z.enum(["a", "b"])),' in output
    assert "size: z.number().gt(0).default(1.0)," in output


class Unsupported(BaseModel):
    anything: dict[str, int]


def test_an_unsupported_schema_raises() -> None:
    with pytest.raises(UnsupportedSchemaError):
        emit_zod(Unsupported)
