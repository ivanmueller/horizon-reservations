import re
import tomllib
from datetime import timedelta
from pathlib import Path

import pytest
from conftest import ACTOR, START, TRAVEL_DATE, FakeClock, adults
from sqlalchemy import func, select

from horizon import setup_file
from horizon.cli import main
from horizon.engine import inventory
from horizon.engine.errors import InvalidRequest
from horizon.models import (
    AuditEvent,
    Channel,
    Departure,
    NotificationOutbox,
    Product,
    VehicleRun,
)

SYNTHETIC = Path(__file__).parent.parent / "setup/synthetic.toml"
DAY = TRAVEL_DATE.isoformat()
WHY = ["--by", "dana", "--reason", "road closed"]


@pytest.fixture
def run(world, capsys):
    def run(*args, code=0):
        assert main(list(args)) == code
        output = capsys.readouterr()
        return output.err if code else output.out

    return run


def test_block_and_unblock(world, run):
    departure = [world.product("a"), DAY, "08:00"]
    world.book(world.reserve())
    assert "Existing bookings are kept" in run("block", *departure, *WHY)
    assert (world.seats("a"), world.seats("b")) == (0, 8)
    assert "BLOCKED" in run("departures", world.product("a"), DAY)
    run("unblock", *departure, *WHY)
    assert world.seats("a") == 8
    with world.session() as s:
        actions = s.scalars(
            select(AuditEvent.action)
            .join(Departure, Departure.id == AuditEvent.entity_id)
            .where(AuditEvent.entity_type == "departure", Departure.run_id == world.run_id)
            .order_by(AuditEvent.id)
        ).all()
    assert actions == ["departure.blocked", "departure.unblocked"]


def test_pause_and_resume(world, run):
    arguments = [world.product("a"), "--channel", world.channel("gyg"), *WHY]
    assert "is paused on" in run("pause", *arguments)
    assert (world.seats("a", "gyg"), world.seats("a", "web")) == (0, 10)
    assert "is resumed on" in run("resume", *arguments)
    assert world.seats("a", "gyg") == 10


def test_departures_list(world, run):
    world.reserve(party=adults(3), product="b")
    assert re.search(rf"{DAY}  08:00 +10 +3 +7$", run("departures", world.product("a"), DAY), re.M)
    assert "No departures" in run("departures", world.product("a"), "2030-01-01")


def test_find_a_booking_by_either_reference(world, run):
    reference = f"GYG-{world.n}-FIND"
    booking = world.book(
        world.reserve(reference), reference, comment="allergic to nuts", pickup="Hotel ABC"
    )
    for wanted in (reference, booking.reference):
        text = run("booking", wanted)
        for part in (booking.reference, "confirmed", "2 ADULT", "Zoë 山田", "nuts", "Hotel ABC"):
            assert part in text
        assert f"{DAY} 08:00" in text
    assert "No booking" in run("booking", "NOPE")


def test_mistakes_are_explained(world, run):
    assert "Unknown product" in run("block", "NOPE", DAY, "08:00", *WHY, code=1)
    assert "no departure" in run("block", world.product("a"), DAY, "09:00", *WHY, code=1)
    assert "not listed" in run("pause", world.product("a"), "--channel", "x", *WHY, code=1)
    assert "Unknown channel" in run("notifications", "x", "on", "--by", "dana", code=1)


def test_notifications_switch_status_and_retry(world, run):
    channel = world.channel("gyg")

    def command(action):
        return run("notifications", channel, action, "--by", "dana")

    assert "are off" in command("status")
    assert "are on" in command("on")
    world.change_seats(set_to=0)
    assert re.search(r"2  waiting", command("status"))
    with world.session() as s, s.begin():
        for row in s.scalars(
            select(NotificationOutbox).join(Channel).where(Channel.code == channel)
        ):
            row.failed_at, row.last_error = START, "INVALID_PRODUCT"
    assert "2  refused (INVALID_PRODUCT)" in command("status")
    assert "waiting" in command("retry")
    assert "are off" in command("off")


# --- setup file ---


def load(world, text, clock=None):
    content = setup_file.SetupFile.model_validate(tomllib.loads(text))
    with world.session() as s, s.begin():
        return setup_file.load(s, content, actor=ACTOR, now=clock or world.clock)


def small_file(n, **changes):
    values = {
        "seats": 10,
        "vehicle_seats": 14,
        "weekdays": '["mon", "wed"]',
        "last_day": "last_day = 2027-01-24",
        "second": "",
        "external": f"FILE-{n}",
    } | changes
    return f"""
        [[channels]]
        code = "file-{n}"
        name = "File"
        [[vehicles]]
        name = "FILE bus {n}"
        seats = {values["vehicle_seats"]}
        [[products]]
        code = "FILE-{n}"
        name = "File product"
        max_party = 8
        cutoff_minutes = 90
        categories = [{{ code = "ADULT", min_age = 13 }}]
        channels = {{ file-{n} = "{values["external"]}" }}
        [[schedules]]
        name = "FILE {n}"
        vehicle = "FILE bus {n}"
        seats = {values["seats"]}
        duration_minutes = 120
        first_day = 2027-01-11
        {values["last_day"]}
        weekdays = {values["weekdays"]}
        departures = [{{ product = "FILE-{n}", time = 08:00:00 }}{values["second"]}]
    """


def file_departures(world):
    with world.session() as s:
        return s.execute(
            select(Departure.local_date, VehicleRun.seats_sellable, VehicleRun.id)
            .join(VehicleRun, VehicleRun.id == Departure.run_id)
            .join(Product)
            .where(Product.code == f"FILE-{world.n}")
            .order_by(Departure.starts_at)
        ).all()


def test_loading_creates_departures_on_the_right_days_and_is_repeatable(world):
    counts = load(world, small_file(world.n))
    assert counts["departure.added"] == 4
    assert [d.isoformat() for d, *_ in file_departures(world)] == [
        "2027-01-11",
        "2027-01-13",
        "2027-01-18",
        "2027-01-20",
    ]
    assert not load(world, small_file(world.n))


def test_loading_again_never_undoes_a_staff_seat_change(world):
    load(world, small_file(world.n))
    run_id = file_departures(world)[0].id
    with world.session() as s, s.begin():
        inventory.change_seats(s, run_id, set_to=3, actor=ACTOR, reason="x", now=world.clock)
    counts = load(world, small_file(world.n, weekdays='["mon", "tue", "wed"]'))
    assert counts["departure.added"] == 2
    assert [seats for _, seats, _ in file_departures(world)] == [3, 10, 10, 10, 10, 10]


def test_departures_default_to_a_year_ahead(world):
    load(world, small_file(world.n, last_day="", weekdays='["sun"]'))
    days = [d for d, *_ in file_departures(world)]
    assert days[-1] >= START.date() + timedelta(days=358)


def test_new_departures_are_announced_when_notifications_are_on(world):
    load(world, small_file(world.n))
    with world.session() as s, s.begin():
        channel = s.scalars(select(Channel).where(Channel.code == f"file-{world.n}")).one()
        channel.notify_availability = True
    load(world, small_file(world.n, weekdays='["tue"]'))
    with world.session() as s:
        waiting = s.scalar(
            select(func.count())
            .select_from(NotificationOutbox)
            .where(NotificationOutbox.channel_id == channel.id)
        )
    assert waiting == 2


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"seats": 15}, "has 14 seats"),
        ({"vehicle_seats": 12}, "scheduled with 14 seats"),
        ({"external": "RENAMED"}, "cannot change"),
        ({"second": ', { product = "NOPE", time = 09:00:00 }'}, "no product"),
    ],
)
def test_unsafe_files_are_refused(world, changes, message):
    load(world, small_file(world.n))
    with pytest.raises(InvalidRequest, match=message):
        load(world, small_file(world.n, **changes))


def test_misspelt_settings_and_double_booked_vehicles(world, run, tmp_path):
    file = tmp_path / "setup.toml"
    file.write_text(small_file(world.n).replace("max_party", "max_partty"))
    assert "max_partty" in run("load", str(file), "--by", "dana", code=1)

    text = small_file(world.n)
    clash = text[text.index("[[schedules]]") :].replace("08:00:00", "09:00:00")
    file.write_text(text + clash)
    assert "two runs at the same time" in run("load", str(file), "--by", "dana", code=1)
    assert file_departures(world) == []


def test_synthetic_file_works_and_its_products_share_seats(world):
    counts = load(world, SYNTHETIC.read_text(), FakeClock())
    assert counts["departure.added"] > 1000
    with world.session() as s:
        [lake, _] = [
            inventory.availability(
                s, "getyourguide", code, START, START + timedelta(days=1), world.clock
            )
            for code in ("HT-TEST-LAKE", "HT-TEST-TWOLAKES")
        ]
        assert [slot.seats for slot in lake] == [14, 14]
        runs = s.scalar(
            select(func.count(func.distinct(Departure.run_id)))
            .join(Product)
            .where(Product.code.like("HT-TEST-%"), Departure.local_date == TRAVEL_DATE)
        )
    assert runs == 2
