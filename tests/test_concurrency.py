"""Real simultaneous transactions against PostgreSQL."""

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

from conftest import adults

from horizon.engine.errors import EngineError, NotEnoughSeats, SeatChangeRejected

WORKERS = 12


def together(task):
    barrier = Barrier(WORKERS)

    def run(index):
        barrier.wait()
        try:
            return task(index)
        except EngineError as error:
            return error

    with ThreadPoolExecutor(WORKERS) as pool:
        return list(pool.map(run, range(WORKERS)))


def test_last_seats_are_never_oversold_across_products_and_channels(world):
    results = together(
        lambda i: world.reserve(
            f"REF{i}", adults(3), product="ab"[i % 2], channel=("gyg", "web")[i % 3 == 0]
        )
    )
    refused = [r for r in results if isinstance(r, NotEnoughSeats)]
    assert len(refused) == WORKERS - 3
    assert world.seats() == 1


def test_simultaneous_identical_reserves_make_one_hold(world):
    assert len({hold.reference for hold in together(lambda _: world.reserve())}) == 1
    assert world.seats() == 8


def test_simultaneous_identical_books_make_one_booking(world):
    hold = world.reserve()
    assert len({booking.reference for booking in together(lambda _: world.book(hold))}) == 1
    assert world.seats() == 8


def test_lowering_the_limit_while_selling_never_oversells(world):
    def task(i):
        return world.change_seats(change_by=-1) if i % 2 else world.reserve(f"REF{i}")

    results = together(task)
    lowered = sum(1 for r in results[1::2] if not isinstance(r, SeatChangeRejected))
    held = sum(2 for r in results[::2] if not isinstance(r, NotEnoughSeats))
    assert held + lowered <= 10
    assert world.seats() == 10 - lowered - held


def test_booking_and_cancelling_one_hold_has_one_winner(world):
    hold = world.reserve()
    results = together(
        lambda i: world.book(hold) if i % 2 else world.cancel_reservation(hold.reference)
    )
    booked = [r for r in results[1::2] if not isinstance(r, EngineError)]
    assert len(booked) in (0, WORKERS // 2)
    assert world.seats() == (8 if booked else 10)
