import itertools
import os
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta

import pytest
from alembic import command
from alembic.config import Config
from gyg_client import Gyg
from sqlalchemy import Engine, delete, make_url, select, text
from sqlalchemy.orm import Session

from horizon.audit import Actor
from horizon.config import Environment, get_settings
from horizon.db import label_database, make_engine
from horizon.engine import inventory, reservations
from horizon.engine.catalogue import add_departure, assign_vehicle
from horizon.engine.reservations import Contact, PartyItem
from horizon.models import (
    Channel,
    ChannelProduct,
    Departure,
    NotificationOutbox,
    Product,
    ProductCategory,
    Vehicle,
    VehicleRun,
)

DEFAULT_URL = "postgresql+psycopg://horizon:horizon@localhost/horizon_test"
START = datetime(2027, 1, 10, 15, 0, tzinfo=UTC)
TRAVEL_DATE = date(2027, 1, 15)
ACTOR = Actor("test:suite", request_id="req-1")


@pytest.fixture(scope="session")
def database_url() -> str:
    url = os.environ.get("HORIZON_TEST_DATABASE_URL", DEFAULT_URL)
    # The schema is wiped below, so never accept a database not meant for tests.
    if not (make_url(url).database or "").endswith("_test"):
        pytest.exit("The test database name must end in _test.", returncode=2)
    return url


@pytest.fixture(scope="session")
def db(database_url: str) -> Engine:
    os.environ["HORIZON_ENVIRONMENT"] = "test"
    os.environ["HORIZON_DATABASE_URL"] = database_url
    get_settings.cache_clear()
    engine = make_engine(database_url)
    with engine.begin() as connection:
        connection.execute(text("DROP SCHEMA public CASCADE"))
        connection.execute(text("CREATE SCHEMA public"))
    command.upgrade(Config("alembic.ini"), "head")
    label_database(engine, Environment.TEST)
    return engine


@dataclass
class FakeClock:
    time: datetime = START

    def __call__(self) -> datetime:
        return self.time

    def advance(self, **kwargs: float) -> None:
        self.time += timedelta(**kwargs)


_numbers = itertools.count(1)


@dataclass
class World:
    """Synthetic data: one bus sold through two products, on two channels."""

    db: Engine
    clock: FakeClock
    n: int = field(default_factory=lambda: next(_numbers))
    run_id: int = 0
    starts_at: datetime = START

    def __post_init__(self) -> None:
        with Session(self.db) as s, s.begin():
            run = VehicleRun(
                name=f"TEST run {self.n}",
                starts_at=datetime(2027, 1, 15, 14, tzinfo=UTC),
                ends_at=datetime(2027, 1, 15, 22, tzinfo=UTC),
                seats_sellable=10,
            )
            bus = Vehicle(name=f"WORLD bus {self.n}", seats=14)
            channels = [Channel(code=self.channel(k), name=k) for k in ("gyg", "web")]
            s.add_all([run, bus, *channels])
            s.flush()
            assign_vehicle(s, run, bus)
            for letter in "ab":
                product = Product(
                    code=self.product(letter),
                    name=f"TEST {letter}",
                    timezone="America/Edmonton",
                    max_party=8,
                    cutoff_seconds=7200,
                    categories=[
                        ProductCategory(code="ADULT", min_age=13),
                        ProductCategory(code="CHILD", min_age=3, max_age=12, needs_adult=True),
                        ProductCategory(code="INFANT", min_age=0, max_age=2, needs_adult=True),
                    ],
                )
                s.add(product)
                s.flush()
                s.add_all(
                    ChannelProduct(channel_id=c.id, product_id=product.id, external_id=product.code)
                    for c in channels
                )
                departure = add_departure(s, product, run, TRAVEL_DATE, time(8))
            self.run_id = run.id
            self.starts_at = departure.starts_at

    def channel(self, kind: str) -> str:
        return f"{kind}-{self.n}"

    def product(self, letter: str) -> str:
        return f"TEST-{self.n}-{letter}"

    def notify(self, *kinds: str, high_demand: bool = False) -> None:
        with self.session() as s, s.begin():
            for kind in kinds:
                s.scalars(
                    select(Channel).where(Channel.code == self.channel(kind))
                ).one().notify_availability = True
            for letter in "ab":
                s.scalars(
                    select(Product).where(Product.code == self.product(letter))
                ).one().high_demand = high_demand

    def queued(self, kind: str = "gyg") -> str:
        """The products waiting to be announced to a channel, such as "ab"."""
        with self.session() as s:
            codes = s.scalars(
                select(Product.code)
                .join(Departure)
                .join(NotificationOutbox)
                .join(Channel)
                .where(Channel.code == self.channel(kind))
                .order_by(Product.code)
            )
            return "".join(code[-1] for code in codes)

    def clear_queue(self) -> None:
        with self.session() as s, s.begin():
            s.execute(
                delete(NotificationOutbox).where(
                    NotificationOutbox.departure_id.in_(
                        select(Departure.id).where(Departure.run_id == self.run_id)
                    )
                )
            )

    def session(self) -> Session:
        return Session(self.db, expire_on_commit=False)

    def reserve(self, ref="GYG1", party=None, product="a", channel="gyg", starts_at=None):
        with self.session() as s, s.begin():
            return reservations.reserve(
                s,
                channel=self.channel(channel),
                channel_reference=ref,
                external_product_id=self.product(product),
                starts_at=starts_at or self.starts_at,
                party=adults(2) if party is None else party,
                actor=ACTOR,
                now=self.clock,
            )

    def book(self, hold, ref="GYG1", party=None, channel="gyg", product="a", **kwargs):
        with self.session() as s, s.begin():
            booking = reservations.book(
                s,
                channel=self.channel(channel),
                reservation_reference=hold.reference,
                channel_reference=ref,
                external_product_id=self.product(product),
                starts_at=self.starts_at,
                party=party or adults(2),
                contact=Contact("Zoë", "山田"),
                actor=ACTOR,
                now=self.clock,
                **kwargs,
            )
            _ = booking.passengers
            return booking

    def cancel_reservation(self, reference, ref="GYG1", channel="gyg"):
        with self.session() as s, s.begin():
            reservations.cancel_reservation(
                s,
                channel=self.channel(channel),
                reference=reference,
                channel_reference=ref,
                actor=ACTOR,
                now=self.clock,
            )

    def cancel_booking(self, reference, ref="GYG1", channel="gyg"):
        with self.session() as s, s.begin():
            reservations.cancel_booking(
                s,
                channel=self.channel(channel),
                reference=reference,
                channel_reference=ref,
                actor=ACTOR,
                now=self.clock,
            )

    def change_seats(self, **kwargs):
        kwargs.setdefault("reason", "test")
        with self.session() as s, s.begin():
            return inventory.change_seats(s, self.run_id, actor=ACTOR, now=self.clock, **kwargs)

    def seats(self, product="a", channel="gyg") -> int:
        with self.session() as s:
            [found] = inventory.availability(
                s,
                self.channel(channel),
                self.product(product),
                self.starts_at,
                self.starts_at,
                self.clock,
            )
            return found.seats


def one_round(worker) -> bool:
    """Run a worker once and let go of its lock, which other tests need."""
    try:
        return worker.run_round()
    finally:
        worker.close()


def adults(count: int, price: int | None = None) -> list[PartyItem]:
    return [PartyItem("ADULT", count, price)]


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def gyg(world: "World", database_url: str):
    client = Gyg(world, database_url)
    yield client
    client.engine.dispose()


@pytest.fixture
def world(db: Engine, clock: FakeClock) -> World:
    return World(db, clock)
