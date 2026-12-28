"""Agent identities + inbox: two-way messaging between agent sessions (migration 0046).

How it behaves, as a reader of these tests should learn it:
  - agent_register hands out <project>/<role>/<instance>; the SERVER numbers
    instances, ephemeral (test) sessions get t1, t2, ...
  - a write with agent=<token> and to=... becomes a message; the server stamps
    metadata.agent_msg with the verified sender.
  - the recipient gets the message, once, in the response of its own next
    write (inbox_for_call is what the transport runs after a write).
  - resume / takeover bump the generation; the old token is fenced.

Real PG; skips cleanly when MEM_MCP_TEST_DSN is unset (pg_pool fixture).
"""

from __future__ import annotations

import asyncio
import json
from typing import Any
from uuid import UUID, uuid4

import pytest
from pydantic import ValidationError

from mem_mcp.mcp.errors import JsonRpcError
from mem_mcp.mcp.tools._agent_common import inbox_for_call
from mem_mcp.mcp.tools._base import ToolContext
from mem_mcp.mcp.tools.agent_register import AgentRegisterInput, AgentRegisterTool
from mem_mcp.mcp.tools.write import MemoryWriteInput, MemoryWriteTool
from mem_mcp.mcp.tools.write_async import MemoryWriteAsyncTool
from mem_mcp.teams.assignments import assign_role

pytestmark = pytest.mark.asyncio

PROJECT = "agent-edge"


def _deps() -> Any:
    from mem_mcp.audit.logger import NoopAuditLogger
    from mem_mcp.mcp.tools._deps import NoopQuotas, ToolDeps

    class _StubEmbed:
        async def embed(self, content: str) -> Any:
            from mem_mcp.embeddings.bedrock import EmbedResult

            return EmbedResult(vector=[0.0] * 1024, input_tokens=max(1, len(content) // 4))

    return ToolDeps(embeddings=_StubEmbed(), audit=NoopAuditLogger(), quotas=NoopQuotas())


@pytest.fixture
async def env(pg_pool: Any) -> Any:
    async with pg_pool.acquire() as conn:
        async with conn.transaction():
            tenant = await conn.fetchval(
                "INSERT INTO tenants (email) VALUES ($1) RETURNING id",
                f"agent-inbox-{uuid4()}@example.test",
            )
            team = await conn.fetchval(
                "INSERT INTO teams (name, created_by_tenant_id) VALUES ($1, $2) RETURNING id",
                f"agent-inbox-{uuid4().hex[:8]}",
                tenant,
            )
            await assign_role(
                conn,
                parent_team_id=team,
                member_kind="user",
                member_id=tenant,
                role_key="member",
                assigned_by_user_id=tenant,
            )
            await conn.execute(
                """
                INSERT INTO tenant_identities
                    (tenant_id, cognito_sub, provider, email, is_primary, default_team_id)
                VALUES ($1, $2, 'cognito', $3, true, $4)
                """,
                tenant,
                f"sub-{tenant}",
                f"agent-inbox-{tenant}@example.test",
                team,
            )
            client_id = f"client:agent-inbox-{uuid4().hex[:8]}"
            await conn.execute(
                """
                INSERT INTO oauth_clients
                    (id, redirect_uris, scope, registration_payload, review_status)
                VALUES ($1, ARRAY[]::text[], 'memory.read memory.write', '{}'::jsonb,
                        'auto_allowed')
                """,
                client_id,
            )
    ctx = ToolContext(
        request_id=f"req-{uuid4().hex[:8]}",
        tenant_id=tenant,
        identity_id=tenant,
        client_id=client_id,
        scopes=frozenset({"memory.read", "memory.write"}),
        db_pool=pg_pool,
        deps=_deps(),
    )
    yield {"ctx": ctx, "tenant": tenant, "team": team, "pool": pg_pool}

    async with pg_pool.acquire() as conn:
        async with conn.transaction():
            await conn.execute("DELETE FROM agent_inbox_deliveries WHERE tenant_id = $1", tenant)
            await conn.execute("DELETE FROM agent_identity_events WHERE tenant_id = $1", tenant)
            await conn.execute("DELETE FROM agent_registrations WHERE tenant_id = $1", tenant)
            await conn.execute("DELETE FROM async_write_queue WHERE tenant_id = $1", tenant)
            await conn.execute("DELETE FROM memories WHERE tenant_id = $1", tenant)
            await conn.execute("DELETE FROM team_role_assignments WHERE parent_team_id = $1", team)
            await conn.execute("DELETE FROM tenant_identities WHERE tenant_id = $1", tenant)
            await conn.execute("DELETE FROM teams WHERE id = $1", team)
            await conn.execute("DELETE FROM tenants WHERE id = $1", tenant)
            await conn.execute("DELETE FROM oauth_clients WHERE id = $1", client_id)


async def _register(ctx: ToolContext, **kw: Any) -> Any:
    return await AgentRegisterTool()(ctx, AgentRegisterInput(**kw))


async def _write(ctx: ToolContext, token: str, content: str, to: Any = None) -> Any:
    return await MemoryWriteTool()(
        ctx, MemoryWriteInput(content=content, agent=token, to=to, force_new=True)
    )


async def _inbox(ctx: ToolContext, token: str) -> dict[str, Any]:
    """What the transport attaches to the response of a write by `token`."""
    out = await inbox_for_call(ctx, "memory_write", {"agent": token, "content": "x"})
    assert out is not None
    return out


def _ids(inbox: dict[str, Any]) -> list[str]:
    return [m["id"] for m in inbox["messages"]]


def _code(err: pytest.ExceptionInfo[JsonRpcError]) -> Any:
    assert err.value.data is not None
    return err.value.data["code"]


async def _set(pool: Any, sql: str, *args: Any) -> None:
    async with pool.acquire() as conn:
        await conn.execute(sql, *args)


# ---- identity -------------------------------------------------------------


async def test_server_assigns_instances_per_role_and_ephemeral_series(env: Any) -> None:
    ctx = env["ctx"]
    ids = [
        (await _register(ctx, project=PROJECT, role="pm")).agent_id,
        (await _register(ctx, project=PROJECT, role="pm")).agent_id,
        (await _register(ctx, project=PROJECT, role="worker")).agent_id,
        (await _register(ctx, project=PROJECT, role="pm", ephemeral=True)).agent_id,
    ]
    assert ids == ["agent-edge/pm/1", "agent-edge/pm/2", "agent-edge/worker/1", "agent-edge/pm/t1"]


async def test_concurrent_registrations_never_share_an_instance(env: Any) -> None:
    ctx = env["ctx"]
    outs = await asyncio.gather(*[_register(ctx, project=PROJECT, role="pm") for _ in range(6)])
    assert sorted(o.agent_id for o in outs) == [f"agent-edge/pm/{i}" for i in range(1, 7)]


async def test_token_carries_generation(env: Any) -> None:
    out = await _register(env["ctx"], project=PROJECT, role="pm")
    assert out.token == "agent-edge/pm/1#1"
    assert out.kind == "register"
    assert out.team_id == env["team"]


async def test_role_must_be_lowercase_slug(env: Any) -> None:
    with pytest.raises(ValidationError):
        AgentRegisterInput(project=PROJECT, role="PM")


# ---- messages -------------------------------------------------------------


async def test_message_is_stamped_with_verified_sender(env: Any) -> None:
    ctx = env["ctx"]
    pm = await _register(ctx, project=PROJECT, role="pm")
    written = await _write(ctx, pm.token, "PM -> worker: numbers please", to="worker")
    async with env["pool"].acquire() as conn:
        meta = await conn.fetchval("SELECT metadata FROM memories WHERE id = $1", written.id)
    msg = (json.loads(meta) if isinstance(meta, str) else meta)["agent_msg"]
    assert msg == {"from": "agent-edge/pm/1", "generation": 1, "project": PROJECT, "to": ["worker"]}


async def test_recipient_gets_message_on_its_next_write_exactly_once(env: Any) -> None:
    ctx = env["ctx"]
    pm = await _register(ctx, project=PROJECT, role="pm")
    worker = await _register(ctx, project=PROJECT, role="worker")
    sent = await _write(ctx, pm.token, "PM -> worker: release tonight?", to="worker")

    first = await _inbox(ctx, worker.token)
    assert _ids(first) == [str(sent.id)]
    assert first["messages"][0]["from"] == "agent-edge/pm/1"
    assert first["messages"][0]["content"] == "PM -> worker: release tonight?"
    assert (await _inbox(ctx, worker.token))["messages"] == []


async def test_sender_never_receives_its_own_message(env: Any) -> None:
    ctx = env["ctx"]
    pm = await _register(ctx, project=PROJECT, role="pm")
    await _write(ctx, pm.token, "to everyone", to="*")
    assert (await _inbox(ctx, pm.token))["messages"] == []


async def test_write_without_to_is_not_a_message(env: Any) -> None:
    ctx = env["ctx"]
    pm = await _register(ctx, project=PROJECT, role="pm")
    worker = await _register(ctx, project=PROJECT, role="worker")
    await _write(ctx, pm.token, "PM working note")
    assert (await _inbox(ctx, worker.token))["messages"] == []


async def test_role_address_reaches_every_instance_direct_address_only_one(env: Any) -> None:
    ctx = env["ctx"]
    pm = await _register(ctx, project=PROJECT, role="pm")
    w1 = await _register(ctx, project=PROJECT, role="worker")
    w2 = await _register(ctx, project=PROJECT, role="worker")
    to_role = await _write(ctx, pm.token, "all workers", to="worker")
    to_w2 = await _write(ctx, pm.token, "only w2", to="agent-edge/worker/2")

    assert _ids(await _inbox(ctx, w1.token)) == [str(to_role.id)]
    assert _ids(await _inbox(ctx, w2.token)) == [str(to_role.id), str(to_w2.id)]


async def test_ephemeral_session_gets_direct_mail_only(env: Any) -> None:
    ctx = env["ctx"]
    worker = await _register(ctx, project=PROJECT, role="worker")
    test_pm = await _register(ctx, project=PROJECT, role="pm", ephemeral=True)
    await _write(ctx, worker.token, "for the PM", to="pm")
    await _write(ctx, worker.token, "for everyone", to="*")
    direct = await _write(ctx, worker.token, "for the test PM", to="agent-edge/pm/t1")
    assert _ids(await _inbox(ctx, test_pm.token)) == [str(direct.id)]


async def test_identity_registered_later_still_gets_role_mail_written_before(env: Any) -> None:
    ctx = env["ctx"]
    worker = await _register(ctx, project=PROJECT, role="worker")
    early = await _write(ctx, worker.token, "PM, when you start: read this", to="pm")
    pm = await _register(ctx, project=PROJECT, role="pm")
    # agent_register itself returns what was waiting
    assert _ids(pm.inbox) == [str(early.id)]


async def test_concurrent_claims_deliver_each_message_once(env: Any) -> None:
    ctx = env["ctx"]
    pm = await _register(ctx, project=PROJECT, role="pm")
    worker = await _register(ctx, project=PROJECT, role="worker")
    sent = [await _write(ctx, pm.token, f"msg {i}", to="worker") for i in range(5)]
    results = await asyncio.gather(*[_inbox(ctx, worker.token) for _ in range(8)])
    delivered = [i for r in results for i in _ids(r)]
    assert sorted(delivered) == sorted(str(s.id) for s in sent)


async def test_message_committed_out_of_timestamp_order_is_not_skipped(env: Any) -> None:
    """The cursor race: a message whose created_at is OLDER than one already
    delivered (late commit, async drain) must still arrive."""
    ctx = env["ctx"]
    pm = await _register(ctx, project=PROJECT, role="pm")
    worker = await _register(ctx, project=PROJECT, role="worker")
    newer = await _write(ctx, pm.token, "newer", to="worker")
    assert _ids(await _inbox(ctx, worker.token)) == [str(newer.id)]

    late = await _write(ctx, pm.token, "older, committed late", to="worker")
    await _set(
        env["pool"],
        "UPDATE memories SET created_at = created_at - interval '1 minute' WHERE id = $1",
        late.id,
    )
    assert _ids(await _inbox(ctx, worker.token)) == [str(late.id)]


async def test_inbox_caps_batch_and_reports_more(env: Any) -> None:
    ctx = env["ctx"]
    pm = await _register(ctx, project=PROJECT, role="pm")
    worker = await _register(ctx, project=PROJECT, role="worker")
    for i in range(12):
        await _write(ctx, pm.token, f"msg {i}", to="worker")
    first = await _inbox(ctx, worker.token)
    assert len(first["messages"]) == 10 and first["more"] == 2
    second = await _inbox(ctx, worker.token)
    assert len(second["messages"]) == 2 and second["more"] == 0


async def test_async_write_stamps_at_submit_and_queues_no_token(env: Any) -> None:
    ctx = env["ctx"]
    pm = await _register(ctx, project=PROJECT, role="pm")
    ack = await MemoryWriteAsyncTool()(
        ctx, MemoryWriteInput(content="async to worker", agent=pm.token, to=["worker"])
    )
    async with env["pool"].acquire() as conn:
        raw = await conn.fetchval(
            "SELECT payload FROM async_write_queue WHERE request_id = $1",
            ack.request_id,  # type: ignore[attr-defined]  # reason: tool returns BaseModel
        )
    payload = json.loads(raw) if isinstance(raw, str) else raw
    assert payload["agent"] is None and payload["to"] is None
    assert payload["metadata"]["agent_msg"]["from"] == "agent-edge/pm/1"


async def test_to_without_agent_is_rejected() -> None:
    with pytest.raises(ValidationError):
        MemoryWriteInput(content="x", to=["worker"])


async def test_recipient_in_another_project_is_rejected(env: Any) -> None:
    ctx = env["ctx"]
    pm = await _register(ctx, project=PROJECT, role="pm")
    with pytest.raises(JsonRpcError) as err:
        await _write(ctx, pm.token, "x", to="other-project/worker/1")
    assert _code(err) == "agent_recipient_invalid"


async def test_unregistered_token_is_rejected(env: Any) -> None:
    with pytest.raises(JsonRpcError) as err:
        await _write(env["ctx"], "agent-edge/pm/9#1", "x", to="worker")
    assert _code(err) == "agent_unknown"


# ---- resume / takeover / fencing -----------------------------------------


async def test_resume_of_live_identity_is_refused(env: Any) -> None:
    ctx = env["ctx"]
    await _register(ctx, project=PROJECT, role="pm")
    with pytest.raises(JsonRpcError) as err:
        await _register(ctx, resume="agent-edge/pm/1", reason="new chat")
    assert _code(err) == "agent_live"


async def test_resume_after_lease_fences_old_token_and_returns_context(env: Any) -> None:
    ctx = env["ctx"]
    pm = await _register(ctx, project=PROJECT, role="pm")
    worker = await _register(ctx, project=PROJECT, role="worker")
    seen = await _write(ctx, worker.token, "already read by old PM", to="pm")
    assert _ids(await _inbox(ctx, pm.token)) == [str(seen.id)]
    waiting = await _write(ctx, worker.token, "not yet read", to="pm")
    await _set(
        env["pool"],
        "UPDATE agent_registrations SET last_seen_at = now() - interval '3 hours' "
        "WHERE tenant_id = $1 AND role = 'pm'",
        env["tenant"],
    )

    resumed = await _register(ctx, resume="agent-edge/pm/1", reason="owner: old chat ended")
    assert (resumed.kind, resumed.token) == ("resume", "agent-edge/pm/1#2")
    assert [m["id"] for m in resumed.recent] == [str(seen.id)]
    assert _ids(resumed.inbox) == [str(waiting.id)]

    with pytest.raises(JsonRpcError) as err:
        await _write(ctx, pm.token, "old session still writing", to="worker")
    assert _code(err) == "agent_fenced"


async def test_takeover_needs_reason_then_fences_live_holder(env: Any) -> None:
    ctx = env["ctx"]
    pm = await _register(ctx, project=PROJECT, role="pm")
    with pytest.raises(JsonRpcError) as err:
        await _register(ctx, takeover="agent-edge/pm/1")
    assert _code(err) == "agent_takeover_reason_required"

    new = await _register(ctx, takeover="agent-edge/pm/1", reason="owner: replace the PM chat")
    assert new.token == "agent-edge/pm/1#2"
    with pytest.raises(JsonRpcError) as err:
        await _write(ctx, pm.token, "x")
    assert _code(err) == "agent_fenced"

    async with env["pool"].acquire() as conn:
        events = await conn.fetch(
            "SELECT kind, generation, reason FROM agent_identity_events "
            "WHERE tenant_id = $1 ORDER BY id",
            env["tenant"],
        )
    assert [(e["kind"], e["generation"], e["reason"]) for e in events] == [
        ("register", 1, None),
        ("takeover", 2, "owner: replace the PM chat"),
    ]


async def test_project_stays_in_the_team_it_was_first_registered_in(env: Any) -> None:
    ctx = env["ctx"]
    await _register(ctx, project=PROJECT, role="pm")
    async with env["pool"].acquire() as conn:
        other: UUID = await conn.fetchval(
            "INSERT INTO teams (name, created_by_tenant_id) VALUES ($1, $2) RETURNING id",
            f"agent-inbox-other-{uuid4().hex[:8]}",
            env["tenant"],
        )
    try:
        with pytest.raises(JsonRpcError) as err:
            await _register(ctx, project=PROJECT, role="worker", team_id=other)
        assert _code(err) == "agent_project_team_mismatch"
    finally:
        await _set(env["pool"], "DELETE FROM teams WHERE id = $1", other)
