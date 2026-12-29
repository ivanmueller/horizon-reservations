"""Holds, bookings and cancellations.

Functions work inside the caller's transaction, which the caller commits.
"""

import hashlib
import secrets
from collections import Counter
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from horizon import audit
from horizon.audit import Actor
from horizon.clock import Clock
from horizon.engine.errors import (
    BookingAlreadyCancelled,
    BookingInPast,
    BookingNotFound,
    BookingRedeemed,
    CategoryNotAllowed,
    DepartureInPast,
    DepartureNotFound,
    InvalidRequest,
    NotEnoughSeats,
    PartySizeNotAllowed,
    ReservationNotFound,
    ReservationNotUsable,
)
from horizon.engine.inventory import (
    Cause,
    changing_run,
    committed_seats,
    find_channel_product,
    seats_for_sale,
)
from horizon.models import (
    Booking,
    Channel,
    ChannelProduct,
    Departure,
    Passenger,
    Product,
    Reservation,
    ReservationItem,
)

HOLD = timedelta(minutes=60)
# Extra time, not advertised, for a customer who pays in the last seconds.
GRACE = timedelta(minutes=5)
LONGEST_HOLD = HOLD + GRACE

# No 0/O or 1/I/L, which are easily confused when read aloud.
_ALPHABET = "23456789ABCDEFGHJKMNPQRSTUVWXYZ"


@dataclass(frozen=True)
class PartyItem:
    category: str
    count: int
    # What the channel charged per person, in cents. Known only when booking.
    retail_price: int | None = None


@dataclass(frozen=True)
class Contact:
    first_name: str
    last_name: str
    email: str | None = None
    phone: str | None = None


@dataclass(frozen=True)
class Hold:
    reference: str
    expires_at: datetime


def _reference(prefix: str) -> str:
    return prefix + "".join(secrets.choice(_ALPHABET) for _ in range(12))


def _count_party(party: Sequence[PartyItem]) -> Counter[str]:
    counts: Counter[str] = Counter()
    for item in party:
        if item.count < 1:
            raise InvalidRequest("Every passenger category needs a count of at least 1.")
        counts[item.category] += item.count
    if not counts:
        raise InvalidRequest("At least one passenger is required.")
    return counts


def _fingerprint(departure_id: int, counts: Counter[str]) -> str:
    """Identifies "the same request": same departure (so same product), same passengers."""
    parts = [str(departure_id), *(f"{code}={counts[code]}" for code in sorted(counts))]
    return hashlib.sha256("|".join(parts).encode()).hexdigest()


def _check_party(product: Product, counts: Counter[str]) -> None:
    allowed = {category.code: category for category in product.categories}
    for code in counts:
        if code not in allowed:
            raise CategoryNotAllowed(code, f"Category {code} is not sold for this product.")
    if all(allowed[code].needs_adult for code in counts):
        code = next(iter(counts))
        raise CategoryNotAllowed(code, f"Category {code} must be booked together with an adult.")
    if not product.min_party <= counts.total() <= product.max_party:
        raise PartySizeNotAllowed(product.min_party, product.max_party)


def reserve(
    session: Session,
    *,
    channel: str,
    channel_reference: str,
    external_product_id: str,
    starts_at: datetime,
    party: Sequence[PartyItem],
    actor: Actor,
    now: Clock,
) -> Hold:
    """Hold seats. Repeating a request does not hold more seats."""
    counts = _count_party(party)
    if not channel_reference:
        raise InvalidRequest("A channel reference is required.")
    listing = find_channel_product(session, channel, external_product_id)
    departure = session.scalar(
        select(Departure).where(
            Departure.product_id == listing.product_id, Departure.starts_at == starts_at
        )
    )
    if departure is None:
        if starts_at <= now():
            raise DepartureInPast("The requested departure is in the past.")
        raise DepartureNotFound("There is no departure at the requested time.")

    fingerprint = _fingerprint(departure.id, counts)
    cause = Cause(listing.channel_id, departure.id)
    with changing_run(session, departure.run_id, now, cause) as (run, moment):
        session.refresh(departure)

        # Already confirmed: the channel lost our answer and is starting again. Return the
        # original reservation, so that booking it returns the original booking.
        confirmed = session.scalar(
            select(Reservation.reference)
            .join(Booking, Booking.reservation_id == Reservation.id)
            .where(
                Booking.channel_id == listing.channel_id,
                Booking.channel_reference == channel_reference,
                Booking.fingerprint == fingerprint,
                Booking.status == "confirmed",
            )
        )
        if confirmed is not None:
            return Hold(reference=confirmed, expires_at=moment + HOLD)

        # `changing_run` has just expired overdue holds, so a held one is active. One inside its
        # grace period is past its advertised expiry, so its clock is restarted.
        active = session.scalar(
            select(Reservation).where(
                Reservation.channel_id == listing.channel_id,
                Reservation.channel_reference == channel_reference,
                Reservation.fingerprint == fingerprint,
                Reservation.status == "held",
            )
        )
        if active is not None:
            if active.expires_at <= moment:
                if seats_for_sale(listing, departure, run, 0, moment) == 0:
                    # Sales have closed: a new hour could run past the departure.
                    raise NotEnoughSeats(requested=counts.total(), available=0)
                active.expires_at = moment + HOLD
                active.held_until = active.expires_at + GRACE
            return Hold(reference=active.reference, expires_at=active.expires_at)

        if departure.starts_at <= moment:
            raise DepartureInPast("The requested departure is in the past.")
        _check_party(listing.product, counts)
        committed = committed_seats(session, [run.id], moment)[run.id]
        available = seats_for_sale(listing, departure, run, committed, moment)
        if counts.total() > available:
            raise NotEnoughSeats(requested=counts.total(), available=available)

        reservation = Reservation(
            reference=_reference("R"),
            channel_id=listing.channel_id,
            channel_reference=channel_reference,
            departure_id=departure.id,
            run_id=run.id,
            seats=counts.total(),
            fingerprint=fingerprint,
            status="held",
            expires_at=moment + HOLD,
            held_until=moment + HOLD + GRACE,
            items=[ReservationItem(category=code, count=count) for code, count in counts.items()],
        )
        session.add(reservation)
        session.flush()
        audit.record(
            session,
            at=moment,
            actor=actor,
            action="reservation.held",
            entity_type="reservation",
            entity_id=reservation.id,
            after={
                "reference": reservation.reference,
                "status": "held",
                "seats": reservation.seats,
                "run_id": run.id,
            },
        )
        session.flush()
        return Hold(reference=reservation.reference, expires_at=reservation.expires_at)


@contextmanager
def _changing_reservation(
    session: Session, channel: str, reference: str, channel_reference: str, now: Clock
) -> Iterator[tuple[Reservation, datetime]]:
    reservation = session.scalar(
        select(Reservation)
        .join(Channel)
        .where(
            Channel.code == channel,
            Reservation.reference == reference,
            Reservation.channel_reference == channel_reference,
        )
    )
    if reservation is None:
        raise ReservationNotFound("The reservation does not exist.")
    cause = Cause(reservation.channel_id, reservation.departure_id)
    with changing_run(session, reservation.run_id, now, cause) as (_, moment):
        session.refresh(reservation)
        yield reservation, moment


def cancel_reservation(
    session: Session,
    *,
    channel: str,
    reference: str,
    channel_reference: str,
    actor: Actor,
    now: Clock,
) -> None:
    """Release a hold. Succeeds if it was already released or has expired."""
    with _changing_reservation(session, channel, reference, channel_reference, now) as (
        reservation,
        moment,
    ):
        if reservation.status == "booked":
            raise ReservationNotUsable("The reservation has already been booked.")
        if reservation.status != "held":
            return
        reservation.status = "cancelled"
        audit.record(
            session,
            at=moment,
            actor=actor,
            action="reservation.cancelled",
            entity_type="reservation",
            entity_id=reservation.id,
            before={"status": "held"},
            after={"status": "cancelled"},
        )
        session.flush()


def _check_matches(
    session: Session,
    reservation: Reservation,
    external_product_id: str,
    starts_at: datetime,
    counts: Counter[str],
) -> None:
    departure = reservation.departure
    product_id = session.scalar(
        select(ChannelProduct.product_id).where(
            ChannelProduct.channel_id == reservation.channel_id,
            ChannelProduct.external_id == external_product_id,
        )
    )
    if product_id != departure.product_id:
        raise InvalidRequest("The product does not match the reservation.")
    if starts_at != departure.starts_at:
        raise InvalidRequest("The date and time do not match the reservation.")
    if counts != Counter({item.category: item.count for item in reservation.items}):
        # Give the more specific reason if there is one.
        _check_party(departure.product, counts)
        raise InvalidRequest("The passengers do not match the reservation.")


def _keep_latest_details(
    session: Session, booking: Booking, details: dict[str, Any], actor: Actor, moment: datetime
) -> None:
    """A repeated booking may carry corrected details, such as a new hotel. Keep them."""
    if booking.anonymised_at:
        return
    changed = [
        name
        for name, value in details.items()
        if value not in (None, "") and value != getattr(booking, name)
    ]
    if not changed:
        return
    for name in changed:
        setattr(booking, name, details[name])
    audit.record(
        session,
        at=moment,
        actor=actor,
        action="booking.details_updated",
        entity_type="booking",
        entity_id=booking.id,
        # Names of the fields only: their values are personal data.
        after={"fields": changed},
    )
    session.flush()


def book(
    session: Session,
    *,
    channel: str,
    reservation_reference: str,
    channel_reference: str,
    external_product_id: str,
    starts_at: datetime,
    party: Sequence[PartyItem],
    contact: Contact,
    travelers: Sequence[Contact] = (),
    currency: str | None = None,
    pickup: str | None = None,
    language: str | None = None,
    comment: str | None = None,
    actor: Actor,
    now: Clock,
) -> Booking:
    """Turn a hold into a booking. Repeating the request returns the same booking."""
    counts = _count_party(party)
    with _changing_reservation(session, channel, reservation_reference, channel_reference, now) as (
        reservation,
        moment,
    ):
        _check_matches(session, reservation, external_product_id, starts_at, counts)
        details = {
            "contact_first_name": contact.first_name,
            "contact_last_name": contact.last_name,
            "contact_email": contact.email,
            "contact_phone": contact.phone,
            "pickup": pickup,
            "language": language,
            "comment": comment,
            "travelers": [asdict(traveler) for traveler in travelers] or None,
        }

        if reservation.status == "booked":
            existing = session.scalars(
                select(Booking).where(Booking.reservation_id == reservation.id)
            ).one()
            if existing.status != "confirmed":
                raise ReservationNotUsable("The booking for this reservation was cancelled.")
            _keep_latest_details(session, existing, details, actor, moment)
            return existing
        if reservation.status != "held":
            raise ReservationNotUsable(f"The reservation is {reservation.status}.")

        reservation.status = "booked"
        booking = Booking(
            reference=_reference("HT"),
            reservation_id=reservation.id,
            channel_id=reservation.channel_id,
            channel_reference=channel_reference,
            departure_id=reservation.departure_id,
            run_id=reservation.run_id,
            seats=reservation.seats,
            fingerprint=reservation.fingerprint,
            status="confirmed",
            currency=currency,
            **details,
            passengers=[
                Passenger(
                    category=item.category,
                    retail_price=item.retail_price,
                    ticket_code=_reference("T"),
                )
                for item in party
                for _ in range(item.count)
            ],
        )
        session.add(booking)
        session.flush()
        audit.record(
            session,
            at=moment,
            actor=actor,
            action="booking.confirmed",
            entity_type="booking",
            entity_id=booking.id,
            after={
                "reference": booking.reference,
                "status": "confirmed",
                "seats": booking.seats,
                "run_id": booking.run_id,
                "reservation": reservation.reference,
            },
        )
        session.flush()
        return booking


def cancel_booking(
    session: Session,
    *,
    channel: str,
    reference: str,
    channel_reference: str,
    actor: Actor,
    now: Clock,
) -> None:
    booking = session.scalar(
        select(Booking)
        .join(Channel)
        .where(
            Channel.code == channel,
            Booking.reference == reference,
            Booking.channel_reference == channel_reference,
        )
    )
    if booking is None:
        raise BookingNotFound("The booking does not exist.")
    cause = Cause(booking.channel_id, booking.departure_id)
    with changing_run(session, booking.run_id, now, cause) as (_, moment):
        session.refresh(booking)
        if booking.status == "cancelled":
            raise BookingAlreadyCancelled("The booking is already cancelled.")
        if any(passenger.redeemed_at for passenger in booking.passengers):
            raise BookingRedeemed("The booking has already been used.")
        if booking.departure.starts_at <= moment:
            raise BookingInPast("The departure has already left.")
        booking.status = "cancelled"
        booking.cancelled_at = moment
        audit.record(
            session,
            at=moment,
            actor=actor,
            action="booking.cancelled",
            entity_type="booking",
            entity_id=booking.id,
            before={"status": "confirmed"},
            after={"status": "cancelled"},
        )
        session.flush()
