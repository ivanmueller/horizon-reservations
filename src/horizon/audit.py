"""Audit trail, written in the same transaction as the change it describes."""

from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy.orm import Session

from horizon.models import AuditEvent


@dataclass(frozen=True)
class Actor:
    """Who is responsible for a change, such as `channel:getyourguide` or `staff:dana`."""

    name: str
    request_id: str | None = None


SYSTEM = Actor("system")


def record(
    session: Session,
    *,
    at: datetime,
    actor: Actor,
    action: str,
    entity_type: str,
    entity_id: int,
    before: dict[str, Any] | None = None,
    after: dict[str, Any] | None = None,
    reason: str | None = None,
) -> None:
    """Never pass personal data: audit events cannot be edited or deleted later."""
    session.add(
        AuditEvent(
            at=at,
            actor=actor.name,
            request_id=actor.request_id,
            action=action,
            entity_type=entity_type,
            entity_id=entity_id,
            before=before,
            after=after,
            reason=reason,
        )
    )
