"""The tool registry: every tool's schema, permission, timeout and budget.

``invoke`` is the only way a tool runs, so the four declarations are enforced
in one place. Two things here are stronger than a convention:

* a tool runs inside a transaction Postgres itself holds ``READ ONLY``, so a
  tool that tried to write would fail rather than succeed quietly;
* the agent holds a fixed set of permissions, and a tool that needs another is
  refused, whatever chose it.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import Any, Final

from pydantic import BaseModel, ValidationError
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from nemesis.agent.contracts import AgentFailureError
from nemesis.db.session import session_scope
from nemesis.observability.metrics import Dependency
from nemesis.tenancy.context import tenant_scope

#: What the agent may do. Reading complaints, and nothing else.
AGENT_PERMISSIONS: Final = frozenset({"complaints:read"})

ToolFn = Callable[[AsyncSession, "ToolContext", Any], Awaitable[BaseModel]]


@dataclass(frozen=True, slots=True)
class ToolContext:
    """Bound by the server. None of it is ever offered to the model."""

    tenant_id: uuid.UUID
    complaint_id: uuid.UUID


@dataclass(frozen=True, slots=True)
class ToolSpec:
    name: str
    args: type[BaseModel]
    result: type[BaseModel]
    permission: str
    timeout_seconds: float
    #: Calls allowed in one investigation.
    max_calls: int
    run: ToolFn


_TOOLS: dict[str, ToolSpec] = {}


def register(spec: ToolSpec) -> ToolSpec:
    if spec.name in _TOOLS:
        raise ValueError(f"tool {spec.name!r} is already registered")
    if spec.permission not in AGENT_PERMISSIONS:
        raise ValueError(f"tool {spec.name!r} needs {spec.permission!r}, which the agent lacks")
    _TOOLS[spec.name] = spec
    return spec


def tool(name: str) -> ToolSpec:
    from nemesis.agent import tools as _tools  # noqa: F401 — registers on import

    return _TOOLS[name]


def tools() -> tuple[ToolSpec, ...]:
    from nemesis.agent import tools as _tools  # noqa: F401 — registers on import

    return tuple(_TOOLS.values())


async def invoke(
    spec: ToolSpec,
    context: ToolContext,
    arguments: Mapping[str, Any],
    *,
    calls_so_far: int,
    remaining_seconds: float,
) -> dict[str, Any]:
    """Run one tool, or raise ``AgentFailureError`` saying which limit it hit."""
    database = Dependency.DATABASE.value
    if spec.permission not in AGENT_PERMISSIONS:
        raise AgentFailureError("tool_not_permitted", dependency=database)
    if calls_so_far >= spec.max_calls:
        raise AgentFailureError("tool_budget_spent", dependency=database)
    try:
        args = spec.args.model_validate(dict(arguments))
    except ValidationError as exc:
        raise AgentFailureError("tool_arguments_invalid", dependency=database) from exc

    timeout = min(spec.timeout_seconds, remaining_seconds)
    if timeout <= 0:
        raise AgentFailureError("run_budget_spent", dependency=Dependency.OLLAMA.value)
    try:
        async with asyncio.timeout(timeout):
            with tenant_scope(context.tenant_id):
                async with session_scope() as session:
                    await session.execute(text("SET TRANSACTION READ ONLY"))
                    result = await spec.run(session, context, args)
    except TimeoutError as exc:
        raise AgentFailureError("tool_timeout", dependency=database) from exc
    except Exception as exc:
        raise AgentFailureError("tool_error", dependency=database, detail=repr(exc)) from exc
    return spec.result.model_validate(result).model_dump(mode="json")
