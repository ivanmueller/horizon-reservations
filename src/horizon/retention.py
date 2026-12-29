"""Removes personal data and logs that are no longer needed."""

from datetime import timedelta

from sqlalchemy import CursorResult, delete, select, update
from sqlalchemy.orm import Session

from horizon import audit
from horizon.clock import Clock
from horizon.models import ApiExchange, Booking, Departure, Passenger

KEEP_API_LOG = timedelta(days=90)
KEEP_CONTACT_DETAILS = timedelta(days=730)  # after the day of travel
_BATCH = 500


def delete_old_api_log(session: Session, now: Clock) -> int:
    result = session.execute(delete(ApiExchange).where(ApiExchange.at < now() - KEEP_API_LOG))
    assert isinstance(result, CursorResult)  # noqa: S101  (for the type checker)
    return result.rowcount


def anonymise_old_bookings(session: Session, now: Clock) -> int:
    """Clear who travelled. Dates, seats and prices stay for the accounts."""
    moment = now()
    bookings = session.scalars(
        select(Booking)
        .join(Departure)
        .where(
            Booking.anonymised_at.is_(None),
            Departure.starts_at < moment - KEEP_CONTACT_DETAILS,
        )
        .limit(_BATCH)
        .with_for_update(of=Booking, skip_locked=True)
    ).all()
    for booking in bookings:
        booking.contact_first_name = booking.contact_last_name = ""
        booking.contact_email = booking.contact_phone = None
        booking.pickup = booking.comment = booking.travelers = None
        booking.anonymised_at = moment
        audit.record(
            session,
            at=moment,
            actor=audit.SYSTEM,
            action="booking.anonymised",
            entity_type="booking",
            entity_id=booking.id,
        )
    session.execute(
        update(Passenger)
        .where(Passenger.booking_id.in_([booking.id for booking in bookings]))
        .values(first_name=None, last_name=None)
    )
    return len(bookings)
