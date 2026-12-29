"""Which seat changes a channel must be told about, and the queue of them."""

from collections.abc import Sequence
from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from horizon.models import Channel, Departure, NotificationOutbox

# For products marked high demand.
FEW_SEATS = 7
SOON = timedelta(days=60)
_ROWS_PER_STATEMENT = 1000


def worth_announcing(
    before: int, after: int, departure: Departure, moment: datetime, *, channel_knows: bool
) -> bool:
    if before == after or (channel_knows and after < before):
        return False
    if before == 0 or after == 0:
        return True
    return (
        departure.product.high_demand and after < FEW_SEATS and departure.starts_at <= moment + SOON
    )


def add(session: Session, channel_id: int, departure_ids: Sequence[int], moment: datetime) -> None:
    """Queue departures, or restart the wait of those already queued.

    Give the departures in ascending order, so that two transactions cannot deadlock.
    """
    wants = select(Channel.notify_availability).where(Channel.id == channel_id)
    if not session.scalar(wants):
        return
    for start in range(0, len(departure_ids), _ROWS_PER_STATEMENT):
        statement = insert(NotificationOutbox).values(
            [
                {"channel_id": channel_id, "departure_id": id_, "next_attempt_at": moment}
                for id_ in departure_ids[start : start + _ROWS_PER_STATEMENT]
            ]
        )
        session.execute(
            statement.on_conflict_do_update(
                index_elements=["channel_id", "departure_id"],
                set_={
                    "version": NotificationOutbox.version + 1,
                    "attempts": 0,
                    "next_attempt_at": moment,
                    "failed_at": None,
                    "last_error": None,
                },
            )
        )
