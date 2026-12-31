import re
from datetime import timedelta

import pytest
from conftest import ACTOR, adults
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import select

from horizon.config import Environment
from horizon.engine import inventory
from horizon.engine.errors import DepartureInPast, InvalidRequest
from horizon.models import AuditEvent, Departure, StaffSession, StaffUser
from horizon.staff import accounts
from horizon.staff.accounts import LoginLimiter
from horizon.staff.pages import COOKIE, create_staff_router

SITE = "https://staff.test"
PASSWORD = "synthetic words"  # noqa: S105


@pytest.fixture(autouse=True)
def quick_passwords(monkeypatch):
    """The real cost makes guessing slow, and these tests too."""
    monkeypatch.setitem(accounts._COST, "n", 16)


@pytest.fixture
def visit(world):
    """Open a browser, logged in with the given role if there is one."""
    app = FastAPI()
    app.include_router(create_staff_router(world.db, Environment.TEST, world.clock))

    def browser(role=None):
        client = TestClient(app, base_url=SITE, headers={"Origin": SITE}, follow_redirects=False)
        if role:
            name = f"{role}{world.n}"
            with world.session() as s, s.begin():
                if not s.scalar(select(StaffUser).where(StaffUser.name == name)):
                    accounts.add_user(s, name, role, ACTOR, world.clock)
                    user = s.scalars(select(StaffUser).where(StaffUser.name == name)).one()
                    user.password_hash = accounts.hash_password(PASSWORD)
            answer = client.post("/staff/login", data={"name": name, "password": PASSWORD})
            assert answer.headers["location"] == "/staff/"
        return client

    return browser


def departure(world, product="a"):
    with world.session() as s:
        return inventory.find_departure(s, world.product(product), world.starts_at)


def last_event(world):
    with world.session() as s:
        return s.scalars(select(AuditEvent).order_by(AuditEvent.id.desc()).limit(1)).one()


# --- access ---


@pytest.mark.parametrize("path", ["", "/", "/runs/1", "/bookings?q=ann", "/products", "/people"])
def test_nothing_is_shown_without_logging_in(visit, path):
    answer = visit().get(f"/staff{path}")
    assert (answer.status_code, answer.headers["location"]) == (303, "/staff/login")


def test_every_change_needs_a_manager(world, visit):
    app = FastAPI()
    router = create_staff_router(world.db, Environment.TEST, world.clock)
    app.include_router(router)
    viewer, stranger = visit("viewer"), visit()
    open_to_all = {"/staff/login", "/staff/logout", "/staff/password"}
    changes = {
        re.sub(r"\{\w+\}", "1", route.path)
        for route in router.routes
        if "POST" in route.methods and route.path not in open_to_all
    }
    assert len(changes) == 10
    for path in changes:
        data = {"reason": "x", "seats": "1"}
        assert viewer.post(path, data=data).status_code == 403, path
        assert stranger.post(path, data=data).status_code == 303, path


def test_wrong_logins_are_refused_and_then_slowed_down(visit):
    client = visit()
    for _ in range(10):
        answer = client.post("/staff/login", data={"name": "nobody", "password": "x"})
        assert answer.status_code == 401 and COOKIE not in answer.cookies
    answer = client.post("/staff/login", data={"name": "nobody", "password": "x"})
    assert answer.status_code == 429


def test_login_limits_are_forgotten_after_ten_minutes():
    time = [0.0]
    limiter = LoginLimiter(lambda: time[0])
    for number in range(60):
        limiter.failed(f"n{number}")
    assert not limiter.allows("someone")
    time[0] = 601
    assert limiter.allows("someone")


def test_login_ends_after_a_while_and_on_logout(world, visit):
    client, other = visit("viewer"), visit("viewer")
    assert client.post("/staff/logout").headers["location"] == "/staff/login"
    assert client.get("/staff/").status_code == 303
    assert other.get("/staff/").status_code == 200
    world.clock.advance(hours=12)
    assert other.get("/staff/").status_code == 303


def test_the_cookie_is_protected_and_only_its_hash_is_stored(world, visit):
    client = visit("viewer")
    token = client.cookies[COOKIE]
    answer = visit().post("/staff/login", data={"name": f"viewer{world.n}", "password": PASSWORD})
    sent = answer.headers["set-cookie"].lower()
    assert all(word in sent for word in ("httponly", "secure", "samesite=lax", "path=/"))
    with world.session() as s:
        assert token not in s.scalars(select(StaffSession.token_hash)).all()


@pytest.mark.parametrize("origin", ["https://evil.test", "null", ""])
def test_forms_from_other_sites_are_refused(world, visit, origin):
    client = visit("manager")
    answer = client.post(
        f"/staff/runs/{world.run_id}/seats",
        data={"seats": "5", "reason": "x"},
        headers={"Origin": origin},
    )
    assert answer.status_code == 403
    assert world.seats() == 10


def test_pages_are_not_cached_or_framed(visit):
    headers = visit("viewer").get("/staff/").headers
    assert headers["cache-control"] == "no-store"
    assert "frame-ancestors 'none'" in headers["content-security-policy"]


# --- departures and bookings ---


def test_day_and_trip_show_seats_and_customers(world, visit):
    world.book(world.reserve(party=adults(3)), party=adults(3), pickup="Hotel <b>ABC</b>")
    world.reserve(ref="GYG2", product="b")
    client = visit("viewer")
    page = client.get("/staff/?date=2027-01-15").text
    assert f"/staff/runs/{world.run_id}" in page and "TEST a" in page
    page = client.get(f"/staff/runs/{world.run_id}").text
    assert re.search(r"<b>5</b> seats left.*<b>3</b> booked.*<b>2</b> being paid for", page)
    assert "山田" in page and "3 adult" in page
    assert "Hotel &lt;b&gt;ABC" in page  # Customers cannot put code on our page.
    assert "Raise or lower" not in page
    assert client.get("/staff/runs/999999").status_code == 404
    assert client.get("/staff/?date=nonsense").status_code == 200


def test_search(world, visit):
    world.book(world.reserve(ref=f"GYGFIND{world.n}"), ref=f"GYGFIND{world.n}")
    client = visit("viewer")
    assert f"GYGFIND{world.n}" in client.get(f"/staff/bookings?q=gygfind{world.n}").text
    assert "山田" in client.get("/staff/bookings", params={"q": "zoë 山田"}).text
    assert "Nothing found" in client.get("/staff/bookings", params={"q": "100%"}).text


def test_a_stopped_worker_is_shown(visit):
    assert "background work has stopped" in visit("viewer").get("/staff/").text


# --- changes ---


def test_seats_are_changed_in_the_managers_name(world, visit):
    client = visit("manager")
    path = f"/staff/runs/{world.run_id}"
    answer = client.post(f"{path}/seats", data={"seats": "6", "reason": "smaller bus"})
    assert "was changed" in client.get(answer.headers["location"]).text
    assert world.seats() == 6
    event = last_event(world)
    assert (event.actor, event.reason) == (f"staff:manager{world.n}", "smaller bus")
    assert "smaller bus" in client.get(path).text


@pytest.mark.parametrize(
    "data",
    [
        {"seats": "1", "reason": "fewer than booked"},
        {"seats": "15", "reason": "more than the bus has"},
        {"seats": "many", "reason": "x"},
        {"seats": "-1", "reason": "x"},
        {"seats": "6", "reason": " "},
        {},
    ],
)
def test_impossible_seat_changes_are_explained(world, visit, data):
    world.book(world.reserve())
    answer = visit("manager").post(f"/staff/runs/{world.run_id}/seats", data=data)
    assert answer.status_code == 409 and "Nothing was changed" in answer.text
    assert world.seats() == 8


def test_stopping_and_opening_sales(world, visit):
    client, id_ = visit("manager"), departure(world).id
    client.post(f"/staff/departures/{id_}/stop", data={"reason": "snow"})
    assert (world.seats("a"), world.seats("b")) == (0, 10)
    client.post(f"/staff/departures/{id_}/open", data={"reason": "cleared"})
    assert world.seats("a") == 10


def test_pausing_a_product(world, visit):
    client = visit("manager")
    with world.session() as s:
        listing = inventory.find_channel_product(s, world.channel("gyg"), world.product("a"))
    client.post(f"/staff/products/{listing.id}/pause", data={"reason": "repairs"})
    assert (world.seats("a"), world.seats("a", "web")) == (0, 10)
    client.post(f"/staff/products/{listing.id}/resume", data={"reason": "done"})
    assert world.seats("a") == 10
    assert client.get("/staff/products").status_code == 200


def test_cancelling_a_tour_lists_the_customers_until_they_are_cancelled(world, visit):
    world.notify("gyg")
    booking = world.book(world.reserve())
    client, id_ = visit("manager"), departure(world).id
    path = f"/staff/runs/{world.run_id}"
    client.post(f"/staff/departures/{id_}/cancel", data={"reason": "road closed"})
    assert (world.seats("a"), world.queued()) == (0, "a")
    assert "1 booking still to cancel" in client.get(path).text
    assert path in client.get("/staff/?date=2027-02-01").text  # A reminder on every day.
    assert last_event(world).action == "departure.cancelled"

    world.cancel_booking(booking.reference)
    assert "No customers are left" in client.get(path).text
    assert path not in client.get("/staff/?date=2027-02-01").text
    assert world.seats("a") == 0

    answer = client.post(f"/staff/departures/{id_}/open", data={"reason": "x"})
    assert answer.status_code == 409 and "Undo the cancellation first" in answer.text
    client.post(f"/staff/departures/{id_}/restore", data={"reason": "road open"})
    assert world.seats("a") == 0
    client.post(f"/staff/departures/{id_}/open", data={"reason": "road open"})
    assert world.seats("a") == 10


def test_a_departed_tour_cannot_be_cancelled(world, clock):
    clock.time = world.starts_at + timedelta(minutes=1)
    with world.session() as s, s.begin(), pytest.raises(DepartureInPast):
        inventory.set_departure_cancelled(
            s, s.get(Departure, departure(world).id), True, actor=ACTOR, reason="x", now=clock
        )


# --- people ---


def test_managing_people(world, visit):
    client, name = visit("manager"), f"dana{world.n}"
    page = client.post("/staff/people", data={"name": name.upper(), "role": "viewer"}).text
    password = re.search(r"<code>(.+?)</code>", page)[1]
    assert password not in client.get("/staff/people").text
    dana = visit()

    def log_in(word):
        return dana.post("/staff/login", data={"name": name, "password": word}).status_code

    assert log_in(password) == 303
    assert dana.get("/staff/people").status_code == 403

    new = {"old": password, "new": "another synthetic", "again": "another synthetic"}
    assert dana.post("/staff/password", data={**new, "again": "different"}).status_code == 409
    assert dana.post("/staff/password", data={**new, "old": "wrong"}).status_code == 409
    assert dana.post("/staff/password", data=new).status_code == 200
    assert dana.get("/staff/").status_code == 303  # Every login ends.
    assert log_in(password) == 401 and log_in("another synthetic") == 303

    with world.session() as s:
        id_ = s.scalars(select(StaffUser.id).where(StaffUser.name == name)).one()
    page = client.post(f"/staff/people/{id_}/password").text
    assert log_in("another synthetic") == 401
    assert log_in(re.search(r"<code>(.+?)</code>", page)[1]) == 303
    client.post(f"/staff/people/{id_}/access", data={"access": "manager"})
    assert dana.get("/staff/people").status_code == 200
    client.post(f"/staff/people/{id_}/access", data={"access": "none"})
    assert dana.get("/staff/").status_code == 303
    for data in ({"name": name, "role": "viewer"}, {"name": "<b>", "role": "viewer"}, {}):
        assert client.post("/staff/people", data=data).status_code == 409


def test_the_owner_can_always_get_back_in(world):
    with world.session() as s, s.begin():
        assert accounts.set_owner_password(s, "synthetic owner 1", ACTOR, world.clock)
        assert not accounts.set_owner_password(s, "synthetic owner 1", ACTOR, world.clock)
        token = accounts.log_in(s, "owner", "synthetic owner 1", world.clock)
        assert accounts.who_is(s, token, world.clock).role == "manager"
        assert accounts.set_owner_password(s, "synthetic owner 2", ACTOR, world.clock)
        assert accounts.who_is(s, token, world.clock) is None
        owner = s.scalars(select(StaffUser).where(StaffUser.name == "owner")).one()
        for attempt in (
            lambda: accounts.reset_password(s, owner.id, ACTOR, world.clock),
            lambda: accounts.set_access(
                s, owner.id, role="viewer", active=False, actor=ACTOR, now=world.clock
            ),
        ):
            with pytest.raises(InvalidRequest):
                attempt()
    assert "synthetic" not in str(vars(last_event(world)))
