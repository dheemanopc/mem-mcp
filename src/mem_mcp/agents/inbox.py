"""Stamp outgoing messages and claim incoming ones.

A message is an ordinary memory whose ``metadata.agent_msg`` the SERVER wrote:
``{"from": agent_id, "generation": n, "project": p, "to": [...]}``.

Claiming is set-based, never a cursor (see migration 0046): select messages
addressed to me that have no delivery row for me, insert the delivery rows
with ON CONFLICT DO NOTHING, and hand out exactly the rows this call inserted.
Two concurrent calls for one agent can therefore never both receive a message,
and a message that commits late (out of created_at order, or via the async
drain) is still picked up on the next call.
"""

from __future__ import annotations

import json
from datetime import timedelta
from typing import Any

from mem_mcp.agents.identity import AgentIdentity

INBOX_LIMIT = 10
CONTENT_CAP = 2000
# A newly registered identity also gets role/broadcast mail written up to this
# long before it registered, so a PM session started an hour after the worker
# wrote "to: pm" still sees it, without being flooded with old history.
BACKLOG = timedelta(hours=24)
RECENT_ON_RESUME = 10

# memories.metadata is a jsonb column that, in practice, holds a JSON-encoded
# STRING (see migration 0045): `metadata->'agent_msg'` is NULL in SQL even
# though Python sees a dict. `(metadata #>> '{}')::jsonb` yields the object for
# both the string shape and a real object, so this stays correct if the write
# path is ever fixed. The cheap text predicate comes first and matches the
# partial index memories_agent_msg_idx; only those rows are decoded.
_MD = "((m.metadata #>> '{}')::jsonb)"

_ADDRESSED_TO_ME = f"""
    m.tenant_id = $1
    AND m.team_id = $2
    AND position('agent_msg' in m.metadata::text) > 0
    AND m.deleted_at IS NULL
    AND m.is_current
    AND {_MD}->'agent_msg'->>'project' = $3
    AND {_MD}->'agent_msg'->>'from' IS DISTINCT FROM $4
    AND ({_MD}->'agent_msg'->'to') ?| $5::text[]
    AND m.created_at >= $6
    AND NOT EXISTS (
        SELECT 1 FROM agent_inbox_deliveries d
         WHERE d.memory_id = m.id AND d.registration_id = $7
    )
"""


def stamp(metadata: dict[str, Any], ident: AgentIdentity, to: list[str]) -> dict[str, Any]:
    """Return metadata carrying the server-written sender and recipients."""
    return {
        **metadata,
        "agent_msg": {
            "from": ident.agent_id,
            "generation": ident.generation,
            "project": ident.project,
            "to": to,
        },
    }


def _shape(row: Any) -> dict[str, Any]:
    meta = row["metadata"]
    # Double-encoded on the way in (see _MD): may decode to a str once more.
    while isinstance(meta, str):
        meta = json.loads(meta) if meta else {}
    msg = meta.get("agent_msg", {})
    content: str = row["content"]
    return {
        "id": str(row["id"]),
        "from": msg.get("from"),
        "to": msg.get("to", []),
        "created_at": row["created_at"].isoformat(),
        "type": row["type"],
        "tags": list(row["tags"] or []),
        "content": content[:CONTENT_CAP],
        "content_truncated": len(content) > CONTENT_CAP,
    }


def _params(ident: AgentIdentity) -> list[Any]:
    return [
        ident.tenant_id,
        ident.team_id,
        ident.project,
        ident.agent_id,
        ident.recipient_keys(),
        ident.registered_at - BACKLOG,
        ident.registration_id,
    ]


async def claim(conn: Any, ident: AgentIdentity, *, limit: int = INBOX_LIMIT) -> dict[str, Any]:
    """Claim up to ``limit`` undelivered messages for ``ident``, oldest first.

    Returns ``{"agent_id", "messages": [...], "more": n}``; ``more`` counts
    messages still waiting after this batch.
    """
    params = _params(ident)
    claimed = await conn.fetch(
        f"""
        WITH cand AS (
            SELECT m.id FROM memories m
             WHERE {_ADDRESSED_TO_ME}
             ORDER BY m.created_at, m.id
             LIMIT $8
        )
        INSERT INTO agent_inbox_deliveries (memory_id, registration_id, tenant_id)
        SELECT id, $7, $1 FROM cand
        ON CONFLICT DO NOTHING
        RETURNING memory_id
        """,
        *params,
        limit,
    )
    messages: list[dict[str, Any]] = []
    if claimed:
        rows = await conn.fetch(
            """
            SELECT id, content, type, tags, metadata, created_at
              FROM memories WHERE id = ANY($1::uuid[]) AND tenant_id = $2
             ORDER BY created_at, id
            """,
            [r["memory_id"] for r in claimed],
            ident.tenant_id,
        )
        messages = [_shape(r) for r in rows]
    more = await conn.fetchval(
        f"SELECT COUNT(*) FROM memories m WHERE {_ADDRESSED_TO_ME}",
        *params,
    )
    return {"agent_id": ident.agent_id, "messages": messages, "more": int(more or 0)}


async def recent_delivered(
    conn: Any, ident: AgentIdentity, *, limit: int = RECENT_ON_RESUME
) -> list[dict[str, Any]]:
    """Last messages already delivered to this identity — context for a session
    that has just resumed or taken it over."""
    rows = await conn.fetch(
        """
        SELECT m.id, m.content, m.type, m.tags, m.metadata, m.created_at
          FROM agent_inbox_deliveries d
          JOIN memories m ON m.id = d.memory_id
         WHERE d.registration_id = $1 AND m.tenant_id = $3 AND m.deleted_at IS NULL
         ORDER BY d.delivered_at DESC, m.created_at DESC
         LIMIT $2
        """,
        ident.registration_id,
        limit,
        ident.tenant_id,
    )
    return [_shape(r) for r in reversed(rows)]


def summary_line(inbox: dict[str, Any]) -> str | None:
    """One salient line for the response, or None when nothing arrived."""
    msgs = inbox.get("messages") or []
    if not msgs:
        return None
    senders = sorted({m["from"] for m in msgs if m.get("from")})
    more = inbox.get("more", 0)
    tail = f" (+{more} more waiting: write or call agent_register again)" if more else ""
    return (
        f"📨 {len(msgs)} new message(s) for {inbox['agent_id']} from {', '.join(senders)}"
        f"{tail}. They are in result.inbox.messages: read and handle them before other work."
    )
