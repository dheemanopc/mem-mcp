"""Agent identity values: ``<project>/<role>/<instance>`` plus a generation.

The token an agent carries is ``<agent_id>#<generation>``, e.g.
``agent-edge/pm/1#3``. It is not a secret: tenant isolation comes from the
OAuth bearer; the token only says WHICH of the tenant's agent sessions is
calling, and the generation fences sessions that have been taken over.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

PROJECT_PATTERN = r"[a-z][a-z0-9-]{0,63}"
ROLE_PATTERN = r"[a-z][a-z0-9-]{0,31}"
INSTANCE_PATTERN = r"t?[1-9][0-9]{0,5}"

_PROJECT_RE = re.compile(rf"^{PROJECT_PATTERN}$")
_ROLE_RE = re.compile(rf"^{ROLE_PATTERN}$")
_AGENT_ID_RE = re.compile(
    rf"^(?P<project>{PROJECT_PATTERN})/(?P<role>{ROLE_PATTERN})/(?P<instance>{INSTANCE_PATTERN})$"
)
_TOKEN_RE = re.compile(
    rf"^(?P<project>{PROJECT_PATTERN})/(?P<role>{ROLE_PATTERN})"
    rf"/(?P<instance>{INSTANCE_PATTERN})#(?P<generation>[1-9][0-9]{{0,8}})$"
)

BROADCAST = "*"


def is_valid_project(value: str) -> bool:
    return bool(_PROJECT_RE.match(value))


def is_valid_role(value: str) -> bool:
    return bool(_ROLE_RE.match(value))


def parse_agent_id(value: str) -> tuple[str, str, str]:
    """``agent-edge/pm/1`` -> (project, role, instance). Raises ValueError."""
    m = _AGENT_ID_RE.match(value)
    if m is None:
        raise ValueError(
            f"agent id {value!r} must look like <project>/<role>/<instance>, e.g. agent-edge/pm/1"
        )
    return m["project"], m["role"], m["instance"]


def parse_token(value: str) -> tuple[str, str, str, int]:
    """``agent-edge/pm/1#3`` -> (project, role, instance, generation). Raises ValueError."""
    m = _TOKEN_RE.match(value)
    if m is None:
        raise ValueError(
            f"agent token {value!r} must look like <project>/<role>/<instance>#<generation>, "
            "as returned by agent_register"
        )
    return m["project"], m["role"], m["instance"], int(m["generation"])


def normalize_recipient(value: str, *, project: str) -> str:
    """Validate one ``to`` entry: ``*``, a role (``worker``) or an agent id in the
    sender's own project (``agent-edge/worker/2``). Raises ValueError."""
    if value == BROADCAST or is_valid_role(value):
        return value
    target_project, _, _ = parse_agent_id(value)
    if target_project != project:
        raise ValueError(
            f"recipient {value!r} is in project {target_project!r}; "
            f"messages stay within the sender's project {project!r}"
        )
    return value


@dataclass(frozen=True)
class AgentIdentity:
    registration_id: UUID
    tenant_id: UUID
    team_id: UUID
    project: str
    role: str
    instance: str
    ephemeral: bool
    generation: int
    registered_at: datetime

    @property
    def agent_id(self) -> str:
        return f"{self.project}/{self.role}/{self.instance}"

    @property
    def token(self) -> str:
        return f"{self.agent_id}#{self.generation}"

    def recipient_keys(self) -> list[str]:
        """``to`` values that address this agent. Ephemeral (test) sessions get
        only direct mail, never role- or broadcast-addressed mail."""
        if self.ephemeral:
            return [self.agent_id]
        return [self.agent_id, self.role, BROADCAST]
