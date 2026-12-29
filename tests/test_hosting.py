"""What the hosted system adds: a limited database account, health checks and JSON logs."""

import json
import logging
import sys
import threading
import time
from datetime import UTC, datetime, timedelta

import pytest
from conftest import ACTOR, World
from fastapi.testclient import TestClient
from sqlalchemy import make_url, select, text
from sqlalchemy.exc import IntegrityError, ProgrammingError
from sqlalchemy.orm import Session

from horizon.app import create_app
from horizon.cli import main
from horizon.config import Environment, GygSettings, Settings
from horizon.db import make_engine
from horizon.engine import inventory
from horizon.logs import JsonFormatter
from horizon.models import Channel, NotificationOutbox, Reservation
from horizon.release import prepare_database
from horizon.worker import Worker, worker_problem

PASSWORD = "synthetic-app-password-0123456789"  # noqa: S105
OTHER_PASSWORD = "synthetic-new-password-0123456789"  # noqa: S105


@pytest.fixture
def limited(db, database_url):
    """The application's own account, as every release sets it up."""
    role = f"{make_url(database_url).database}_app"
    url = make_url(database_url).set(username=role, password=PASSWORD)
    prepare_database(db, Environment.TEST, OTHER_PASSWORD, role)
    prepare_database(db, Environment.TEST, PASSWORD, role)  # Repeating it is safe.
    engine = make_engine(url.render_as_string(hide_password=False))
    yield engine
    engine.dispose()
    with db.begin() as connection:
        connection.execute(text(f'REVOKE ALL ON ALL TABLES IN SCHEMA public FROM "{role}"'))
        connection.execute(text(f'REVOKE ALL ON SCHEMA public FROM "{role}"'))
        connection.execute(text(f'DROP ROLE "{role}"'))


def test_application_account_can_do_all_its_work(limited, clock):
    world = World(limited, clock)
    booking = world.book(world.reserve())
    world.notify("gyg")
    world.change_seats(set_to=2)
    world.cancel_booking(booking.reference, "GYG1")
    world.reserve("G2")
    with world.session() as s, s.begin():
        departure = inventory.find_departure(s, world.product("a"), world.starts_at)
        inventory.set_blocked(s, departure, True, actor=ACTOR, reason="x", now=clock)
    clock.time = world.starts_at + timedelta(days=800)
    worker = Worker(limited, clock, None)
    worker._expire_holds()
    worker._apply_retention()


@pytest.mark.parametrize(
    "statement",
    [
        "UPDATE audit_events SET actor = 'x'",
        "DELETE FROM audit_events",
        "TRUNCATE audit_events",
        "ALTER TABLE audit_events DISABLE TRIGGER ALL",
        "DROP TABLE bookings",
        "CREATE TABLE extra (id int)",
        "UPDATE database_environment SET name = 'production'",
        "DELETE FROM alembic_version",
    ],
)
def test_application_account_cannot_change_schema_or_history(limited, statement):
    with pytest.raises(ProgrammingError, match="permission denied|must be owner"):
        with limited.begin() as connection:
            connection.execute(text(statement))


def test_late_worker_is_noticed(world, clock, request):
    def late():
        with Session(world.db) as s:
            return worker_problem(s, clock) == "late"

    # Other tests leave work behind, so look only at what this one adds.
    with world.session() as s, s.begin():
        s.query(NotificationOutbox).delete()
        s.query(Reservation).filter_by(status="held").update({"status": "expired"})
    active = Worker(world.db, clock, None)
    assert active._is_active()
    request.addfinalizer(active.close)
    world.reserve()
    clock.advance(minutes=65 + 29)
    assert not late()
    clock.advance(minutes=2)
    assert late()
    Worker(world.db, clock, None)._expire_holds()
    assert not late()

    world.notify("gyg")
    world.change_seats(set_to=0)
    assert not late()
    clock.advance(minutes=31)
    assert late()


def test_worker_health_endpoint(db, database_url, monkeypatch):
    settings = Settings(environment="test", database_url=database_url)
    gyg = GygSettings(username="synthetic-user", password="synthetic-password-0123456789")
    with TestClient(create_app(settings, gyg)) as client:
        for problem, status in (("late", 503), (None, 200)):
            monkeypatch.setattr("horizon.app.worker_problem", lambda *_, p=problem: p)
            assert client.get("/health/worker").status_code == status


def test_json_logs_have_a_severity_and_no_row_data(db):
    name = " ".join(["Secret", "Person"])  # Not literal: tracebacks quote source lines.
    try:
        with db.begin() as connection:
            connection.execute(
                text("INSERT INTO vehicles (name, seats) VALUES (:name, -1)"), {"name": name}
            )
    except IntegrityError:
        record = logging.LogRecord("x", logging.ERROR, "", 0, "Failed %d", (1,), sys.exc_info())
    line = JsonFormatter().format(record)
    parsed = json.loads(line)
    assert "\n" not in line
    assert parsed["severity"] == "ERROR"
    assert "Failed 1" in parsed["message"] and "CheckViolation" in parsed["message"]
    assert name in str(record.exc_info[1])  # The original error does contain it.
    assert name not in line


def test_one_server_does_the_background_work_too(db, database_url, world):
    world.reserve()
    past = datetime.now(UTC) - timedelta(minutes=1)
    with world.session() as s, s.begin():
        s.query(Reservation).filter_by(run_id=world.run_id).update(
            {"expires_at": past, "held_until": past}
        )
    settings = Settings(environment="test", database_url=database_url, run_worker=True)
    gyg = GygSettings(username="synthetic-user", password="synthetic-password-0123456789")
    with TestClient(create_app(settings, gyg)):
        for _ in range(100):
            with world.session() as s:
                hold = s.query(Reservation).filter_by(run_id=world.run_id).one()
                if hold.status == "expired":
                    break
            time.sleep(0.05)
    assert hold.status == "expired"
    assert "horizon-worker" not in [thread.name for thread in threading.enumerate()]


def test_wrong_notify_address_stops_the_server_from_starting(database_url, monkeypatch):
    monkeypatch.setenv("HORIZON_GYG_NOTIFY_URL", "https://supplier-api.getyourguide.com")
    monkeypatch.setenv("HORIZON_GYG_NOTIFY_USERNAME", "u")
    monkeypatch.setenv("HORIZON_GYG_NOTIFY_PASSWORD", "p")
    settings = Settings(environment="test", database_url=database_url, run_worker=True)
    gyg = GygSettings(username="synthetic-user", password="synthetic-password-0123456789")
    with pytest.raises(ValueError, match="must not notify"):
        create_app(settings, gyg)


@pytest.mark.parametrize("scheme", ["postgres", "postgresql", "postgresql+psycopg"])
def test_database_address_works_as_providers_show_it(scheme):
    settings = Settings(environment="test", database_url=f"{scheme}://u:p%40@h:5432/d\n")
    assert settings.database_url.get_secret_value() == "postgresql+psycopg://u:p%40@h:5432/d"


def test_supabase_web_api_cannot_reach_our_tables(db):
    with db.begin() as connection:
        connection.execute(
            text("DO $$ BEGIN CREATE ROLE anon; EXCEPTION WHEN duplicate_object THEN END $$")
        )
        connection.execute(text("GRANT ALL ON ALL TABLES IN SCHEMA public TO anon"))
    allowed = text("SELECT has_table_privilege('anon', 'bookings', 'SELECT')")
    with db.connect() as connection:
        assert connection.scalar(allowed) is True
    prepare_database(db, Environment.TEST, None)
    with db.connect() as connection:
        assert connection.scalar(allowed) is False


def test_first_time_switch_respects_a_later_decision(world):
    def switch(*args):
        assert main(["notifications", world.channel("gyg"), *args, "--by", "x"]) == 0
        with world.session() as s:
            query = select(Channel).where(Channel.code == world.channel("gyg"))
            return s.scalars(query).one().notify_availability

    assert switch("on", "--first-time") is True
    assert switch("off") is False
    assert switch("on", "--first-time") is False
    assert switch("on") is True
