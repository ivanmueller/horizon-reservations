from datetime import timedelta

import pytest
from conftest import adults
from sqlalchemy import select, text, update
from sqlalchemy.exc import DBAPIError, IntegrityError

from horizon.engine import inventory
from horizon.engine.catalogue import assign_vehicle
from horizon.engine.errors import (
    BookingAlreadyCancelled,
    BookingInPast,
    BookingNotFound,
    BookingRedeemed,
    CategoryNotAllowed,
    DepartureInPast,
    DepartureNotFound,
    InvalidRequest,
    NotEnoughSeats,
    PartySizeNotAllowed,
    ProductNotFound,
    ReservationNotFound,
    ReservationNotUsable,
    SeatChangeRejected,
)
from horizon.engine.reservations import PartyItem
from horizon.models import (
    AuditEvent,
    Booking,
    ChannelProduct,
    Departure,
    Passenger,
    Product,
    Vehicle,
    VehicleRun,
)

# --- shared seats ---


def test_products_on_one_bus_share_seats_across_channels(world):
    world.reserve("G1", adults(4), product="a")
    world.reserve("W1", adults(3), product="b", channel="web")
    assert world.seats("a") == world.seats("b") == world.seats("b", "web") == 3
    with pytest.raises(NotEnoughSeats) as error:
        world.reserve("G2", adults(4), product="b")
    assert (error.value.requested, error.value.available) == (4, 3)


def test_everyone_takes_a_seat_and_gets_a_unique_ticket(world):
    party = [PartyItem("ADULT", 2, 9900), PartyItem("CHILD", 1, 4900), PartyItem("INFANT", 1, 0)]
    booking = world.book(world.reserve(party=party), party=party, currency="CAD")
    assert world.seats() == 6
    assert [p.category for p in booking.passengers] == ["ADULT", "ADULT", "CHILD", "INFANT"]
    assert len({p.ticket_code for p in booking.passengers}) == 4
    assert booking.contact_last_name == "山田"
    assert booking.reference.isalnum() and len(booking.reference) <= 25


# --- raising and lowering the limit ---


def test_limit_can_be_raised_and_lowered(world):
    world.reserve(party=adults(4))
    assert world.change_seats(change_by=2).after == 12
    assert world.seats("a") == world.seats("b") == 8
    change = world.change_seats(change_by=-5)
    assert (change.before, change.after, change.committed, change.available) == (12, 7, 4, 3)
    assert world.seats() == 3


def test_limit_cannot_go_below_seats_taken_but_can_stop_sales(world):
    world.book(world.reserve())
    world.reserve("G2", adults(3))
    with pytest.raises(SeatChangeRejected, match="5 seats"):
        world.change_seats(set_to=4)
    world.change_seats(set_to=5)
    assert world.seats() == 0


def test_limit_cannot_exceed_the_vehicle(world):
    world.change_seats(set_to=14)
    with pytest.raises(SeatChangeRejected, match="14 seats"):
        world.change_seats(set_to=15)


@pytest.mark.parametrize(
    "kwargs", [{}, {"set_to": 5, "change_by": 1}, {"set_to": 5, "reason": " "}]
)
def test_limit_change_must_be_clear_and_explained(world, kwargs):
    with pytest.raises(InvalidRequest):
        world.change_seats(**kwargs)


def test_limit_change_is_audited(world):
    world.change_seats(set_to=6, reason="Second operator took 4 seats")
    with world.session() as s:
        event = s.scalars(
            select(AuditEvent).where(
                AuditEvent.entity_type == "vehicle_run", AuditEvent.entity_id == world.run_id
            )
        ).one()
    assert (event.actor, event.request_id) == ("test:suite", "req-1")
    assert (event.before, event.after) == ({"seats_sellable": 10}, {"seats_sellable": 6})
    assert event.reason == "Second operator took 4 seats"


# --- expiry ---


def test_hold_expires_without_a_worker_after_the_grace_period(world, clock):
    hold = world.reserve()
    assert hold.expires_at == clock() + timedelta(minutes=60)
    clock.advance(minutes=65, seconds=-1)
    assert world.seats() == 8
    clock.advance(seconds=1)
    assert world.seats() == 10
    with pytest.raises(ReservationNotUsable):
        world.book(hold)


def test_booking_in_the_grace_period_works(world, clock):
    hold = world.reserve()
    clock.advance(minutes=64)
    assert world.book(hold).status == "confirmed"


def test_expired_hold_gives_way_to_a_new_one(world, clock):
    first = world.reserve()
    clock.advance(minutes=65)
    second = world.reserve()
    assert second.reference != first.reference
    assert world.seats() == 8


def test_repeated_reserve_in_the_grace_period_never_returns_a_past_expiry(world, clock):
    first = world.reserve()
    clock.advance(minutes=62)
    again = world.reserve()
    assert again.reference == first.reference
    assert again.expires_at == clock() + timedelta(minutes=60)


# --- duplicates and amendments ---


def test_repeated_reserve_returns_the_same_hold(world):
    assert world.reserve() == world.reserve()
    assert world.seats() == 8


def test_repeated_book_returns_the_same_booking_even_much_later(world, clock):
    hold = world.reserve()
    first = world.book(hold)
    clock.advance(hours=5)
    second = world.book(hold)
    assert second.reference == first.reference
    assert [p.ticket_code for p in first.passengers] == [p.ticket_code for p in second.passengers]
    assert world.seats() == 8


def test_lost_confirmation_then_reserve_and_book_again_on_a_full_bus(world, clock):
    first = world.book(world.reserve())
    world.change_seats(set_to=2)
    clock.advance(hours=2)
    hold = world.reserve()
    assert hold.expires_at > clock()
    assert world.book(hold).reference == first.reference
    assert world.seats() == 0


def test_amendment_creates_a_second_booking_then_releases_the_first(world):
    first = world.book(world.reserve(party=adults(3)), party=adults(3))
    second = world.book(world.reserve(party=adults(2)), party=adults(2))
    assert second.reference != first.reference
    assert world.seats() == 5
    world.cancel_booking(first.reference)
    assert world.seats() == 8


def test_same_details_for_another_customer_is_a_new_hold(world):
    assert world.reserve("G1").reference != world.reserve("G2").reference


def test_database_itself_rejects_a_duplicate_confirmed_booking(world):
    first = world.book(world.reserve())
    world.reserve("G2")
    with pytest.raises(IntegrityError, match="uq_bookings_confirmed"), world.db.begin() as c:
        c.execute(
            text("""
                INSERT INTO bookings (reference, reservation_id, channel_id, channel_reference,
                    departure_id, run_id, seats, fingerprint, status,
                    contact_first_name, contact_last_name)
                SELECT 'DUPLICATE', r.id, b.channel_id, b.channel_reference, b.departure_id,
                    b.run_id, b.seats, b.fingerprint, 'confirmed', 'A', 'B'
                FROM bookings b JOIN reservations r
                    ON r.channel_id = b.channel_id AND r.channel_reference = 'G2'
                WHERE b.reference = :reference
            """),
            {"reference": first.reference},
        )


# --- booking and cancelling ---


def test_booking_must_match_its_reservation(world):
    hold = world.reserve()
    with pytest.raises(InvalidRequest):
        world.book(hold, party=adults(3))
    with pytest.raises(ReservationNotFound):
        world.book(hold, ref="SOMEONE-ELSE")
    with pytest.raises(ReservationNotFound):
        world.book(hold, channel="web")


def test_cancel_reservation_is_repeatable_and_tolerates_expiry(world, clock):
    hold = world.reserve()
    world.cancel_reservation(hold.reference)
    world.cancel_reservation(hold.reference)
    assert world.seats() == 10
    with pytest.raises(ReservationNotUsable):
        world.book(hold)

    late = world.reserve("G2")
    clock.advance(hours=2)
    world.cancel_reservation(late.reference, "G2")


def test_cancel_reservation_never_cancels_a_booking(world):
    hold = world.reserve()
    world.book(hold)
    with pytest.raises(ReservationNotUsable):
        world.cancel_reservation(hold.reference)
    with pytest.raises(ReservationNotFound):
        world.cancel_reservation("NOPE")
    assert world.seats() == 8


def test_cancel_booking(world):
    hold = world.reserve()
    booking = world.book(hold)
    world.cancel_booking(booking.reference)
    assert world.seats() == 10
    with pytest.raises(BookingAlreadyCancelled):
        world.cancel_booking(booking.reference)
    with pytest.raises(BookingNotFound):
        world.cancel_booking("NOPE")
    with pytest.raises(ReservationNotUsable):
        world.book(hold)


def test_customer_can_book_again_after_cancelling(world):
    first = world.book(world.reserve())
    world.cancel_booking(first.reference)
    assert world.book(world.reserve()).reference != first.reference


def test_past_and_used_bookings_cannot_be_cancelled(world, clock):
    booking = world.book(world.reserve())
    with world.session() as s, s.begin():
        s.execute(
            update(Passenger)
            .where(Passenger.id == booking.passengers[0].id)
            .values(redeemed_at=clock())
        )
    with pytest.raises(BookingRedeemed):
        world.cancel_booking(booking.reference)
    other = world.book(world.reserve("G2"), ref="G2")
    clock.time = world.starts_at
    with pytest.raises(BookingInPast):
        world.cancel_booking(other.reference, "G2")


# --- what can be sold ---


def test_party_rules(world):
    with pytest.raises(CategoryNotAllowed) as error:
        world.reserve(party=[*adults(1), PartyItem("SENIOR", 1)])
    assert error.value.category == "SENIOR"
    with pytest.raises(CategoryNotAllowed, match="with an adult"):
        world.reserve(party=[PartyItem("CHILD", 1)])
    with pytest.raises(PartySizeNotAllowed) as size:
        world.reserve(party=adults(9))
    assert (size.value.minimum, size.value.maximum) == (1, 8)
    for party in ([], adults(0), adults(-1)):
        with pytest.raises(InvalidRequest):
            world.reserve(party=party)


def test_unknown_product_and_departure(world, clock):
    with pytest.raises(ProductNotFound):
        world.reserve(product="zzz")
    with pytest.raises(DepartureNotFound):
        world.reserve(starts_at=world.starts_at + timedelta(minutes=1))
    with pytest.raises(DepartureInPast):
        world.reserve(starts_at=clock() - timedelta(days=1))


def test_cutoff_closes_sales_but_honours_existing_holds(world, clock):
    clock.time = world.starts_at - timedelta(hours=2, seconds=1)
    hold = world.reserve()
    clock.advance(seconds=1)
    assert world.seats() == 0
    with pytest.raises(NotEnoughSeats) as error:
        world.reserve("G2")
    assert error.value.available == 0
    assert world.book(hold).status == "confirmed"


@pytest.mark.parametrize("table", [Departure, Product, ChannelProduct])
def test_pausing_shows_no_seats_and_availability_agrees_with_reserve(world, table):
    with world.session() as s, s.begin():
        product_id = s.scalar(select(Product.id).where(Product.code == world.product("a")))
        column = table.id if table is Product else table.product_id
        values = {"blocked": True} if table is Departure else {"active": False}
        s.execute(update(table).where(column == product_id).values(**values))
    assert world.seats("a") == 0
    assert world.seats("b") == 10
    with pytest.raises(NotEnoughSeats):
        world.reserve(product="a")


def test_availability_range_includes_both_ends(world, clock):
    def count(start, end):
        with world.session() as s:
            return len(
                inventory.availability(
                    s, world.channel("gyg"), world.product("a"), start, end, clock
                )
            )

    minute = timedelta(minutes=1)
    assert count(world.starts_at, world.starts_at + minute) == 1
    assert count(world.starts_at - minute, world.starts_at) == 1
    assert count(world.starts_at + minute, world.starts_at + 2 * minute) == 0
    with pytest.raises(InvalidRequest):
        count(world.starts_at, world.starts_at - minute)


# --- database safeguards ---


def test_vehicle_cannot_be_on_two_overlapping_runs(world):
    with world.session() as s:
        run = s.get_one(VehicleRun, world.run_id)
        bus = s.scalars(select(Vehicle).where(Vehicle.name == f"WORLD bus {world.n}")).one()
        clash = VehicleRun(
            name="clash",
            starts_at=run.ends_at - timedelta(hours=1),
            ends_at=run.ends_at + timedelta(hours=1),
            seats_sellable=5,
        )
        s.add(clash)
        s.flush()
        with pytest.raises(IntegrityError, match="overlap"):
            assign_vehicle(s, clash, bus)


@pytest.mark.parametrize(
    "statement",
    ["UPDATE audit_events SET actor = 'x'", "DELETE FROM audit_events", "TRUNCATE audit_events"],
)
def test_audit_events_cannot_be_changed(world, statement):
    world.reserve()
    with pytest.raises(DBAPIError, match="cannot be changed"), world.db.begin() as connection:
        connection.execute(text(statement))


def test_audit_holds_no_personal_data_and_covers_the_lifecycle(world):
    booking = world.book(world.reserve(), comment="allergic to nuts")
    world.cancel_booking(booking.reference)
    with world.session() as s:
        reservation_id = s.scalar(select(Booking.reservation_id).where(Booking.id == booking.id))
        events = s.scalars(
            select(AuditEvent)
            .where(
                (AuditEvent.entity_type == "booking") & (AuditEvent.entity_id == booking.id)
                | (AuditEvent.entity_type == "reservation")
                & (AuditEvent.entity_id == reservation_id)
            )
            .order_by(AuditEvent.id)
        ).all()
    assert [e.action for e in events] == [
        "reservation.held",
        "booking.confirmed",
        "booking.cancelled",
    ]
    assert not any(w in str([e.before, e.after]) for e in events for w in ("山田", "nuts"))


def test_percent_sign_is_rejected_in_product_ids(world):
    with pytest.raises(IntegrityError, match="external_id"), world.session() as s:
        s.execute(
            update(ChannelProduct)
            .where(ChannelProduct.external_id == world.product("a"))
            .values(external_id="50%off")
        )
