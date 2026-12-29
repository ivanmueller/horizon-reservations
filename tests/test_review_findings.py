"""One test per accepted finding of the independent review of 2026-12-29.

Each failed before its fix. The names give the finding's number.
"""

import tomllib
from datetime import timedelta

import httpx
import pytest
from alembic import command
from alembic.config import Config
from conftest import ACTOR, adults
from pydantic import ValidationError
from sqlalchemy import event, select, text
from sqlalchemy.orm import Session
from test_notifications import FakeGyg, block
from test_staff_tools import small_file

from horizon import setup_file
from horizon.channels.gyg.errors import from_validation
from horizon.channels.gyg.gateway import redact
from horizon.channels.gyg.generated.supplier_api import ReservationRequest
from horizon.channels.gyg.notifier import Notifier
from horizon.config import Environment, GygSettings, get_settings
from horizon.db import EnvironmentMismatch, label_database, make_engine
from horizon.engine import inventory, outbox
from horizon.engine.errors import InvalidRequest, NotEnoughSeats, ReservationNotUsable
from horizon.models import Booking, Channel, Product, VehicleRun
from horizon.release import prepare_database
from horizon.retention import anonymise_old_bookings
from horizon.worker import Worker


def load(world, content):
    parsed = setup_file.SetupFile.model_validate(tomllib.loads(content))
    with world.session() as s, s.begin():
        return setup_file.load(s, parsed, actor=ACTOR, now=world.clock)


@pytest.fixture
def fake():
    return FakeGyg()


@pytest.fixture
def notifier(world, fake):
    client = httpx.Client(
        base_url="https://gyg.invalid/sandbox",
        auth=("synthetic", "synthetic"),
        transport=httpx.MockTransport(fake),
    )
    world.notify("gyg")
    return Notifier(world.db, client, world.clock, world.channel("gyg"))


# --- P1-01: one vehicle in two places ---


@pytest.mark.parametrize("extra", ["13:30:00", "09:30:00", "07:00:00"])
def test_p1_01_a_new_departure_must_fit_the_vehicles_scheduled_time(world, extra):
    load(world, small_file(world.n))  # 08:00 plus 120 minutes
    more = f', {{ product = "FILE-{world.n}", time = {extra} }}'
    with pytest.raises(InvalidRequest, match="scheduled"):
        load(world, small_file(world.n, second=more))


def test_p1_01_the_engine_refuses_it_too(world):
    from horizon.engine.catalogue import add_departure

    with world.session() as s, s.begin():
        run = s.get_one(VehicleRun, world.run_id)
        product = s.scalars(select(Product).where(Product.code == world.product("a"))).one()
        late = run.ends_at.astimezone() + timedelta(hours=1)
        with pytest.raises(InvalidRequest, match="scheduled"):
            add_departure(s, product, run, late.date(), late.time().replace(tzinfo=None))


# --- P1-02: a booking confirmed while seats are being counted ---


def interrupt(engine, action):
    """Run `action` once, just after the next statement that reads bookings or seats."""
    done = []

    def after(conn, cursor, statement, *_):
        if not done and "sum(bookings.seats)" in statement:
            done.append(True)
            action()

    event.listen(engine, "after_cursor_execute", after)

    def stop():
        event.remove(engine, "after_cursor_execute", after)
        assert done, "The booking was never confirmed during the count."

    return stop


def test_p1_02_availability_never_misses_a_booking_being_confirmed(world):
    world.change_seats(set_to=8)
    hold = world.reserve(party=adults(8))
    stop = interrupt(world.db, lambda: world.book(hold, party=adults(8)))
    try:
        assert world.seats("a") == 0
    finally:
        stop()


def test_p1_02_notifications_never_miss_it_either(world, notifier, fake):
    world.change_seats(set_to=8)
    hold = world.reserve(party=adults(8))
    with world.session() as s, s.begin():
        departure = inventory.find_departure(s, world.product("b"), world.starts_at)
        channel = s.scalars(select(Channel).where(Channel.code == world.channel("gyg"))).one()
        outbox.add(s, channel.id, [departure.id], world.clock())
    stop = interrupt(world.db, lambda: world.book(hold, party=adults(8)))
    try:
        notifier.send_round()
    finally:
        stop()
    assert set(fake.vacancies()) == {0}


# --- P1-04: the safe half; the rest needs an answer from GetYourGuide ---


def test_p1_04_a_late_book_for_a_cancelled_booking_takes_no_seats(world):
    first = world.reserve(party=adults(2))
    booking = world.book(first)
    amended = world.reserve(party=adults(3))
    world.book(amended, party=adults(3))
    world.cancel_booking(booking.reference)
    with pytest.raises(ReservationNotUsable):
        world.book(first)
    assert world.seats("a") == 7


# --- P1-05: two workers ---


def test_p1_05_only_one_worker_works_until_it_stops(world, clock, notifier, fake):
    first, second = Worker(world.db, clock, notifier), Worker(world.db, clock, notifier)
    try:
        assert first.run_round() is True
        assert second.run_round() is False
        assert first.run_round() is True
        first.close()
        assert second.run_round() is True
        assert first.run_round() is False
    finally:
        first.close()
        second.close()


def test_p1_05_a_worker_that_lost_its_connection_stands_by(world, clock):
    first, second = Worker(world.db, clock, None), Worker(world.db, clock, None)
    try:
        assert first.run_round()
        with world.db.connect() as connection:
            connection.execute(
                text(
                    "SELECT pg_terminate_backend(pid) FROM pg_locks WHERE locktype = 'advisory'"
                    " AND database = (SELECT oid FROM pg_database"
                    " WHERE datname = current_database())"
                )
            )
        assert second.run_round() is True
        first.run_round()
        assert first.run_round() is False
    finally:
        first.close()
        second.close()


# --- P2-01: the wrong database ---


@pytest.fixture
def other_database(db, database_url):
    name = "horizon_guard_test"
    with db.connect().execution_options(isolation_level="AUTOCOMMIT") as connection:
        connection.execute(text(f"DROP DATABASE IF EXISTS {name} WITH (FORCE)"))
        connection.execute(text(f"CREATE DATABASE {name}"))
    engine = make_engine(db.url.set(database=name).render_as_string(hide_password=False))
    yield engine
    engine.dispose()
    with db.connect().execution_options(isolation_level="AUTOCOMMIT") as connection:
        connection.execute(text(f"DROP DATABASE {name} WITH (FORCE)"))


@pytest.fixture
def settings_for_other(other_database, monkeypatch):
    url = other_database.url.render_as_string(hide_password=False)
    monkeypatch.setenv("HORIZON_DATABASE_URL", url)
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def test_p2_01_another_environments_database_is_left_untouched(
    other_database, settings_for_other, monkeypatch
):
    monkeypatch.setenv("HORIZON_ENVIRONMENT", "production")
    command.upgrade(Config("alembic.ini"), "0003")
    label_database(other_database, Environment.PRODUCTION)
    monkeypatch.setenv("HORIZON_ENVIRONMENT", "test")
    get_settings.cache_clear()
    with pytest.raises(EnvironmentMismatch):
        prepare_database(other_database, Environment.TEST, None)
    with pytest.raises(EnvironmentMismatch):
        command.upgrade(Config("alembic.ini"), "head")
    with other_database.connect() as connection:
        assert connection.scalar(text("SELECT version_num FROM alembic_version")) == "0003"


def test_p2_01_someone_elses_database_is_left_untouched(other_database, settings_for_other):
    with other_database.begin() as connection:
        connection.execute(text("CREATE TABLE someone_elses (id int)"))
    with pytest.raises(EnvironmentMismatch):
        prepare_database(other_database, Environment.TEST, None)
    with other_database.connect() as connection:
        tables = connection.scalars(
            text("SELECT tablename FROM pg_tables WHERE schemaname = 'public'")
        ).all()
    assert tables == ["someone_elses"]


# --- P2-02 and P2-03: notifications ---


def test_p2_02_switching_off_also_stops_what_is_waiting(world, notifier, fake):
    def switch(on):
        with world.session() as s, s.begin():
            channel = s.scalars(select(Channel).where(Channel.code == world.channel("gyg"))).one()
            channel.notify_availability = on

    block(world)
    switch(False)
    notifier.send_round()
    assert fake.received == []
    switch(True)
    notifier.send_round()
    assert fake.vacancies() == [0]


@pytest.mark.parametrize(
    "answer",
    [
        httpx.Response(200, text="<html>Maintenance</html>"),
        httpx.Response(200, json={"data": {"message": "x"}}),
        httpx.Response(202),
        httpx.Response(202, json={"status": "ok"}),
        httpx.Response(202, json=["data"]),
    ],
)
def test_p2_03_only_a_real_acceptance_clears_the_queue(world, notifier, fake, answer):
    block(world)
    fake.answers = [answer]
    notifier.send_round()
    assert world.queued() == "a"


# --- P2-04: secrets and personal data in errors ---


def test_p2_04_wrong_settings_never_show_the_password():
    for settings in (
        {"username": "synthetic-user", "password": "tiny-secret"},
        {
            "username": "synthetic-user",
            "password": "x" * 30,
            "previous_password": "previous-secret-0123456789",
        },
    ):
        with pytest.raises(ValidationError) as caught:
            GygSettings(**settings)
        assert "secret" not in str(caught.value)


def test_p2_04_personal_data_in_odd_places_is_not_logged():
    email = "someone@example.com"
    request = {
        "data": {
            "productId": "P",
            "dateTime": "2027-01-15T08:00:00-06:00",
            "bookingItems": [{"category": email, "count": 1}],
            "gygBookingReference": "GYG1",
            email: "x",
        }
    }
    with pytest.raises(ValidationError) as caught:
        ReservationRequest.model_validate(request)
    body = from_validation(caught.value).body
    assert body["errorCode"] == "INVALID_TICKET_CATEGORY"
    assert email not in str(redact(body))
    assert email not in str(redact(request))
    assert redact({"category": "ADULT"}) == {"category": "ADULT"}


# --- P2-05: future tables on Supabase's web API ---


def test_p2_05_new_tables_are_closed_from_the_start(db):
    with db.begin() as connection:
        connection.execute(
            text("DO $$ BEGIN CREATE ROLE anon; EXCEPTION WHEN duplicate_object THEN END $$")
        )
        connection.execute(
            text("ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT ALL ON TABLES TO anon")
        )
    prepare_database(db, Environment.TEST, None)
    with db.begin() as connection:
        connection.execute(text("CREATE TABLE later (id int)"))
        readable = connection.scalar(text("SELECT has_table_privilege('anon', 'later', 'SELECT')"))
        connection.execute(text("DROP TABLE later"))
    assert readable is False


# --- P2-06: booking after departure ---


def test_p2_06_the_cutoff_must_leave_time_for_a_hold(world):
    content = small_file(world.n).replace("cutoff_minutes = 90", "cutoff_minutes = 60")
    content = content.replace("cutoff_minutes = 60", "cutoff_minutes = 64")
    with pytest.raises(ValidationError, match="65"):
        load(world, content)


def test_p2_06_repeating_a_reserve_cannot_extend_a_hold_past_the_cutoff(world, clock):
    clock.time = world.starts_at - timedelta(minutes=121)
    world.reserve()
    clock.advance(minutes=62)  # expired, but in its grace period
    with pytest.raises(NotEnoughSeats):
        world.reserve()


# --- P2-07: anonymised bookings ---


def test_p2_07_a_late_retry_does_not_bring_back_personal_data(world, clock):
    hold = world.reserve()
    booking = world.book(hold, pickup="Hotel")
    clock.time = world.starts_at + timedelta(days=731)
    with world.session() as s, s.begin():
        anonymise_old_bookings(s, clock)
    assert world.book(hold, pickup="Hotel").reference == booking.reference
    with Session(world.db) as s:
        stored = s.get_one(Booking, booking.id)
        assert (stored.contact_last_name, stored.pickup) == ("", None)


def test_worker_health_reports_a_missing_worker_and_refused_messages(world, clock, notifier, fake):
    from horizon.worker import worker_problem

    def problem():
        with Session(world.db) as s:
            return worker_problem(s, clock)

    with world.session() as s, s.begin():
        s.execute(text("DELETE FROM notification_outbox"))
        s.execute(text("UPDATE reservations SET status = 'expired' WHERE status = 'held'"))
    assert problem() == "stopped"
    worker = Worker(world.db, clock, notifier)
    try:
        worker.run_round()
        assert problem() is None
        block(world)
        fake.answers = [httpx.Response(400, json={"errorCode": "INVALID_PRODUCT"})]
        worker.run_round()
        assert problem() == "notifications refused"
    finally:
        worker.close()
