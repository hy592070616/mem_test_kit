"""Runtime assembly helpers for the Agent Memory bench backend.

Everything in this module runs in the AM venv only: the lazy
``jiuwen_memory`` symbol loader (``load_symbols``) and the best-effort
provenance probe of the ``/opt/agent-memory`` checkout (``am_commit_info``).
Kept apart from ``am_config.py`` (which must stay import-free of
``jiuwen_memory`` so the kit venv can unit-test it) and from
``agent_memory.py`` (which must stay under the 600-line prod ratchet).
"""

from __future__ import annotations

import subprocess
from dataclasses import dataclass
from typing import Any


@dataclass
class AMSymbols:
    """jiuwen_memory symbols injected at runtime (Any-typed for the kit venv)."""

    Scope: Any
    Context: Any
    Role: Any
    DeleteMode: Any
    SpaceSpec: Any
    internal_context: Any
    dev_authenticator_cls: Any


def am_commit_info() -> dict[str, Any]:
    """Best-effort provenance for the /opt/agent-memory checkout."""
    try:
        commit = subprocess.run(  # noqa: S603
            ["git", "-C", "/opt/agent-memory", "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        dirty = subprocess.run(  # noqa: S603
            ["git", "-C", "/opt/agent-memory", "status", "--porcelain"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        lines = [ln for ln in dirty.stdout.splitlines() if ln.strip()]
        return {
            "am_commit": commit.stdout.strip(),
            "am_dirty_files": len(lines),
            "am_dirty_sample": lines[:5],
        }
    except (OSError, subprocess.SubprocessError):
        return {"am_commit": "", "am_dirty_files": -1, "am_dirty_sample": []}


def load_symbols() -> AMSymbols:
    """Import jiuwen_memory symbols (AM venv only)."""
    from jiuwen_memory.api import DeleteMode
    from jiuwen_memory.common.security import internal_context
    from jiuwen_memory.common.security.authentication.authentication_impl import (
        dev_authenticator,
    )
    from jiuwen_memory.common.security.types import Role
    from jiuwen_memory.common.type_def import Context, Scope
    from jiuwen_memory.control import SpaceSpec

    return AMSymbols(
        Scope=Scope,
        Context=Context,
        Role=Role,
        DeleteMode=DeleteMode,
        SpaceSpec=SpaceSpec,
        internal_context=internal_context,
        dev_authenticator_cls=dev_authenticator.DevAuthenticator,
    )


__all__ = ["AMSymbols", "am_commit_info", "load_symbols"]
