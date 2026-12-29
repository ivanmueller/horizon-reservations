"""The booking endpoints, including GetYourGuide's retry and amendment flows."""

from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta

import pytest
from gyg_client import (
    BOOK,
    CANCEL_BOOKING,
    REFERENCE,
    SPEC,
    documented_codes,
    seen,
)
from sqlalchemy import insert, select, update

from horizon.channels.gyg import routes
from horizon.channels.gyg.auth import FAILURES_PER_MINUTE
from horizon.models import ApiExchange, AuditEvent, Booking, Passenger, VehicleRun

FAMILY = [{"category": "ADULT", "count": 2}, {"category": "CHILD", "count": 1}]


def priced(items, price=5000):
    return [{**item, "retailPrice": price} for item in items]


def held(gyg, *args, **kwargs):
    return gyg.reserve(*args, **kwargs)["data"]["reservationReference"]


def booked(gyg, *args, **kwargs):
    return gyg.book(held(gyg), *args, **kwargs)["data"]["bookingReference"]


def stored(gyg, reference):
    with gyg.world.session() as s:
        booking = s.scalars(select(Booking).where(Booking.reference == reference)).one()
        _ = booking.passengers
        return booking


# --- book ---


def test_book_returns_one_unique_ticket_per_person(gyg):
    answer = gyg.book(held(gyg, FAMILY), priced(FAMILY), language="de", travelerHotel="Hotel ABC")
    data = answer["data"]
    assert data["bookingReference"].isalnum() and len(data["bookingReference"]) <= 25
    assert Counter(t["category"] for t in data["tickets"]) == {"ADULT": 2, "CHILD": 1}
    assert len({t["ticketCode"] for t in data["tickets"]}) == 3
    assert gyg.vacancies("a") == gyg.vacancies("b") == 7

    booking = stored(gyg, data["bookingReference"])
    assert (booking.contact_first_name, booking.contact_last_name) == ("Zoë", "山田")
    assert (booking.contact_email, booking.contact_phone) == ("zoe@example.com", "+1 555 0100")
    assert (booking.currency, booking.language, booking.pickup) == ("CAD", "de", "Hotel ABC")
    assert booking.comment is None and booking.travelers is None
    assert [p.retail_price for p in booking.passengers] == [5000] * 3


def test_everyone_named_is_kept_and_long_comments_too(gyg):
    people = [
        {"firstName": n, "lastName": "X", "email": "a@example.com", "phoneNumber": "1"}
        for n in ("Ann", "Bob")
    ]
    booking = stored(gyg, booked(gyg, travelers=people, comment="ñ" * 20_000))
    assert booking.contact_first_name == "Ann"
    assert [t["first_name"] for t in booking.travelers] == ["Ann", "Bob"]
    assert len(booking.comment) == 20_000


def test_booking_is_accepted_after_the_cutoff_while_held(gyg):
    gyg.world.clock.time = gyg.world.starts_at - timedelta(hours=2, minutes=5)
    reservation = held(gyg)
    gyg.world.clock.advance(minutes=55)
    assert "data" in gyg.book(reservation)


@pytest.mark.parametrize("price", [None, -1, "12.50", 12.5, True, 2**70, {}])
def test_price_never_fails_a_booking(gyg, price):
    item = {"category": "ADULT", "count": 2, "retailPrice": price}
    booking = stored(gyg, booked(gyg, [item]))
    assert [p.retail_price for p in booking.passengers] == [None, None]


@pytest.mark.parametrize(
    "changes",
    [
        {"currency": None},
        {"comment": None},
        {"travelers": []},
        {"travelers": [{"firstName": "Zoë", "email": None}]},
        {"addonItems": []},
        {"somethingNew": [1]},
    ],
)
def test_gaps_we_can_live_with_do_not_fail_a_booking(gyg, changes):
    assert "data" in gyg.book(held(gyg), **changes)


def test_every_booking_example_in_gygs_spec_is_understood():
    content = SPEC["paths"][BOOK]["post"]["requestBody"]["content"]["application/json"]
    for name, example in content["examples"].items():
        data, prices = routes.parse_booking(example["value"])
        assert len(prices) == len(data.booking_items), name


@pytest.mark.parametrize(
    "changes",
    [
        {"productId": None},
        {"productId": "nope"},
        {"dateTime": None},
        {"dateTime": "2027-01-15T09:00:00-06:00"},
        {"items": [{"category": "ADULT", "count": 3}]},
        {"items": [{"category": "ADULT"}]},
        {"items": ["ADULT"]},
        {"travelers": None},
        {"travelers": "Zoë"},
        {"reference": None},
    ],
)
def test_bookings_that_do_not_match_or_make_sense(gyg, changes):
    reservation = held(gyg)
    assert gyg.book(reservation, **changes)["errorCode"] == "VALIDATION_FAILURE"
    # The hold survives, so a corrected request still works.
    assert "data" in gyg.book(reservation)


def test_the_other_product_on_the_same_bus_does_not_match(gyg):
    answer = gyg.book(held(gyg), productId=gyg.world.product("b"))
    assert answer["errorCode"] == "VALIDATION_FAILURE"


def test_specific_passenger_errors(gyg):
    reservation = held(gyg)
    for category in ("SENIOR", "WIZARD"):
        answer = gyg.book(reservation, [{"category": category, "count": 2}])
        assert answer["errorCode"] == "INVALID_TICKET_CATEGORY"
        assert answer["ticketCategory"] == category
    answer = gyg.book(reservation, [{"category": "ADULT", "count": 9}])
    assert answer["errorCode"] == "INVALID_PARTICIPANTS_CONFIGURATION"
    assert answer["participantsConfiguration"] == {"min": 1, "max": 8}


def test_addons_are_refused(gyg):
    addon = {"addonType": "FOOD", "count": 1, "retailPrice": 100, "currency": "CAD"}
    answer = gyg.book(held(gyg), addonItems=[addon])
    assert answer["errorCode"] == "INVALID_ADDONS_CONFIGURATION"


# --- retries ---


def test_repeating_a_booking_returns_the_same_confirmation(gyg):
    reservation = held(gyg)
    first = gyg.book(reservation)
    for _ in range(10):
        gyg.world.clock.advance(minutes=10)
        assert gyg.book(reservation) == first
    assert gyg.vacancies() == 8


def test_expired_hold_is_reserved_again_and_then_booked(gyg):
    reservation = held(gyg)
    gyg.world.clock.advance(minutes=70)
    assert gyg.book(reservation)["errorCode"] == "INVALID_RESERVATION"
    assert "data" in gyg.book(held(gyg))
    assert gyg.vacancies() == 8


def test_lost_confirmation_then_reserve_and_book_again_when_sold_out(gyg):
    first = gyg.book(held(gyg))
    gyg.world.change_seats(set_to=2)
    gyg.world.clock.advance(minutes=70)
    assert gyg.book(held(gyg)) == first
    assert gyg.vacancies() == 0


def test_corrected_details_in_a_repeat_are_kept_and_audited_without_values(gyg):
    reservation = held(gyg)
    reference = gyg.book(reservation, travelerHotel="Old hotel")["data"]["bookingReference"]
    gyg.book(reservation, travelerHotel="New hotel")
    gyg.book(reservation)
    booking = stored(gyg, reference)
    assert booking.pickup == "New hotel"
    with gyg.world.session() as s:
        events = s.scalars(
            select(AuditEvent).where(
                AuditEvent.entity_type == "booking", AuditEvent.entity_id == booking.id
            )
        ).all()
    assert [e.action for e in events] == ["booking.confirmed", "booking.details_updated"]
    assert events[1].after == {"fields": ["pickup"]}


def test_simultaneous_identical_bookings(gyg):
    reservation = held(gyg)
    with ThreadPoolExecutor(10) as pool:
        answers = list(pool.map(lambda _: gyg.book(reservation), range(10)))
    assert all(answer == answers[0] for answer in answers)
    assert gyg.vacancies() == 8


# --- amendments ---


def test_amendment_flow_from_gygs_diagram(gyg):
    three = [{"category": "ADULT", "count": 3}]
    original = gyg.book(held(gyg, three), three)["data"]["bookingReference"]
    amended = booked(gyg)
    assert amended != original
    assert gyg.cancel_booking(original) == {"data": {}}
    assert gyg.vacancies() == 8
    assert stored(gyg, amended).status == "confirmed"


def test_amending_back_to_the_original_details(gyg):
    three = [{"category": "ADULT", "count": 3}]
    first = booked(gyg)
    second = gyg.book(held(gyg, three), three)["data"]["bookingReference"]
    gyg.cancel_booking(first)
    third = booked(gyg)
    gyg.cancel_booking(second)
    assert len({first, second, third}) == 3
    assert stored(gyg, third).status == "confirmed"
    assert gyg.vacancies() == 8


# --- cancel-booking ---


def test_cancelling_frees_the_seats_once(gyg):
    reference = booked(gyg)
    assert gyg.cancel_booking(reference) == {"data": {}}
    assert gyg.cancel_booking(reference)["errorCode"] == "BOOKING_ALREADY_CANCELED"
    assert gyg.vacancies() == 10


def test_bookings_that_cannot_be_cancelled(gyg):
    reference = booked(gyg)
    assert gyg.cancel_booking("NOPE")["errorCode"] == "INVALID_BOOKING"
    assert gyg.cancel_booking(reference, "GYG-OTHER")["errorCode"] == "INVALID_BOOKING"

    gyg.world.clock.time = gyg.world.starts_at
    assert gyg.cancel_booking(reference)["errorCode"] == "BOOKING_IN_PAST"

    booking = stored(gyg, reference)
    with gyg.world.session() as s, s.begin():
        s.execute(
            update(Passenger)
            .where(Passenger.id == booking.passengers[0].id)
            .values(redeemed_at=gyg.world.clock())
        )
    assert gyg.cancel_booking(reference)["errorCode"] == "BOOKING_REDEEMED"


# --- privacy ---


def test_booking_log_has_no_personal_data_or_ticket_codes(gyg):
    answer = gyg.book(held(gyg), comment="allergic to nuts", travelerHotel="Hotel ABC")
    ticket = answer["data"]["tickets"][0]["ticketCode"]
    with gyg.world.session() as s:
        entry = s.scalars(
            select(ApiExchange).where(
                ApiExchange.channel == gyg.world.channel("gyg"), ApiExchange.endpoint == "1/book"
            )
        ).one()
    text = str([entry.request, entry.response])
    assert REFERENCE in text and answer["data"]["bookingReference"] in text
    for private in ("Zoë", "山田", "zoe@", "555", "nuts", "Hotel ABC", ticket):
        assert private not in text


def test_database_errors_do_not_reveal_the_row(gyg, monkeypatch, caplog):
    def violate(session, **_):
        run = {"name": "Zoë 山田", "starts_at": gyg.world.starts_at, "seats_sellable": 1}
        session.execute(insert(VehicleRun).values(**run, ends_at=gyg.world.starts_at))

    monkeypatch.setattr(routes.reservations, "book", violate)
    assert gyg.book("X")["errorCode"] == "INTERNAL_SYSTEM_FAILURE"
    assert "ck_vehicle_runs_times" in caplog.text
    assert "山田" not in caplog.text


# --- keep last: checks what the tests above produced ---


@pytest.mark.parametrize(
    ("path", "never_returned"),
    [
        # A held booking always has its seats, and an expired one is INVALID_RESERVATION.
        (BOOK, {"NO_AVAILABILITY"}),
        (CANCEL_BOOKING, set()),
    ],
)
def test_every_documented_error_code_was_produced(gyg, monkeypatch, path, never_returned):
    def broken(*_, **__):
        raise RuntimeError

    assert gyg.call(path, {})["errorCode"] == "VALIDATION_FAILURE"
    with monkeypatch.context() as patch:
        patch.setattr(routes.reservations, "book", broken)
        patch.setattr(routes.reservations, "cancel_booking", broken)
        gyg.book("X")
        gyg.cancel_booking("X")
    for _ in range(FAILURES_PER_MINUTE + 1):
        gyg.call(path, auth=("a", "b"))
    assert seen[path] == documented_codes(path) - never_returned
