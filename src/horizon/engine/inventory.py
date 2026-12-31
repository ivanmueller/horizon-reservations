"""Seats: the single calculation of what can be sold, and changes to it.

Anything that changes seats must do so inside `changing_run`. That makes requests for the
same run wait for each other, and tells channels when seats sell out or open up. A
transaction must change only one run, which rules out deadlocks.
"""

from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import ColumnElement, func, select, update
from sqlalchemy.orm import Session, contains_eager, joinedload

from horizon import audit
from horizon.audit import Actor
from horizon.clock import Clock
from horizon.engine import outbox
from horizon.engine.errors import (
    DepartureInPast,
    DepartureNotFound,
    InvalidRequest,
    ProductNotFound,
    SeatChangeRejected,
)
from horizon.models import (
    Booking,
    Channel,
    ChannelProduct,
    Departure,
    Product,
    Reservation,
    Vehicle,
    VehicleAssignment,
    VehicleRun,
)


@dataclass(frozen=True)
class DepartureAvailability:
    starts_at: datetime
    timezone: str
    seats: int
    cutoff_seconds: int


@dataclass(frozen=True)
class Cause:
    """The channel and departure behind a change: that channel already knows about it."""

    channel_id: int
    departure_id: int


@dataclass(frozen=True)
class SeatChange:
    before: int
    after: int
    committed: int

    @property
    def available(self) -> int:
        return self.after - self.committed


def find_channel_product(session: Session, channel: str, external_id: str) -> ChannelProduct:
    found = session.scalar(
        select(ChannelProduct)
        .join(Channel)
        .join(ChannelProduct.product)
        .options(contains_eager(ChannelProduct.product))
        .where(Channel.code == channel, ChannelProduct.external_id == external_id)
    )
    if found is None:
        raise ProductNotFound(f"Unknown product {external_id!r}.")
    return found


@contextmanager
def changing_run(
    session: Session, run_id: int, now: Clock, cause: Cause | None = None
) -> Iterator[tuple[VehicleRun, datetime]]:
    """Lock a run, tidy its overdue holds, and give it with the time after any wait.

    On leaving, queue a notification for every channel whose view changed enough.
    """
    run = session.scalars(
        select(VehicleRun)
        .where(VehicleRun.id == run_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    ).one()
    moment = now()
    before = _seats_by_listing(session, run, moment, fresh=True)
    _expire_overdue_holds(session, run_id, moment)
    yield run, moment
    session.flush()
    after = _seats_by_listing(session, run, moment)
    for (listing, departure), seats in after.items():
        known = cause == Cause(listing.channel_id, departure.id)
        if outbox.worth_announcing(
            before.get((listing, departure), 0), seats, departure, moment, channel_knows=known
        ):
            outbox.add(session, listing.channel_id, [departure.id], moment)


def _expire_overdue_holds(session: Session, run_id: int, moment: datetime) -> None:
    expired = session.scalars(
        update(Reservation)
        .where(
            Reservation.run_id == run_id,
            Reservation.status == "held",
            Reservation.held_until <= moment,
        )
        .values(status="expired")
        .returning(Reservation.id)
    ).all()
    for reservation_id in expired:
        audit.record(
            session,
            at=moment,
            actor=audit.SYSTEM,
            action="reservation.expired",
            entity_type="reservation",
            entity_id=reservation_id,
            before={"status": "held"},
            after={"status": "expired"},
        )


def _seats_by_listing(
    session: Session, run: VehicleRun, moment: datetime, *, fresh: bool = False
) -> dict[tuple[ChannelProduct, Departure], int]:
    """What each notified channel may sell of each departure on the run.

    Goes by recorded status, so an overdue hold counts until it is marked expired. That
    is what makes its expiry show up as a change.
    """
    listings = session.execute(
        select(ChannelProduct, Departure)
        .join(Departure, Departure.product_id == ChannelProduct.product_id)
        .join(Channel, Channel.id == ChannelProduct.channel_id)
        .options(joinedload(ChannelProduct.product), joinedload(Departure.product))
        .where(Departure.run_id == run.id, Channel.notify_availability)
        .order_by(Departure.id)
        .execution_options(populate_existing=fresh)
    ).all()
    if not listings:
        return {}
    committed = sum(
        session.scalar(
            select(func.coalesce(func.sum(table.seats), 0)).where(
                table.run_id == run.id, table.status == status
            )
        )
        or 0
        for table, status in ((Booking, "confirmed"), (Reservation, "held"))
    )
    return {
        (listing, departure): seats_for_sale(listing, departure, run, int(committed), moment)
        for listing, departure in listings
    }


def taken_seats(moment: datetime) -> ColumnElement[Any]:
    """The seats taken on a run, as a column for a query on `VehicleRun`.

    Bookings and holds must be counted in one statement. With two, a hold that becomes a
    booking in between would be missed by both, and its seats would look free.
    """
    booked = select(func.coalesce(func.sum(Booking.seats), 0)).where(
        Booking.run_id == VehicleRun.id, Booking.status == "confirmed"
    )
    held = select(func.coalesce(func.sum(Reservation.seats), 0)).where(
        Reservation.run_id == VehicleRun.id,
        Reservation.status == "held",
        Reservation.held_until > moment,
    )
    return (
        booked.correlate(VehicleRun).scalar_subquery()
        + held.correlate(VehicleRun).scalar_subquery()
    )


def committed_seats(session: Session, run_ids: Iterable[int], moment: datetime) -> dict[int, int]:
    """Seats taken per run by confirmed bookings and by holds that are still active."""
    query = select(VehicleRun.id, taken_seats(moment)).where(VehicleRun.id.in_(set(run_ids)))
    return {run_id: int(taken) for run_id, taken in session.execute(query)}


def seats_for_sale(
    listing: ChannelProduct, departure: Departure, run: VehicleRun, committed: int, moment: datetime
) -> int:
    """What a channel may sell now. Availability and reservations must both use this."""
    product = listing.product
    closes_at = departure.starts_at - timedelta(seconds=product.cutoff_seconds)
    if not (listing.active and product.active) or departure.blocked or moment >= closes_at:
        return 0
    return max(0, run.seats_sellable - committed)


def availability(
    session: Session, channel: str, external_id: str, start: datetime, end: datetime, now: Clock
) -> list[DepartureAvailability]:
    """Every departure in the range, start and end included, even those with no seats."""
    if end < start:
        raise InvalidRequest("The end of the range is before its start.")
    listing = find_channel_product(session, channel, external_id)
    moment = now()
    rows = session.execute(
        select(Departure, VehicleRun, taken_seats(moment))
        .join(VehicleRun, VehicleRun.id == Departure.run_id)
        .where(
            Departure.product_id == listing.product_id,
            Departure.starts_at.between(start, end),
        )
        .order_by(Departure.starts_at)
    ).all()
    return [
        DepartureAvailability(
            starts_at=departure.starts_at,
            timezone=listing.product.timezone,
            seats=seats_for_sale(listing, departure, run, int(taken), moment),
            cutoff_seconds=listing.product.cutoff_seconds,
        )
        for departure, run, taken in rows
    ]


def find_departure(session: Session, product_code: str, starts_at: datetime) -> Departure:
    departure = session.scalar(
        select(Departure)
        .join(Product)
        .where(Product.code == product_code, Departure.starts_at == starts_at)
    )
    if departure is None:
        raise DepartureNotFound(f"There is no departure of {product_code} at that time.")
    return departure


def change_seats(
    session: Session,
    run_id: int,
    *,
    set_to: int | None = None,
    change_by: int | None = None,
    actor: Actor,
    reason: str,
    now: Clock,
) -> SeatChange:
    """Raise or lower the seats this system may sell on a run.

    The number cannot go below seats already sold or held. Setting it to exactly that
    number stops further sales.
    """
    if (set_to is None) == (change_by is None):
        raise InvalidRequest("Give either a new number of seats or a change, not both.")
    if not reason.strip():
        raise InvalidRequest("A reason is required.")
    with changing_run(session, run_id, now) as (run, moment):
        before = run.seats_sellable
        after = set_to if set_to is not None else before + (change_by or 0)

        committed = committed_seats(session, [run_id], moment)[run_id]
        if after < committed:
            raise SeatChangeRejected(
                f"{committed} seats are already sold or held, so the limit cannot be {after}."
            )
        physical = session.scalar(
            select(func.sum(Vehicle.seats))
            .join(VehicleAssignment, VehicleAssignment.vehicle_id == Vehicle.id)
            .where(VehicleAssignment.run_id == run_id)
        )
        if physical is not None and after > physical:
            raise SeatChangeRejected(
                f"The assigned vehicles have {physical} seats, so the limit cannot be {after}."
            )
        run.seats_sellable = after
        audit.record(
            session,
            at=moment,
            actor=actor,
            action="run.seats_changed",
            entity_type="vehicle_run",
            entity_id=run_id,
            before={"seats_sellable": before},
            after={"seats_sellable": after},
            reason=reason,
        )
    return SeatChange(before=before, after=after, committed=committed)


def set_blocked(
    session: Session, departure: Departure, blocked: bool, *, actor: Actor, reason: str, now: Clock
) -> None:
    """Stop or restart sales of one departure. Existing holds and bookings are kept."""
    if not reason.strip():
        raise InvalidRequest("A reason is required.")
    with changing_run(session, departure.run_id, now) as (_, moment):
        session.refresh(departure)
        if departure.cancelled_at and not blocked:
            raise InvalidRequest("This departure is cancelled. Undo the cancellation first.")
        before = departure.blocked
        departure.blocked = blocked
        audit.record(
            session,
            at=moment,
            actor=actor,
            action="departure.blocked" if blocked else "departure.unblocked",
            entity_type="departure",
            entity_id=departure.id,
            before={"blocked": before},
            after={"blocked": blocked},
            reason=reason,
        )


def set_departure_cancelled(
    session: Session,
    departure: Departure,
    cancelled: bool,
    *,
    actor: Actor,
    reason: str,
    now: Clock,
) -> None:
    """Record that a tour will not run, and stop its sales.

    Its bookings are kept: only the channel can cancel and refund them, and it then tells
    us. Undoing the cancellation does not restart sales.
    """
    if not reason.strip():
        raise InvalidRequest("A reason is required.")
    with changing_run(session, departure.run_id, now) as (_, moment):
        session.refresh(departure)
        if (departure.cancelled_at is not None) == cancelled:
            return
        if departure.starts_at <= moment:
            raise DepartureInPast("This departure has already left.")
        before = {"blocked": departure.blocked, "cancelled": not cancelled}
        departure.blocked = True
        departure.cancelled_at = moment if cancelled else None
        audit.record(
            session,
            at=moment,
            actor=actor,
            action="departure.cancelled" if cancelled else "departure.cancellation_undone",
            entity_type="departure",
            entity_id=departure.id,
            before=before,
            after={"blocked": True, "cancelled": cancelled},
            reason=reason,
        )


def set_listing_active(
    session: Session,
    channel: str,
    external_id: str,
    active: bool,
    *,
    actor: Actor,
    reason: str,
    now: Clock,
) -> None:
    """Pause or resume a whole product on one channel. A paused product shows no seats."""
    if not reason.strip():
        raise InvalidRequest("A reason is required.")
    listing = find_channel_product(session, channel, external_id)
    moment = now()
    if listing.active == active:
        return
    listing.active = active
    audit.record(
        session,
        at=moment,
        actor=actor,
        action="listing.resumed" if active else "listing.paused",
        entity_type="channel_product",
        entity_id=listing.id,
        before={"active": not active},
        after={"active": active},
        reason=reason,
    )
    session.flush()
    departures = session.scalars(
        select(Departure.id)
        .where(Departure.product_id == listing.product_id, Departure.starts_at > moment)
        .order_by(Departure.id)
    ).all()
    outbox.add(session, listing.channel_id, departures, moment)


def expire_holds(session: Session, run_id: int, now: Clock) -> None:
    with changing_run(session, run_id, now):
        pass


def runs_with_overdue_holds(session: Session, now: Clock) -> list[int]:
    return list(
        session.scalars(
            select(Reservation.run_id)
            .where(Reservation.status == "held", Reservation.held_until <= now())
            .distinct()
        )
    )
