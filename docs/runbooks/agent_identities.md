# Agent identities and inbox

Two-way messaging between agent sessions of one tenant (e.g. a PM chat and a
worker session). Design: memsys `c12cba6b`. Schema: migration `0046`.

## How it works

- A session calls `agent_register(project, role)` once and gets an identity
  `<project>/<role>/<instance>` (e.g. `agent-edge/pm/1`) plus a token
  (`agent-edge/pm/1#1`). The server numbers instances.
- Every write passes `agent=<token>`. A write with `to` (`"worker"`,
  `"agent-edge/worker/2"` or `"*"`) is a message; the server stamps
  `metadata.agent_msg` with the verified sender.
- The response of each agent write carries `inbox`: messages for that agent
  not yet delivered to it, max 10 per call, plus `more`. Delivery is recorded in
  `agent_inbox_deliveries` and happens once per (message, identity).
- An identity inactive for 2 hours can be resumed (`resume`); a live one can be
  taken over (`takeover`, reason required). Both bump `generation`; a write with
  an older token fails with `agent_fenced`.

## Common situations

**"Who is registered, and when were they last active?"**

```sql
SELECT project || '/' || role || '/' || instance AS agent_id, generation,
       ephemeral, registered_at, last_seen_at
  FROM agent_registrations
 WHERE tenant_id = '<tenant uuid>'
 ORDER BY project, role, instance;
```

**"Who took over the PM, and why?"**

```sql
SELECT r.project || '/' || r.role || '/' || r.instance AS agent_id,
       e.kind, e.generation, e.reason, e.created_at
  FROM agent_identity_events e
  JOIN agent_registrations r ON r.id = e.registration_id
 WHERE e.tenant_id = '<tenant uuid>'
 ORDER BY e.id DESC LIMIT 20;
```

**An agent says it never got a message.** Check whether it was delivered, and
to which identity:

```sql
SELECT r.project || '/' || r.role || '/' || r.instance AS delivered_to, d.delivered_at
  FROM agent_inbox_deliveries d
  JOIN agent_registrations r ON r.id = d.registration_id
 WHERE d.memory_id = '<message memory id>';
```

No row: the message was not addressed to that agent (check `to` in
`metadata.agent_msg`), the recipient has not written since, or the recipient is
an ephemeral session (those only get mail addressed to them directly). A row
for the right identity: the response reached the session; the session did not
act on it.

**A session keeps failing with `agent_fenced`.** Another session resumed or
took over its identity. Expected after a takeover. The fenced session should
stop writing as that identity; if it is the one that should keep the role, it
calls `agent_register(takeover=<agent id>, reason=...)` itself.

**Redeliver a message** (e.g. a session crashed before reading its response):

```sql
DELETE FROM agent_inbox_deliveries
 WHERE memory_id = '<message memory id>'
   AND registration_id = (SELECT id FROM agent_registrations
                           WHERE tenant_id = '<tenant uuid>' AND project = '<p>'
                             AND role = '<r>' AND instance = '<i>');
```

It is handed out again on that agent's next write.

## Limits (v1)

- Messages stay within one tenant and one project; the project is bound to the
  team it was first registered in.
- A newly registered identity also receives role/broadcast mail from up to 24h
  before it registered.
- Delivery happens only when the agent itself writes. An idle agent is not
  woken (phase 2).
- `memories.metadata` is stored as a JSON-encoded string (see migration 0045);
  the inbox query decodes it with `(metadata #>> '{}')::jsonb`.
