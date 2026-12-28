"""The transport attaches the agent inbox to write responses (migration 0046).

DB-free: the inbox claim is patched. The claim itself is covered against real
PG in tests/integration/test_agent_inbox.py.
"""

from __future__ import annotations

import json
from typing import Any, ClassVar
from unittest.mock import MagicMock
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import BaseModel, ConfigDict

from mem_mcp.auth.middleware import TenantContext
from mem_mcp.mcp.registry import ToolRegistry
from mem_mcp.mcp.tools._agent_common import token_from_args
from mem_mcp.mcp.tools._base import BaseTool, ToolContext
from mem_mcp.mcp.transport import make_mcp_router

INBOX = {
    "agent_id": "agent-edge/pm/1",
    "messages": [{"id": "m1", "from": "agent-edge/worker/1", "content": "numbers attached"}],
    "more": 0,
}


class _In(BaseModel):
    model_config = ConfigDict(extra="forbid")
    content: str
    agent: str | None = None


class _Out(BaseModel):
    id: str


class _FakeWrite(BaseTool):
    name: ClassVar[str] = "memory_write"
    description: ClassVar[str] = "fake write"
    required_scope: ClassVar[str] = "memory.write"
    InputModel: ClassVar[type[BaseModel]] = _In
    OutputModel: ClassVar[type[BaseModel]] = _Out

    async def __call__(self, ctx: ToolContext, inp: BaseModel) -> BaseModel:
        return _Out(id="w1")


def _client() -> TestClient:
    from mem_mcp.audit.logger import NoopAuditLogger
    from mem_mcp.mcp.tools._deps import NoopQuotas, ToolDeps

    registry = ToolRegistry()
    registry.register(_FakeWrite)  # type: ignore[arg-type]  # reason: test tool class, not a BaseTool instance
    app = FastAPI()
    deps = ToolDeps(embeddings=MagicMock(), audit=NoopAuditLogger(), quotas=NoopQuotas())
    app.include_router(make_mcp_router(registry=registry, db_pool=MagicMock(), deps=deps))

    @app.middleware("http")
    async def _inject(request, call_next):  # type: ignore[no-untyped-def]  # reason: starlette middleware signature
        request.state.tenant_ctx = TenantContext(
            tenant_id=uuid4(),
            identity_id=uuid4(),
            client_id="c",
            scopes=frozenset({"memory.read", "memory.write"}),
        )
        return await call_next(request)

    return TestClient(app)


def _call(client: TestClient, args: dict[str, Any]) -> dict[str, Any]:
    resp = client.post(
        "/mcp",
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "memory_write", "arguments": args},
        },
    )
    assert resp.status_code == 200
    return resp.json()["result"]


def test_write_with_agent_token_carries_inbox_and_a_salient_line(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def fake(ctx: Any, tool: str, args: dict[str, Any]) -> dict[str, Any]:
        assert (tool, args["agent"]) == ("memory_write", "agent-edge/pm/1#1")
        return INBOX

    monkeypatch.setattr("mem_mcp.mcp.tools._agent_common.inbox_for_call", fake)
    result = _call(_client(), {"content": "x", "agent": "agent-edge/pm/1#1"})

    body = json.loads(result["content"][0]["text"])
    assert body["id"] == "w1"
    assert body["inbox"] == INBOX
    lines = [c["text"] for c in result["content"][1:]]
    assert any("1 new message(s) for agent-edge/pm/1 from agent-edge/worker/1" in t for t in lines)


def test_empty_inbox_adds_no_line(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake(ctx: Any, tool: str, args: dict[str, Any]) -> dict[str, Any]:
        return {"agent_id": "agent-edge/pm/1", "messages": [], "more": 0}

    monkeypatch.setattr("mem_mcp.mcp.tools._agent_common.inbox_for_call", fake)
    result = _call(_client(), {"content": "x", "agent": "agent-edge/pm/1#1"})
    assert not any("new message" in c["text"] for c in result["content"])


def test_inbox_failure_never_breaks_the_write(monkeypatch: pytest.MonkeyPatch) -> None:
    async def boom(ctx: Any, tool: str, args: dict[str, Any]) -> dict[str, Any]:
        raise RuntimeError("db down")

    monkeypatch.setattr("mem_mcp.mcp.tools._agent_common.inbox_for_call", boom)
    result = _call(_client(), {"content": "x", "agent": "agent-edge/pm/1#1"})
    assert result["isError"] is False
    assert json.loads(result["content"][0]["text"])["id"] == "w1"


class TestTokenFromArgs:
    def test_single_write(self) -> None:
        assert token_from_args("memory_write", {"agent": "a/b/1#1"}) == "a/b/1#1"

    def test_async_write(self) -> None:
        assert token_from_args("memory_write_async", {"agent": "a/b/1#1"}) == "a/b/1#1"

    def test_batch_uses_first_entry_with_a_token(self) -> None:
        args = {"memories": [{"content": "x"}, {"content": "y", "agent": "a/b/2#1"}]}
        assert token_from_args("memory_write_batch", args) == "a/b/2#1"

    def test_reads_and_unregistered_writes_carry_none(self) -> None:
        assert token_from_args("memory_search", {"agent": "a/b/1#1"}) is None
        assert token_from_args("memory_write", {"content": "x"}) is None
