from pathlib import Path

import click
import uvicorn

from .effects import PageState
from .zod import emit_zod


@click.group()
def app() -> None:
    """An agent that changes a web page from the backend."""


@app.command()
@click.option("--host", default="127.0.0.1", show_default=True)
@click.option("--port", default=8000, show_default=True)
@click.option("--reload", is_flag=True, help="Restart when the code changes.")
def serve(host: str, port: int, reload: bool) -> None:
    """Serve the AG-UI endpoint at /api/agent (the model is `PAGE_AGENT_MODEL`)."""
    uvicorn.run(
        "radium226.page_agent.app:create_app_from_env",
        factory=True,
        host=host,
        port=port,
        reload=reload,
        reload_dirs=[str(Path(__file__).parent)] if reload else None,
    )


@app.command()
@click.argument("output", type=click.Path(dir_okay=False, writable=True, path_type=Path))
def codegen(output: Path) -> None:
    """Write the zod schemas of the page state to OUTPUT."""
    content = emit_zod(PageState)
    if output.exists() and output.read_text() == content:
        click.echo(f"{output} is up to date", err=True)
        return
    output.parent.mkdir(parents=True, exist_ok=True)
    # Written aside, then renamed over it: killed halfway (`mise run dev` runs this as it starts), the old file stays.
    partial = output.with_name(f".{output.name}.partial")
    partial.write_text(content)
    partial.replace(output)
    click.echo(f"Wrote {output}", err=True)
