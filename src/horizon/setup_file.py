"""Loads channels, vehicles, products and departures from a TOML file.

Loading is safe to repeat: it adds what is missing and updates product settings. It never
changes an existing departure or its seats, which staff may have adjusted.
"""

from collections import Counter
from collections.abc import Iterable
from datetime import date, datetime, time, timedelta
from typing import Annotated, Any
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import select
from sqlalchemy.orm import Session

from horizon import audit
from horizon.audit import Actor
from horizon.clock import Clock
from horizon.engine import outbox
from horizon.engine.catalogue import add_departure, assign_vehicle
from horizon.engine.errors import InvalidRequest
from horizon.engine.reservations import LONGEST_HOLD
from horizon.localtime import EDMONTON, to_utc
from horizon.models import (
    Channel,
    ChannelProduct,
    Departure,
    Product,
    ProductCategory,
    Vehicle,
    VehicleAssignment,
    VehicleRun,
)

DAYS_AHEAD = 365
WEEKDAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
Name = Annotated[str, Field(min_length=1, max_length=255)]


class Strict(BaseModel):
    # A misspelt setting must be an error, not silently ignored.
    model_config = ConfigDict(extra="forbid")


class ChannelEntry(Strict):
    code: Name
    name: Name


class VehicleEntry(Strict):
    name: Name
    seats: int = Field(gt=0)


class CategoryEntry(Strict):
    code: Name
    min_age: int = Field(ge=0)
    max_age: int | None = None
    needs_adult: bool = False


class ProductEntry(Strict):
    code: Name
    name: Name
    timezone: str = EDMONTON
    min_party: int = Field(default=1, ge=1)
    max_party: int = Field(ge=1)
    # A hold taken just before sales close must end before the vehicle leaves.
    cutoff_minutes: int = Field(ge=LONGEST_HOLD // timedelta(minutes=1))
    high_demand: bool = False
    categories: list[CategoryEntry] = Field(min_length=1)
    channels: dict[str, Name]


class Stop(Strict):
    product: Name
    time: time


class ScheduleEntry(Strict):
    name: Name
    departures: list[Stop] = Field(min_length=1)
    duration_minutes: int = Field(gt=0)
    seats: int = Field(ge=0)
    vehicle: Name | None = None
    first_day: date
    last_day: date | None = None
    weekdays: list[str] = list(WEEKDAYS)

    @model_validator(mode="after")
    def _known_weekdays(self) -> "ScheduleEntry":
        if unknown := set(self.weekdays) - set(WEEKDAYS):
            raise ValueError(f"unknown weekdays: {', '.join(sorted(unknown))}")
        return self


class SetupFile(Strict):
    channels: list[ChannelEntry] = []
    vehicles: list[VehicleEntry] = []
    products: list[ProductEntry] = []
    schedules: list[ScheduleEntry] = []


def load(session: Session, setup: SetupFile, *, actor: Actor, now: Clock) -> Counter[str]:
    """Apply a file and count what was added or updated."""
    loader = _Loader(session, actor, now())
    for channel in setup.channels:
        loader.channel(channel)
    for vehicle in setup.vehicles:
        loader.vehicle(vehicle)
    for product in setup.products:
        loader.product(product)
    for schedule in setup.schedules:
        loader.schedule(schedule)
    loader.announce_new_departures()
    return loader.counts


class _Loader:
    def __init__(self, session: Session, actor: Actor, moment: datetime) -> None:
        self._session = session
        self._actor = actor
        self._moment = moment
        self._new: list[Departure] = []
        self.counts: Counter[str] = Counter()

    def _find[T: (Channel, Vehicle, Product)](self, table: type[T], key: str, value: str) -> T:
        found = self._session.scalar(select(table).where(getattr(table, key) == value))
        if found is None:
            raise InvalidRequest(f"There is no {table.__name__.lower()} {value!r}.")
        return found

    def _record(self, action: str, kind: str, id_: int, before: Any, after: Any) -> None:
        audit.record(
            self._session,
            at=self._moment,
            actor=self._actor,
            action=action,
            entity_type=kind,
            entity_id=id_,
            before=before,
            after=after,
        )
        self.counts[action] += 1

    def _upsert[T: (Channel, Vehicle, Product, ProductCategory)](
        self, table: type[T], key: dict[str, Any], values: dict[str, Any]
    ) -> T:
        kind = table.__name__.lower()
        row = self._session.scalar(select(table).filter_by(**key))
        if row is None:
            row = table(**key, **values)
            self._session.add(row)
            self._session.flush()
            self._record(f"{kind}.added", kind, row.id, None, {**key, **values})
            return row
        before = {name: getattr(row, name) for name in values}
        if before != values:
            for name, value in values.items():
                setattr(row, name, value)
            self._session.flush()
            self._record(f"{kind}.updated", kind, row.id, before, values)
        return row

    def channel(self, entry: ChannelEntry) -> None:
        self._upsert(Channel, {"code": entry.code}, {"name": entry.name})

    def vehicle(self, entry: VehicleEntry) -> None:
        in_use = self._session.scalar(
            select(Vehicle.seats)
            .join(VehicleAssignment, VehicleAssignment.vehicle_id == Vehicle.id)
            .join(VehicleRun, VehicleRun.id == VehicleAssignment.run_id)
            .where(Vehicle.name == entry.name, VehicleRun.ends_at > self._moment)
            .limit(1)
        )
        if in_use is not None and entry.seats < in_use:
            raise InvalidRequest(
                f"{entry.name} is scheduled with {in_use} seats. Lower the seats of its "
                "departures and add the smaller vehicle under a new name."
            )
        self._upsert(Vehicle, {"name": entry.name}, {"seats": entry.seats})

    def product(self, entry: ProductEntry) -> None:
        existing = self._session.scalar(select(Product.timezone).where(Product.code == entry.code))
        if existing not in (None, entry.timezone):
            raise InvalidRequest(f"The timezone of {entry.code} cannot be changed.")
        product = self._upsert(
            Product,
            {"code": entry.code},
            {
                "name": entry.name,
                "timezone": entry.timezone,
                "min_party": entry.min_party,
                "max_party": entry.max_party,
                "cutoff_seconds": entry.cutoff_minutes * 60,
                "high_demand": entry.high_demand,
            },
        )
        for category in entry.categories:
            self._upsert(
                ProductCategory,
                {"product_id": product.id, "code": category.code},
                category.model_dump(exclude={"code"}),
            )
        for code, external_id in entry.channels.items():
            channel = self._find(Channel, "code", code)
            listing = self._session.scalar(
                select(ChannelProduct).where(
                    ChannelProduct.channel_id == channel.id,
                    ChannelProduct.product_id == product.id,
                )
            )
            if listing is None:
                listing = ChannelProduct(
                    channel_id=channel.id, product_id=product.id, external_id=external_id
                )
                self._session.add(listing)
                self._session.flush()
                self._record(
                    "listing.added", "channel_product", listing.id, None, {"id": external_id}
                )
            elif listing.external_id != external_id:
                # The channel would find the old ID gone and switch the product off.
                raise InvalidRequest(
                    f"The {code} ID of {entry.code} is {listing.external_id!r} and cannot change."
                )

    def schedule(self, entry: ScheduleEntry) -> None:
        stops = [(self._find(Product, "code", s.product), s.time) for s in entry.departures]
        vehicle = self._find(Vehicle, "name", entry.vehicle) if entry.vehicle else None
        if vehicle and entry.seats > vehicle.seats:
            raise InvalidRequest(
                f"{entry.name}: {vehicle.name} has {vehicle.seats} seats, not {entry.seats}."
            )
        today = to_local_date(self._moment)
        last = entry.last_day or today + timedelta(days=DAYS_AHEAD)
        existing = self._existing(product.id for product, _ in stops)
        day = max(entry.first_day, today)
        while day <= last:
            if WEEKDAYS[day.weekday()] in entry.weekdays:
                self._one_day(entry, stops, vehicle, day, existing)
            day += timedelta(days=1)

    def _existing(self, product_ids: Iterable[int]) -> dict[tuple[int, date, time], int]:
        rows = self._session.execute(
            select(
                Departure.product_id, Departure.local_date, Departure.local_time, Departure.run_id
            ).where(Departure.product_id.in_(set(product_ids)), Departure.starts_at > self._moment)
        )
        return {(product, day, at): run for product, day, at, run in rows}

    def _one_day(
        self,
        entry: ScheduleEntry,
        stops: list[tuple[Product, time]],
        vehicle: Vehicle | None,
        day: date,
        existing: dict[tuple[int, date, time], int],
    ) -> None:
        missing = [(p, at) for p, at in stops if (p.id, day, at) not in existing]
        starts = [to_utc(day, at, product.timezone) for product, at in stops]
        if not missing or min(starts) <= self._moment:
            return
        run_ids = {existing[p.id, day, at] for p, at in stops if (p.id, day, at) in existing}
        if len(run_ids) > 1:
            raise InvalidRequest(f"{entry.name} on {day}: departures are on different vehicles.")
        ends = max(starts) + timedelta(minutes=entry.duration_minutes)
        if run_ids:
            run = self._session.get_one(VehicleRun, run_ids.pop())
            if min(starts) < run.starts_at or ends > run.ends_at:
                # The vehicle may be on another run then, selling its seats twice.
                raise InvalidRequest(
                    f"{entry.name} on {day}: the new departure does not fit in the time the "
                    "vehicle is scheduled for. Put it in a schedule of its own."
                )
        else:
            run = VehicleRun(
                name=f"{entry.name} {day}",
                starts_at=min(starts),
                ends_at=ends,
                seats_sellable=entry.seats,
            )
            self._session.add(run)
            self._session.flush()
            if vehicle:
                assign_vehicle(self._session, run, vehicle)
            self._record("run.added", "vehicle_run", run.id, None, {"seats_sellable": entry.seats})
        for product, at in missing:
            self._new.append(add_departure(self._session, product, run, day, at))
            self.counts["departure.added"] += 1

    def announce_new_departures(self) -> None:
        by_product: dict[int, list[int]] = {}
        for departure in self._new:
            by_product.setdefault(departure.product_id, []).append(departure.id)
        for product_id, departures in by_product.items():
            for channel_id in self._session.scalars(
                select(ChannelProduct.channel_id).where(ChannelProduct.product_id == product_id)
            ).all():
                outbox.add(self._session, channel_id, sorted(departures), self._moment)


def to_local_date(moment: datetime) -> date:
    return moment.astimezone(ZoneInfo(EDMONTON)).date()
