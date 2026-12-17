"""The BoxLite micro-VM the agent's coding tools (and the user's `!` commands) run in.

One box per app run: it boots at startup with the app's own project folder mounted read-only at
`/workspace/self`, and is destroyed on exit.
"""

from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from pathlib import Path

import boxlite
from pydantic_ai.workspaces import Workspace
from pydantic_ai_harness.boxlite_sandbox import BoxLiteSandbox, BoxLiteSandboxBackend

BOX_IMAGE = "python:3.13-slim"

SELF_MOUNT_DIR = "self"
"""Where the project folder is mounted, relative to the box's working directory (`/workspace`).

It's mounted below `/workspace` rather than on it: `/workspace` must stay writable, because Coder spills large tool
outputs under `/workspace/.pydantic-ai-harness/`. A writable overlay on top of the mount isn't possible: overlayfs
can't copy files up from BoxLite's virtiofs (`failed to retrieve lower fileattr`, EOPNOTSUPP)."""


def find_project_dir() -> Path:
    """The folder holding this app's `pyproject.toml` (src/radium226/chat/box.py -> the project root)."""
    for parent in Path(__file__).resolve().parents:
        if (parent / "pyproject.toml").exists():
            return parent
    raise RuntimeError("Unable to find the project folder (no pyproject.toml above this file)")


@asynccontextmanager
async def open_self_box(project_dir: Path, *, jailer: bool = False) -> AsyncGenerator[BoxLiteSandboxBackend]:
    """Boot a BoxLite micro-VM with `project_dir` mounted read-only, and destroy it on exit.

    The jailer wraps BoxLite's host-side shim in bwrap + seccomp, on top of the VM boundary. It fails to exec the
    shim on some hosts (`bwrap: execvp ...: Permission denied`), hence opt-in.
    """
    security = boxlite.SecurityOptions(jailer_enabled=jailer, seccomp_enabled=jailer)
    backend = BoxLiteSandboxBackend(
        image=BOX_IMAGE,
        box_options={
            "advanced": boxlite.AdvancedBoxOptions(security=security),
            # (host path, guest path, read-only)
            "volumes": [(str(project_dir), f"/workspace/{SELF_MOUNT_DIR}", True)],
        },
    )
    try:
        await Workspace(backend).working_dir()  # Boot the box now rather than on the first tool call
        yield backend
    finally:
        if (ref := backend.ref) is not None:
            await BoxLiteSandbox().destroy(ref)
