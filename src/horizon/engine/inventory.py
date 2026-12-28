"""Seats: the single calculation of what can be sold, and changes to it.

Anything that changes seats must first call `lock_run`. That makes requests for the same
run wait for each other. A transaction must lock only one run, which rules out deadlocks.
"""

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import func, select, update
from sqlalchemy.orm import Session, contains_eager

from horizon import audit
from horizon.audit import Actor
from horizon.clock import Clock
from horizon.engine.errors import (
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


def lock_run(session: Session, run_id: int, now: Clock) -> tuple[VehicleRun, datetime]:
    """Lock a run, tidy its overdue holds, and return it with the time after any wait."""
    run = session.scalars(
        select(VehicleRun)
        .where(VehicleRun.id == run_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    ).one()
    moment = now()
    session.execute(
        update(Reservation)
        .where(
            Reservation.run_id == run_id,
            Reservation.status == "held",
            Reservation.held_until <= moment,
        )
        .values(status="expired")
    )
    return run, moment


def committed_seats(session: Session, run_ids: Iterable[int], moment: datetime) -> dict[int, int]:
    """Seats taken per run by confirmed bookings and by holds that are still active."""
    ids = set(run_ids)
    taken = dict.fromkeys(ids, 0)
    for query in (
        select(Booking.run_id, func.sum(Booking.seats)).where(
            Booking.run_id.in_(ids), Booking.status == "confirmed"
        ),
        select(Reservation.run_id, func.sum(Reservation.seats)).where(
            Reservation.run_id.in_(ids),
            Reservation.status == "held",
            Reservation.held_until > moment,
        ),
    ):
        for run_id, seats in session.execute(query.group_by(query.selected_columns[0])):
            taken[run_id] += int(seats)
    return taken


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
    rows = session.execute(
        select(Departure, VehicleRun)
        .join(VehicleRun, VehicleRun.id == Departure.run_id)
        .where(
            Departure.product_id == listing.product_id,
            Departure.starts_at.between(start, end),
        )
        .order_by(Departure.starts_at)
    ).all()
    moment = now()
    committed = committed_seats(session, (run.id for _, run in rows), moment)
    return [
        DepartureAvailability(
            starts_at=departure.starts_at,
            timezone=listing.product.timezone,
            seats=seats_for_sale(listing, departure, run, committed[run.id], moment),
            cutoff_seconds=listing.product.cutoff_seconds,
        )
        for departure, run in rows
    ]


def find_run_id(session: Session, product_code: str, starts_at: datetime) -> int:
    run_id = session.scalar(
        select(Departure.run_id)
        .join(Product)
        .where(Product.code == product_code, Departure.starts_at == starts_at)
    )
    if run_id is None:
        raise DepartureNotFound(f"No departure of {product_code!r} at {starts_at}.")
    return run_id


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
    run, moment = lock_run(session, run_id, now)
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
    session.flush()
    return SeatChange(before=before, after=after, committed=committed)
