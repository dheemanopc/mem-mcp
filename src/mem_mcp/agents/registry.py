"""Register, resume, take over and resolve agent identities.

All functions take a connection inside ``tenant_tx`` (RLS scopes every row
to the caller's tenant).

Semantics (owner decision c12cba6b):
  - new: server assigns the next free instance. Never reuses a live identity.
  - resume: an identity whose session has gone quiet for longer than LEASE.
    Allowed without approval; audited.
  - takeover: an identity that is still live. Trusted (no approval step), but
    must be explicit and carry a reason; audited.
  - resume and takeover both bump ``generation``; a token with an older
    generation is rejected from then on (fencing).
"""

from __future__ import annotations

from datetime import timedelta
from typing import Any, Literal
from uuid import UUID

from mem_mcp.agents.identity import AgentIdentity, parse_agent_id, parse_token

LEASE = timedelta(hours=2)

RegisterKind = Literal["register", "resume", "takeover"]

_COLUMNS = "id, tenant_id, team_id, project, role, instance, ephemeral, generation, registered_at"


class AgentIdentityError(Exception):
    """A registration or token problem the caller can act on.

    ``code`` is stable and machine-readable; ``message`` says what to do.
    """

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def _to_identity(row: Any) -> AgentIdentity:
    return AgentIdentity(
        registration_id=row["id"],
        tenant_id=row["tenant_id"],
        team_id=row["team_id"],
        project=row["project"],
        role=row["role"],
        instance=row["instance"],
        ephemeral=row["ephemeral"],
        generation=row["generation"],
        registered_at=row["registered_at"],
    )


async def _audit(conn: Any, ident: AgentIdentity, kind: RegisterKind, reason: str | None) -> None:
    await conn.execute(
        """
        INSERT INTO agent_identity_events (tenant_id, registration_id, kind, generation, reason)
        VALUES ($1, $2, $3, $4, $5)
        """,
        ident.tenant_id,
        ident.registration_id,
        kind,
        ident.generation,
        reason,
    )


async def _check_project_team(conn: Any, tenant_id: UUID, project: str, team_id: UUID) -> None:
    bound = await conn.fetchval(
        "SELECT team_id FROM agent_registrations WHERE tenant_id = $1 AND project = $2 LIMIT 1",
        tenant_id,
        project,
    )
    if bound is not None and bound != team_id:
        raise AgentIdentityError(
            "agent_project_team_mismatch",
            f"project {project!r} is already bound to team {bound}; "
            "register in that team or use another project name",
        )


async def register_new(
    conn: Any,
    *,
    tenant_id: UUID,
    team_id: UUID,
    project: str,
    role: str,
    ephemeral: bool,
) -> AgentIdentity:
    """Create a fresh identity with the next free instance number."""
    await _check_project_team(conn, tenant_id, project, team_id)
    # Serialize instance allocation per (tenant, project, role) so two sessions
    # registering at the same moment can't both compute the same next number.
    await conn.execute(
        "SELECT pg_advisory_xact_lock(hashtext($1))",
        f"agent-register:{tenant_id}:{project}:{role}",
    )
    prefix = "t" if ephemeral else ""
    highest = await conn.fetchval(
        """
        SELECT COALESCE(MAX(substring(instance FROM $4)::int), 0)
          FROM agent_registrations
         WHERE tenant_id = $1 AND project = $2 AND role = $3 AND ephemeral = $5
        """,
        tenant_id,
        project,
        role,
        r"^t?(\d+)$",
        ephemeral,
    )
    row = await conn.fetchrow(
        f"""
        INSERT INTO agent_registrations (tenant_id, team_id, project, role, instance, ephemeral)
        VALUES ($1, $2, $3, $4, $5, $6)
        RETURNING {_COLUMNS}
        """,
        tenant_id,
        team_id,
        project,
        role,
        f"{prefix}{highest + 1}",
        ephemeral,
    )
    ident = _to_identity(row)
    await _audit(conn, ident, "register", None)
    return ident


async def assume_existing(
    conn: Any,
    *,
    tenant_id: UUID,
    agent_id: str,
    kind: Literal["resume", "takeover"],
    reason: str | None,
) -> AgentIdentity:
    """Resume (quiet identity) or take over (live identity) ``agent_id``.

    Bumps the generation so the previous holder's token stops working.
    """
    try:
        project, role, instance = parse_agent_id(agent_id)
    except ValueError as exc:
        raise AgentIdentityError("agent_id_invalid", str(exc)) from exc

    row = await conn.fetchrow(
        f"""
        SELECT {_COLUMNS}, last_seen_at, (now() - last_seen_at) < $5 AS live
          FROM agent_registrations
         WHERE tenant_id = $1 AND project = $2 AND role = $3 AND instance = $4
         FOR UPDATE
        """,
        tenant_id,
        project,
        role,
        instance,
        LEASE,
    )
    if row is None:
        raise AgentIdentityError(
            "agent_unknown",
            f"no agent {agent_id!r} is registered; call agent_register without resume to get one",
        )
    if kind == "resume" and row["live"]:
        raise AgentIdentityError(
            "agent_live",
            f"{agent_id} was active at {row['last_seen_at'].isoformat()}, within the "
            f"{int(LEASE.total_seconds() // 3600)}h lease. If the owner wants this session to "
            "become it, call agent_register with takeover and a reason",
        )
    if kind == "takeover" and not (reason and reason.strip()):
        raise AgentIdentityError(
            "agent_takeover_reason_required", "takeover needs a reason (who asked, and why)"
        )

    bumped = await conn.fetchrow(
        f"""
        UPDATE agent_registrations
           SET generation = generation + 1, last_seen_at = now()
         WHERE id = $1
        RETURNING {_COLUMNS}
        """,
        row["id"],
    )
    ident = _to_identity(bumped)
    await _audit(conn, ident, kind, reason)
    return ident


async def resolve_token(conn: Any, *, tenant_id: UUID, token: str) -> AgentIdentity:
    """Look up the identity a token names, enforce fencing, refresh the lease."""
    try:
        project, role, instance, generation = parse_token(token)
    except ValueError as exc:
        raise AgentIdentityError("agent_token_invalid", str(exc)) from exc

    row = await conn.fetchrow(
        f"""
        UPDATE agent_registrations
           SET last_seen_at = CASE WHEN generation = $5 THEN now() ELSE last_seen_at END
         WHERE tenant_id = $1 AND project = $2 AND role = $3 AND instance = $4
        RETURNING {_COLUMNS}
        """,
        tenant_id,
        project,
        role,
        instance,
        generation,
    )
    if row is None:
        raise AgentIdentityError(
            "agent_unknown",
            f"agent {project}/{role}/{instance} is not registered; call agent_register first",
        )
    ident = _to_identity(row)
    if ident.generation != generation:
        raise AgentIdentityError(
            "agent_fenced",
            f"identity {ident.agent_id} was resumed or taken over by another session "
            f"(now generation {ident.generation}, your token has {generation}). This session "
            "no longer holds it: stop writing as it, and tell the owner",
        )
    return ident
