"""Shared agent-identity glue for MCP tools (write paths + transport).

Turns registry/identity errors into JSON-RPC errors with a stable
``data.code`` so a session can react (e.g. stop on ``agent_fenced``).
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from mem_mcp.agents.identity import AgentIdentity, normalize_recipient
from mem_mcp.agents.inbox import stamp
from mem_mcp.agents.registry import AgentIdentityError, resolve_token
from mem_mcp.db import tenant_tx
from mem_mcp.mcp.errors import JsonRpcError

if TYPE_CHECKING:
    from mem_mcp.mcp.tools._base import ToolContext
    from mem_mcp.mcp.tools.write import MemoryWriteInput


def agent_error(exc: AgentIdentityError) -> JsonRpcError:
    return JsonRpcError(-32602, exc.message, data={"code": exc.code, "message": exc.message})


async def resolve_agent(ctx: ToolContext, token: str) -> AgentIdentity:
    try:
        async with tenant_tx(ctx.db_pool, ctx.tenant_id) as conn:
            return await resolve_token(conn, tenant_id=ctx.tenant_id, token=token)
    except AgentIdentityError as exc:
        raise agent_error(exc) from exc


async def stamp_agent_message(ctx: ToolContext, inp: MemoryWriteInput) -> MemoryWriteInput:
    """Verify ``inp.agent`` and return a copy whose metadata carries the
    server-written sender/recipients, team pinned to the agent's team, and
    the raw ``agent``/``to`` fields cleared (they are never stored as given)."""
    assert inp.agent is not None
    ident = await resolve_agent(ctx, inp.agent)
    if inp.team_id is not None and inp.team_id != ident.team_id:
        raise JsonRpcError(
            -32602,
            f"agent {ident.agent_id} belongs to team {ident.team_id}; "
            "omit team_id or pass that team",
            data={"code": "agent_team_mismatch"},
        )
    recipients: list[str] = []
    for raw in inp.to or []:
        try:
            recipients.append(normalize_recipient(raw, project=ident.project))
        except ValueError as exc:
            raise JsonRpcError(-32602, str(exc), data={"code": "agent_recipient_invalid"}) from exc
    metadata: dict[str, Any] = stamp(inp.metadata, ident, recipients)
    return inp.model_copy(
        update={"metadata": metadata, "team_id": ident.team_id, "agent": None, "to": None}
    )


WRITE_TOOLS = frozenset({"memory_write", "memory_write_async", "memory_write_batch"})


def token_from_args(tool_name: str, args: dict[str, Any]) -> str | None:
    """The agent token a write call carried, if any (first one for a batch)."""
    if tool_name not in WRITE_TOOLS:
        return None
    token = args.get("agent")
    if isinstance(token, str):
        return token
    if tool_name == "memory_write_batch":
        for entry in args.get("memories") or []:
            if isinstance(entry, dict) and isinstance(entry.get("agent"), str):
                return str(entry["agent"])
    return None


async def inbox_for_call(
    ctx: ToolContext, tool_name: str, args: dict[str, Any]
) -> dict[str, Any] | None:
    """Claim the caller's new messages after a successful write that carried
    an agent token. None when the call is not an agent write. Never raises for
    identity problems: the write itself already validated the token."""
    from mem_mcp.agents.inbox import claim

    token = token_from_args(tool_name, args)
    if token is None:
        return None
    async with tenant_tx(ctx.db_pool, ctx.tenant_id) as conn:
        try:
            ident = await resolve_token(conn, tenant_id=ctx.tenant_id, token=token)
        except AgentIdentityError:
            return None
        return await claim(conn, ident)
