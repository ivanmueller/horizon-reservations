"""When GetYourGuide is told about seats, and how the messages are delivered."""

import json
from datetime import timedelta
from pathlib import Path

import httpx
import pytest
import yaml
from conftest import ACTOR, adults, one_round
from jsonschema import Draft4Validator
from pydantic import ValidationError
from sqlalchemy import func, select, update

from horizon.channels.gyg import notifier as notifier_module
from horizon.channels.gyg.notifier import PATH, Notifier
from horizon.cli import main
from horizon.config import Environment, GygNotifySettings
from horizon.db import make_web_engine
from horizon.engine import inventory
from horizon.models import ApiExchange, AuditEvent, Booking, Departure, NotificationOutbox
from horizon.worker import SECONDS_BETWEEN_ROUNDS, Worker

SPEC = yaml.safe_load(
    (Path(__file__).parent.parent / "openapi/supplier-api-gyg-endpoints.bundled.yaml").read_text()
)
REQUEST = Draft4Validator(
    {
        "$ref": "#/components/schemas/NotifyAvailabilityUpdateRequest",
        "components": SPEC["components"],
    }
)
ACCEPTED = httpx.Response(202, json={"data": {"message": "Availability Update Accepted"}})


class FakeGyg:
    """Stands in for GetYourGuide's server."""

    def __init__(self):
        self.received = []
        self.answers = []
        self.on_request = lambda: None

    def __call__(self, request):
        assert request.url == f"https://gyg.invalid/sandbox{PATH}"
        assert request.headers["authorization"].startswith("Basic ")
        body = json.loads(request.content)
        REQUEST.validate(body)
        self.received.append(body["data"])
        self.on_request()
        answer = self.answers.pop(0) if self.answers else ACCEPTED
        if isinstance(answer, Exception):
            raise answer
        return answer

    def vacancies(self):
        return [slot["vacancies"] for data in self.received for slot in data["availabilities"]]


@pytest.fixture
def fake():
    return FakeGyg()


@pytest.fixture
def notifier(world, fake, database_url):
    engine = make_web_engine(database_url)
    client = httpx.Client(
        base_url="https://gyg.invalid/sandbox",
        auth=("synthetic", "synthetic"),
        transport=httpx.MockTransport(fake),
    )
    world.notify("gyg")
    yield Notifier(engine, client, world.clock, world.channel("gyg"))
    engine.dispose()


def block(world, blocked=True, product="a"):
    with world.session() as s, s.begin():
        departure = inventory.find_departure(s, world.product(product), world.starts_at)
        inventory.set_blocked(s, departure, blocked, actor=ACTOR, reason="test", now=world.clock)


def expire(world):
    with world.session() as s, s.begin():
        inventory.expire_holds(s, world.run_id, world.clock)


# --- triggers ---


def test_sold_out_by_another_channel(world):
    world.notify("gyg")
    world.reserve("W1", adults(8), channel="web")
    assert world.queued() == ""
    world.reserve("W2", adults(2), channel="web")
    assert world.queued() == "ab"


def test_sold_out_by_gyg_announces_only_the_other_product_on_the_bus(world):
    world.notify("gyg")
    world.change_seats(set_to=2)
    world.clear_queue()
    world.reserve(product="a")
    assert world.queued() == "b"


def test_each_channel_learns_what_it_does_not_know(world):
    world.notify("gyg", "web")
    world.change_seats(set_to=2)
    world.reserve(product="a", channel="gyg")
    assert (world.queued("gyg"), world.queued("web")) == ("b", "ab")


def test_booking_a_hold_changes_nothing(world):
    world.change_seats(set_to=2)
    hold = world.reserve()
    world.notify("gyg")
    world.book(hold)
    assert world.queued() == ""


def test_seats_open_up_after_each_kind_of_release(world, clock):
    world.change_seats(set_to=2)
    hold = world.reserve()
    world.notify("gyg")
    world.cancel_reservation(hold.reference)
    assert world.queued() == "ab"

    booking = world.book(world.reserve("G2"), ref="G2")
    world.clear_queue()
    world.cancel_booking(booking.reference, "G2")
    assert world.queued() == "ab"

    world.reserve("G3")
    world.clear_queue()
    clock.advance(minutes=65)
    expire(world)
    assert world.queued() == "ab"


def test_expiry_noticed_by_the_next_customer_is_announced_too(world, clock):
    world.change_seats(set_to=3)
    world.reserve(party=adults(3))
    world.notify("gyg")
    clock.advance(minutes=65)
    world.reserve("G2", adults(1))
    assert world.queued() == "ab"


def test_staff_changes(world):
    world.notify("gyg")
    block(world)
    assert world.queued() == "a"
    world.clear_queue()
    block(world, False)
    assert world.queued() == "a"
    world.clear_queue()

    world.change_seats(set_to=5)
    assert world.queued() == ""
    world.change_seats(set_to=0)
    assert world.queued() == "ab"
    world.clear_queue()
    world.change_seats(set_to=1)
    assert world.queued() == "ab"


def test_pausing_a_product_announces_its_future_departures(world):
    world.notify("gyg", "web")
    with world.session() as s, s.begin():
        inventory.set_listing_active(
            s,
            world.channel("gyg"),
            world.product("a"),
            False,
            actor=ACTOR,
            reason="x",
            now=world.clock,
        )
    assert (world.queued("gyg"), world.queued("web")) == ("a", "")
    assert (world.seats("a", "gyg"), world.seats("a", "web")) == (0, 10)


def test_few_seats_only_for_high_demand_products_and_soon(world, clock):
    world.notify("gyg", high_demand=True)
    world.reserve("W1", adults(3), channel="web")
    assert world.queued() == ""  # 7 left
    world.reserve("W2", adults(1), channel="web")
    assert world.queued() == "ab"  # 6 left
    world.clear_queue()
    world.reserve("G1", adults(1), product="a")
    assert world.queued() == "b"
    world.clear_queue()
    clock.time = world.starts_at - timedelta(days=61)
    world.reserve("W3", adults(1), channel="web")
    assert world.queued() == ""


def test_nothing_after_the_cutoff_or_when_switched_off(world, clock):
    world.change_seats(set_to=0)
    assert world.queued() == ""
    world.notify("gyg")
    clock.time = world.starts_at - timedelta(hours=1)
    world.change_seats(set_to=5)
    assert world.queued() == ""


def test_a_refused_change_queues_nothing(world):
    world.notify("gyg")
    with pytest.raises(inventory.SeatChangeRejected):
        world.change_seats(set_to=99)
    assert world.queued() == ""


# --- delivery ---


def test_message_and_log(world, notifier, fake):
    world.change_seats(set_to=0)
    assert notifier.send_round() == 2
    assert fake.received[0] == {
        "productId": world.product("a"),
        "availabilities": [
            {
                "dateTime": "2027-01-15T08:00:00-06:00",
                "productId": world.product("a"),
                "vacancies": 0,
                "cutoffSeconds": 7200,
            }
        ],
    }
    assert world.queued() == ""
    assert notifier.send_round() == 0
    with world.session() as s:
        logged = s.scalars(
            select(ApiExchange).where(ApiExchange.channel == world.channel("gyg"))
        ).all()
    assert logged[0].request["data"] == fake.received[0]
    assert logged[0].response["status"] == 202 and logged[0].error_code is None


def test_quick_changes_become_one_message_with_the_latest_seats(world, notifier, fake):
    for seats in (0, 4, 0, 3):
        world.change_seats(set_to=seats)
    notifier.send_round()
    assert fake.vacancies() == [3, 3]


def test_change_while_sending_is_sent_again(world, notifier, fake):
    block(world)
    fake.on_request = lambda: len(fake.received) == 1 and block(world, False)
    notifier.send_round()
    assert fake.vacancies() == [0, 10]
    assert world.queued() == ""


def test_sending_does_not_hold_up_reservations(world, notifier, fake):
    block(world, product="b")
    fake.on_request = lambda: world.reserve(party=adults(8)) and world.change_seats(set_to=8)
    notifier.send_round()
    assert world.seats("a") == 0


@pytest.mark.parametrize(
    "failure",
    [
        httpx.ConnectTimeout("slow"),
        httpx.Response(500, text="<html>"),
        httpx.Response(400, json={"errorCode": "INTERNAL_SYSTEM_FAILURE"}),
        httpx.Response(302, headers={"location": "https://elsewhere.invalid"}),
    ],
)
def test_temporary_failures_are_retried_with_growing_waits(world, notifier, fake, clock, failure):
    block(world)
    fake.answers = [failure, failure]
    assert notifier.send_round() == 1
    clock.advance(seconds=29)
    assert notifier.send_round() == 0
    clock.advance(seconds=1)
    assert notifier.send_round() == 1
    clock.advance(seconds=30)
    assert notifier.send_round() == 0
    clock.advance(seconds=30)
    assert notifier.send_round() == 1
    assert world.queued() == ""


@pytest.mark.parametrize("status", [429, 401])
def test_everything_pauses_when_gyg_says_stop(world, notifier, fake, clock, status):
    world.change_seats(set_to=0)
    fake.answers = [httpx.Response(status)]
    assert notifier.send_round() == 1
    clock.advance(minutes=9)
    assert notifier.send_round() == 0
    clock.advance(minutes=1)
    assert notifier.send_round() == 2
    assert world.queued() == ""


def test_refused_product_is_not_repeated_until_something_changes(world, notifier, fake, clock):
    block(world)
    fake.answers = [httpx.Response(400, json={"errorCode": "INVALID_PRODUCT"})]
    notifier.send_round()
    clock.advance(hours=5)
    assert notifier.send_round() == 0
    with world.session() as s:
        row = s.scalars(
            select(NotificationOutbox).join(Departure).where(Departure.run_id == world.run_id)
        ).one()
    assert row.failed_at and row.last_error == "INVALID_PRODUCT"
    block(world, False)
    assert notifier.send_round() == 1


def test_departed_buses_are_forgotten(world, notifier, clock):
    block(world)
    clock.time = world.starts_at
    assert notifier.send_round() == 0
    assert world.queued() == ""


def test_rate_stays_within_gygs_limit():
    assert notifier_module.REQUESTS_PER_ROUND * 600 / SECONDS_BETWEEN_ROUNDS < 1000


# --- worker ---


def test_worker_expires_holds_and_announces_them_in_one_round(world, notifier, fake, clock):
    world.change_seats(set_to=2)
    world.reserve()
    world.clear_queue()
    clock.advance(minutes=65)
    assert one_round(Worker(world.db, clock, notifier))
    assert fake.vacancies() == [2, 2]
    with world.session() as s:
        assert s.scalar(
            select(func.count())
            .select_from(AuditEvent)
            .where(AuditEvent.action == "reservation.expired", AuditEvent.actor == "system")
        )


def test_one_failing_job_does_not_stop_the_others(world, notifier, fake, clock, monkeypatch):
    def broken(*_):
        raise RuntimeError

    monkeypatch.setattr("horizon.worker.runs_with_overdue_holds", broken)
    block(world)
    one_round(Worker(world.db, clock, notifier))
    assert fake.vacancies() == [0]


def test_second_worker_stands_by(world, clock):
    first = Worker(world.db, clock, None)
    second = Worker(world.db, clock, None)
    results = []
    first._do_round = lambda: results.append(second.run_round())
    assert first.run_round() is True
    assert results == [False]
    first.close()
    assert one_round(second) is True


def test_retention(world, clock):
    booking = world.book(world.reserve(), comment="allergic to nuts", pickup="Hotel")
    recent = world.book(world.reserve("G2"), ref="G2")
    with world.session() as s, s.begin():
        for days in (91, 89):
            s.add(
                ApiExchange(
                    at=world.starts_at + timedelta(days=731 - days),
                    channel=world.channel("gyg"),
                    request_id=f"{world.n}-{days}",
                    endpoint="x",
                    response={},
                    duration_ms=1,
                )
            )
        # Pretend the second booking travels later.
        later = Departure(
            product_id=s.get_one(Departure, recent.departure_id).product_id,
            run_id=world.run_id,
            local_date=world.starts_at.date() + timedelta(days=30),
            local_time=world.starts_at.time(),
            starts_at=world.starts_at + timedelta(days=30),
        )
        s.add(later)
        s.flush()
        s.execute(update(Booking).where(Booking.id == recent.id).values(departure_id=later.id))
    clock.time = world.starts_at + timedelta(days=731)
    one_round(Worker(world.db, clock, None))
    with world.session() as s:
        old, kept = s.get_one(Booking, booking.id), s.get_one(Booking, recent.id)
        assert (old.contact_first_name, old.comment, old.pickup) == ("", None, None)
        assert old.anonymised_at and old.seats == 2
        assert kept.contact_last_name == "山田"
        logs = s.scalars(
            select(ApiExchange.request_id).where(ApiExchange.channel == world.channel("gyg"))
        ).all()
    assert logs == [f"{world.n}-89"]


# --- which GetYourGuide address may be used ---


def notify_settings(url):
    return GygNotifySettings(url=url, username="u", password="p")


@pytest.mark.parametrize(
    "url",
    [
        "https://supplier-api.getyourguide.com",
        "https://SUPPLIER-API.getyourguide.com./",
        "https://user@supplier-api.getyourguide.com:443/x?sandbox",
    ],
)
def test_only_production_may_use_the_production_address(url):
    for environment in (Environment.DEVELOPMENT, Environment.TEST, Environment.SANDBOX):
        with pytest.raises(ValueError, match="must not notify"):
            notify_settings(url).check_allowed(environment)
    notify_settings(url).check_allowed(Environment.PRODUCTION)


def test_sandbox_addresses_and_https():
    for url in ("https://sandbox.invalid", "https://supplier-api.getyourguide.com/sandbox"):
        notify_settings(url).check_allowed(Environment.SANDBOX)
    with pytest.raises(ValueError, match="https"):
        notify_settings("http://sandbox.invalid").check_allowed(Environment.SANDBOX)


def test_notify_settings_are_all_or_nothing(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    GygNotifySettings().check_allowed(Environment.SANDBOX)
    with pytest.raises(ValidationError):
        GygNotifySettings(url="https://sandbox.invalid")


def test_status_shows_what_was_sent_and_the_answer(world, notifier, fake, capsys):
    status = ["notifications", world.channel("gyg"), "status", "--by", "x"]
    assert main(status) == 0
    assert "No messages sent" in capsys.readouterr().out
    fake.answers = [httpx.Response(500)]
    block(world)
    notifier.send_round()
    assert main(status) == 0
    shown = capsys.readouterr().out
    assert "HTTP_500" in shown and f"{world.product('a')} 2027-01-15T08:00:00-06:00 = 0" in shown
