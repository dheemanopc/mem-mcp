"""agent_register — get, resume or take over an agent identity; returns the inbox.

See mem_mcp.agents.registry for the semantics and migration 0046 for why.
"""

from __future__ import annotations

from typing import Any, ClassVar, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator

from mem_mcp.agents import inbox as agent_inbox
from mem_mcp.agents.identity import is_valid_project, is_valid_role
from mem_mcp.agents.registry import AgentIdentityError, assume_existing, register_new
from mem_mcp.db import tenant_tx
from mem_mcp.mcp.errors import JsonRpcError
from mem_mcp.mcp.tool_descriptions import TOOL_DESCRIPTIONS
from mem_mcp.mcp.tools._agent_common import agent_error
from mem_mcp.mcp.tools._base import BaseTool, ToolContext


class AgentRegisterInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    project: str | None = Field(default=None, max_length=64)
    role: str | None = Field(default=None, max_length=32)
    team_id: UUID | None = None
    ephemeral: bool = False
    resume: str | None = Field(default=None, max_length=120)
    takeover: str | None = Field(default=None, max_length=120)
    reason: str | None = Field(default=None, max_length=500)

    @model_validator(mode="after")
    def _validate_shape(self) -> AgentRegisterInput:
        if self.resume is not None and self.takeover is not None:
            raise ValueError("pass resume or takeover, not both")
        if self.resume is None and self.takeover is None:
            if self.project is None or self.role is None:
                raise ValueError("a new identity needs project and role")
            if not is_valid_project(self.project):
                raise ValueError("project: lowercase letters, digits and '-', e.g. agent-edge")
            if not is_valid_role(self.role):
                raise ValueError("role: lowercase letters, digits and '-', e.g. pm or worker")
        elif self.project is not None or self.role is not None or self.ephemeral:
            raise ValueError(
                "resume/takeover name the full agent id; do not also pass project, role "
                "or ephemeral"
            )
        return self


class AgentRegisterOutput(BaseModel):
    agent_id: str
    token: str
    generation: int
    kind: Literal["register", "resume", "takeover"]
    team_id: UUID
    ephemeral: bool
    inbox: dict[str, Any]
    recent: list[dict[str, Any]]
    request_id: str


class AgentRegisterTool(BaseTool):
    name: ClassVar[str] = "agent_register"
    description: ClassVar[str] = TOOL_DESCRIPTIONS["agent_register"]
    required_scope: ClassVar[str] = "memory.write"
    InputModel: ClassVar[type[BaseModel]] = AgentRegisterInput
    OutputModel: ClassVar[type[BaseModel]] = AgentRegisterOutput

    async def __call__(self, ctx: ToolContext, inp: BaseModel) -> BaseModel:
        assert isinstance(inp, AgentRegisterInput)
        async with tenant_tx(ctx.db_pool, ctx.tenant_id) as conn:
            try:
                kind: Literal["register", "resume", "takeover"]
                if inp.resume is not None or inp.takeover is not None:
                    assumed: Literal["resume", "takeover"] = (
                        "resume" if inp.resume is not None else "takeover"
                    )
                    kind = assumed
                    ident = await assume_existing(
                        conn,
                        tenant_id=ctx.tenant_id,
                        agent_id=inp.resume or inp.takeover or "",
                        kind=assumed,
                        reason=inp.reason,
                    )
                else:
                    kind = "register"
                    team_id = await self._resolve_team(conn, ctx, inp.team_id)
                    assert inp.project is not None and inp.role is not None
                    ident = await register_new(
                        conn,
                        tenant_id=ctx.tenant_id,
                        team_id=team_id,
                        project=inp.project,
                        role=inp.role,
                        ephemeral=inp.ephemeral,
                    )
            except AgentIdentityError as exc:
                raise agent_error(exc) from exc

            recent = await agent_inbox.recent_delivered(conn, ident) if kind != "register" else []
            pending = await agent_inbox.claim(conn, ident)

        return AgentRegisterOutput(
            agent_id=ident.agent_id,
            token=ident.token,
            generation=ident.generation,
            kind=kind,
            team_id=ident.team_id,
            ephemeral=ident.ephemeral,
            inbox=pending,
            recent=recent,
            request_id=ctx.request_id,
        )

    @staticmethod
    async def _resolve_team(conn: Any, ctx: ToolContext, team_id: UUID | None) -> UUID:
        if team_id is None:
            default: UUID | None = await conn.fetchval(
                """
                SELECT default_team_id FROM tenant_identities
                 WHERE tenant_id = $1 AND is_primary = true LIMIT 1
                """,
                ctx.tenant_id,
            )
            if default is None:
                raise JsonRpcError(
                    -32602,
                    "no team_id and caller has no default team; pass team_id",
                    data={"code": "agent_team_required"},
                )
            return default
        # teams RLS only shows teams the caller can see.
        visible = await conn.fetchval("SELECT 1 FROM teams WHERE id = $1", team_id)
        if visible is None:
            raise JsonRpcError(
                -32602, "team not found or not accessible", data={"code": "agent_team_invalid"}
            )
        return team_id
