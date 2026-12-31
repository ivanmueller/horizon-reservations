"""What the staff page shows. Reads only."""

from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session, joinedload, selectinload

from horizon.engine.inventory import committed_seats, seats_for_sale
from horizon.models import (
    AuditEvent,
    Booking,
    Channel,
    ChannelProduct,
    Departure,
    Product,
    Vehicle,
    VehicleAssignment,
    VehicleRun,
)

MOST_RESULTS = 50


@dataclass
class DepartureView:
    departure: Departure
    status: str
    booked: int
    bookings: Sequence[Booking] = ()

    @property
    def local(self) -> datetime:
        return self.departure.starts_at.astimezone(ZoneInfo(self.departure.product.timezone))


@dataclass
class RunView:
    run: VehicleRun
    taken: int
    vehicles: list[str]
    departures: list[DepartureView] = field(default_factory=list)

    @property
    def left(self) -> int:
        return max(0, self.run.seats_sellable - self.taken)

    @property
    def booked(self) -> int:
        return sum(view.booked for view in self.departures)

    @property
    def held(self) -> int:
        return max(0, self.taken - self.booked)


def party(booking: Booking) -> str:
    counts = Counter(passenger.category for passenger in booking.passengers)
    return ", ".join(f"{count} {code.lower()}" for code, count in counts.items())


def travelers(booking: Booking) -> list[str]:
    """Names of the group, when the channel gave more than the contact."""
    names = [
        f"{person.get('first_name') or ''} {person.get('last_name') or ''}".strip()
        for person in booking.travelers or []
    ]
    return [name for name in names if name]


def _status(
    departure: Departure, run: VehicleRun, taken: int, listings: list[ChannelProduct], now: datetime
) -> str:
    if departure.cancelled_at:
        return "cancelled"
    if departure.starts_at <= now:
        return "departed"
    if departure.blocked:
        return "stopped"
    if not departure.product.active or not any(listing.active for listing in listings):
        return "paused"
    if departure.starts_at - timedelta(seconds=departure.product.cutoff_seconds) <= now:
        return "closed"
    seats = max(seats_for_sale(listing, departure, run, taken, now) for listing in listings)
    return "on sale" if seats else "full"


def _views(session: Session, departures: Sequence[Departure], now: datetime) -> list[RunView]:
    run_ids = {departure.run_id for departure in departures}
    taken = committed_seats(session, run_ids, now)
    booked: dict[int, int] = {
        departure_id: int(seats)
        for departure_id, seats in session.execute(
            select(Booking.departure_id, func.sum(Booking.seats))
            .where(Booking.run_id.in_(run_ids), Booking.status == "confirmed")
            .group_by(Booking.departure_id)
        )
    }
    listings: dict[int, list[ChannelProduct]] = {}
    for listing in session.scalars(
        select(ChannelProduct)
        .where(ChannelProduct.product_id.in_({d.product_id for d in departures}))
        .options(joinedload(ChannelProduct.product))
    ):
        listings.setdefault(listing.product_id, []).append(listing)
    vehicles: dict[int, list[str]] = {}
    for run_id, name in session.execute(
        select(VehicleAssignment.run_id, Vehicle.name)
        .join(Vehicle, Vehicle.id == VehicleAssignment.vehicle_id)
        .where(VehicleAssignment.run_id.in_(run_ids))
        .order_by(Vehicle.name)
    ):
        vehicles.setdefault(run_id, []).append(name)
    runs = {
        run.id: RunView(run, taken[run.id], vehicles.get(run.id, []))
        for run in session.scalars(select(VehicleRun).where(VehicleRun.id.in_(run_ids)))
    }
    for departure in departures:
        view = runs[departure.run_id]
        status = _status(
            departure, view.run, view.taken, listings.get(departure.product_id, []), now
        )
        view.departures.append(DepartureView(departure, status, booked.get(departure.id, 0)))
    return sorted(runs.values(), key=lambda view: view.departures[0].departure.starts_at)


def _departures() -> Any:
    return select(Departure).options(joinedload(Departure.product)).order_by(Departure.starts_at)


def day(session: Session, when: date, now: datetime) -> list[RunView]:
    departures = session.scalars(_departures().where(Departure.local_date == when)).all()
    return _views(session, departures, now) if departures else []


def cancelled_with_bookings(session: Session, now: datetime) -> list[tuple[Departure, int]]:
    """Cancelled tours whose customers have not all been cancelled yet."""
    rows = session.execute(
        select(Departure, func.count(Booking.id))
        .join(Booking, Booking.departure_id == Departure.id)
        .where(
            Departure.cancelled_at.isnot(None),
            Departure.starts_at > now - timedelta(days=30),
            Booking.status == "confirmed",
        )
        .options(joinedload(Departure.product))
        .group_by(Departure.id)
        .order_by(Departure.starts_at)
    )
    return [(departure, count) for departure, count in rows]


def _bookings() -> Any:
    return select(Booking).options(
        selectinload(Booking.passengers),
        joinedload(Booking.departure).joinedload(Departure.product),
    )


def run(session: Session, run_id: int, now: datetime) -> RunView | None:
    departures = session.scalars(_departures().where(Departure.run_id == run_id)).all()
    if not departures:
        return None
    [view] = _views(session, departures, now)
    for item in view.departures:
        item.bookings = session.scalars(
            _bookings()
            .where(Booking.departure_id == item.departure.id, Booking.status == "confirmed")
            .order_by(Booking.contact_last_name, Booking.id)
        ).all()
    return view


def history(session: Session, view: RunView) -> Sequence[AuditEvent]:
    """Changes staff made to a run and its departures."""
    ids = [item.departure.id for item in view.departures]
    return session.scalars(
        select(AuditEvent)
        .where(
            or_(
                (AuditEvent.entity_type == "vehicle_run") & (AuditEvent.entity_id == view.run.id),
                (AuditEvent.entity_type == "departure") & AuditEvent.entity_id.in_(ids),
            ),
            AuditEvent.reason.isnot(None),
        )
        .order_by(AuditEvent.id.desc())
        .limit(MOST_RESULTS)
    ).all()


def search(session: Session, words: str) -> Sequence[Booking]:
    """Bookings by reference, name, email or phone; the latest first."""
    query = _bookings().order_by(Booking.id.desc()).limit(MOST_RESULTS)
    name = Booking.contact_first_name + " " + Booking.contact_last_name
    for word in words.split()[:5]:
        query = query.where(
            or_(
                func.upper(Booking.reference) == word.upper(),
                func.upper(Booking.channel_reference) == word.upper(),
                name.icontains(word, autoescape=True),
                Booking.contact_email.icontains(word, autoescape=True),
                Booking.contact_phone.contains(word, autoescape=True),
            )
        )
    return session.scalars(query).all()


def listings(session: Session) -> Sequence[tuple[ChannelProduct, Channel]]:
    rows = session.execute(
        select(ChannelProduct, Channel)
        .join(Channel, Channel.id == ChannelProduct.channel_id)
        .join(Product, Product.id == ChannelProduct.product_id)
        .options(joinedload(ChannelProduct.product))
        .order_by(Product.name, Channel.name)
    )
    return [(listing, channel) for listing, channel in rows]
