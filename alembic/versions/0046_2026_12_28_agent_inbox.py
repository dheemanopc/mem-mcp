"""Agent identities + inbox deliveries — two-way messaging between agent sessions.

Two agent sessions (e.g. a PM and a worker) of the SAME tenant write to memsys
independently. Nothing told a writer that the other side had written to it, so
the owner ran a manual rule: "every write is followed by a memory_list". This
schema lets the server hand each agent its new messages in the response of its
own write.

``agent_registrations`` — one row per identity ``<project>/<role>/<instance>``.
The instance is assigned by the server, never self-numbered, so two fresh
sessions can't both call themselves ``pm/1``. ``generation`` increments on
every resume / takeover and is carried in the agent token
(``agent-edge/pm/1#3``); a write carrying a stale generation is rejected
(fencing), so an old session can't keep acting as an identity that has been
taken over.

``agent_inbox_deliveries`` — the set of (message, recipient) pairs already
handed out. Delivery is "addressed to me AND not in this set", claimed with
INSERT ... ON CONFLICT DO NOTHING RETURNING. Deliberately NOT a created_at
cursor: concurrent writes commit out of timestamp order, and
memory_write_async sets created_at = submitted_at while the row only appears
at drain time — a cursor would silently skip both.

``agent_identity_events`` — append-only audit of register / resume / takeover,
with the reason the session gave. Takeover is trusted (owner decision
c12cba6b), so the audit trail is the record.

Revision ID: 0046_agent_inbox
Revises: 0045_fix_turn_backfill
Create Date: 2026-12-28
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "0046_agent_inbox"
down_revision = "0045_fix_turn_backfill"
branch_labels = None
depends_on = None

_TABLES = ("agent_registrations", "agent_inbox_deliveries", "agent_identity_events")


def upgrade() -> None:
    op.execute(
        sa.text("""
        CREATE TABLE agent_registrations (
            id             UUID PRIMARY KEY DEFAULT gen_random_uuid(),
            tenant_id      UUID NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
            team_id        UUID NOT NULL REFERENCES teams(id) ON DELETE CASCADE,
            project        TEXT NOT NULL,
            role           TEXT NOT NULL,
            instance       TEXT NOT NULL,
            ephemeral      BOOLEAN NOT NULL DEFAULT false,
            generation     INT NOT NULL DEFAULT 1 CHECK (generation >= 1),
            registered_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
            last_seen_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
            UNIQUE (tenant_id, project, role, instance)
        )
    """)
    )
    op.execute(
        sa.text("""
        CREATE TABLE agent_inbox_deliveries (
            memory_id        UUID NOT NULL REFERENCES memories(id) ON DELETE CASCADE,
            registration_id  UUID NOT NULL REFERENCES agent_registrations(id) ON DELETE CASCADE,
            tenant_id        UUID NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
            delivered_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
            PRIMARY KEY (memory_id, registration_id)
        )
    """)
    )
    op.execute(
        sa.text(
            "CREATE INDEX agent_inbox_deliveries_reg_idx "
            "ON agent_inbox_deliveries (registration_id, delivered_at DESC)"
        )
    )
    op.execute(
        sa.text("""
        CREATE TABLE agent_identity_events (
            id               BIGSERIAL PRIMARY KEY,
            tenant_id        UUID NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
            registration_id  UUID NOT NULL REFERENCES agent_registrations(id) ON DELETE CASCADE,
            kind             TEXT NOT NULL CHECK (kind IN ('register', 'resume', 'takeover')),
            generation       INT NOT NULL,
            reason           TEXT,
            created_at       TIMESTAMPTZ NOT NULL DEFAULT now()
        )
    """)
    )
    # Inbox scan: only memories that are messages carry metadata.agent_msg.
    # Text predicate, not `metadata ? 'agent_msg'`: metadata holds a JSON-encoded
    # string (migration 0045), so the jsonb operator would never match.
    op.execute(
        sa.text(
            "CREATE INDEX memories_agent_msg_idx ON memories (tenant_id, team_id, created_at) "
            "WHERE position('agent_msg' in metadata::text) > 0"
        )
    )

    # ---- RLS (canonical safe_current_tenant_id pattern, migration 0034) ----
    for table in _TABLES:
        op.execute(sa.text(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY"))
        op.execute(
            sa.text(
                f"CREATE POLICY {table}_select ON {table} FOR SELECT TO mem_app "
                "USING (tenant_id = safe_current_tenant_id())"
            )
        )
        op.execute(
            sa.text(
                f"CREATE POLICY {table}_insert ON {table} FOR INSERT TO mem_app "
                "WITH CHECK (tenant_id = safe_current_tenant_id())"
            )
        )
        op.execute(
            sa.text(
                f"CREATE POLICY {table}_update ON {table} FOR UPDATE TO mem_app "
                "USING (tenant_id = safe_current_tenant_id()) "
                "WITH CHECK (tenant_id = safe_current_tenant_id())"
            )
        )
        op.execute(
            sa.text(
                f"CREATE POLICY {table}_delete ON {table} FOR DELETE TO mem_app "
                "USING (tenant_id = safe_current_tenant_id())"
            )
        )


def downgrade() -> None:
    op.execute(sa.text("DROP INDEX IF EXISTS memories_agent_msg_idx"))
    op.execute(sa.text("DROP TABLE IF EXISTS agent_identity_events"))
    op.execute(sa.text("DROP TABLE IF EXISTS agent_inbox_deliveries"))
    op.execute(sa.text("DROP TABLE IF EXISTS agent_registrations"))
