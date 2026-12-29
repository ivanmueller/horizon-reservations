"""The GetYourGuide endpoints, checked against GetYourGuide's own specification."""

import json
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from pathlib import Path

import pytest
import yaml
from conftest import adults
from fastapi import FastAPI
from fastapi.testclient import TestClient
from jsonschema import Draft4Validator
from sqlalchemy import select, update

from horizon.channels.gyg import routes
from horizon.channels.gyg.auth import FAILURES_PER_MINUTE, Authenticator
from horizon.channels.gyg.errors import GygError
from horizon.db import make_web_engine
from horizon.models import ApiExchange, AuditEvent, Departure, VehicleRun

SPEC = yaml.safe_load(
    (
        Path(__file__).parent.parent / "openapi/supplier-api-supplier-endpoints.bundled.yaml"
    ).read_text()
)
NEW = ("synthetic-user", "synthetic-password-0123456789")
OLD = ("synthetic-old-user", "synthetic-old-password-0123456789")
AVAILABILITY = "/1/get-availabilities/"
RESERVE = "/1/reserve/"
CANCEL = "/1/cancel-reservation/"
REFERENCE = "GYG189H3K1"

seen: dict[str, set[str]] = defaultdict(set)


def response_schemas(path: str, *, errors: bool) -> list[dict]:
    """The documented success or error schemas of an endpoint.

    They are checked separately because the "empty success" schema also matches errors.
    """
    [operation] = SPEC["paths"][path].values()
    options = operation["responses"]["200"]["content"]["application/json"]["schema"]["oneOf"]
    schemas = [SPEC["components"]["schemas"][o["$ref"].rsplit("/", 1)[1]] for o in options]
    return [s for s in schemas if ("errorCode" in s["properties"]) == errors]


def check_against_spec(path: str, answer: dict) -> None:
    schemas = response_schemas(path, errors="errorCode" in answer)
    # OpenAPI 3.0 schemas are a dialect of JSON Schema draft 4.
    validator = Draft4Validator({"anyOf": schemas, "components": SPEC["components"]})
    problems = [e.message for error in validator.iter_errors(answer) for e in error.context]
    assert not problems, (answer, problems)


def documented_codes(path: str) -> set[str]:
    schemas = response_schemas(path, errors=True)
    return {code for s in schemas for code in s["properties"]["errorCode"]["enum"]}


class Gyg:
    """Plays the part of GetYourGuide."""

    def __init__(self, world, url):
        self.world = world
        self.engine = make_web_engine(url)
        app = FastAPI(redirect_slashes=False)
        app.include_router(
            routes.create_router(self.engine, [NEW, OLD], world.clock, world.channel("gyg"))
        )
        self.client = TestClient(app)

    def call(self, path, body=None, *, params=None, auth=NEW, **kwargs):
        if path.startswith(AVAILABILITY.rstrip("/")):
            response = self.client.get(path, params=params, auth=auth, **kwargs)
        else:
            if body is not None:
                kwargs["content"] = body if isinstance(body, bytes) else json.dumps(body)
            response = self.client.post(path, auth=auth, **kwargs)
        assert response.status_code == 200
        assert response.headers["content-type"] == "application/json"
        answer = response.json()
        assert ("data" in answer) != ("errorCode" in answer)
        documented = path.partition("?")[0].rstrip("/") + "/"
        check_against_spec(documented, answer)
        if "errorCode" in answer:
            assert answer["errorMessage"]
            seen[documented].add(answer["errorCode"])
        return answer

    def availability(self, product="a", start="2027-01-15T00:00:00-06:00", end=None, **kwargs):
        params = {
            "productId": self.world.product(product),
            "fromDateTime": start,
            "toDateTime": end or "2027-01-15T23:59:59-06:00",
        }
        return self.call(AVAILABILITY, params=params, **kwargs)

    def vacancies(self, product="a"):
        [slot] = self.availability(product)["data"]["availabilities"]
        return slot["vacancies"]

    def reserve(self, items=None, reference=REFERENCE, **changes):
        data = {
            "productId": self.world.product("a"),
            "dateTime": "2027-01-15T08:00:00-06:00",
            "bookingItems": items or [{"category": "ADULT", "count": 2}],
            "gygBookingReference": reference,
            **changes,
        }
        return self.call(RESERVE, {"data": {k: v for k, v in data.items() if v is not None}})

    def cancel(self, reservation, reference=REFERENCE):
        return self.call(
            CANCEL,
            {"data": {"reservationReference": reservation, "gygBookingReference": reference}},
        )


@pytest.fixture
def gyg(world, database_url):
    gyg = Gyg(world, database_url)
    yield gyg
    gyg.engine.dispose()


def test_the_spec_check_itself_rejects_wrong_answers():
    for path, wrong in [
        (AVAILABILITY, {"data": {"availabilities": [{"productId": "x"}]}}),
        (RESERVE, {"data": {}}),
        (CANCEL, {"errorCode": "NO_AVAILABILITY"}),
    ]:
        with pytest.raises(AssertionError):
            check_against_spec(path, wrong)


# --- availability ---


def test_availability(gyg):
    assert gyg.availability() == {
        "data": {
            "availabilities": [
                {
                    "dateTime": "2027-01-15T08:00:00-06:00",
                    "productId": gyg.world.product("a"),
                    "cutoffSeconds": 7200,
                    "vacancies": 10,
                }
            ]
        }
    }


def test_sold_out_departures_are_listed_and_empty_ranges_are_empty(gyg):
    gyg.world.change_seats(set_to=0)
    assert gyg.vacancies() == 0
    empty = gyg.availability(start="2027-02-01T00:00:00-06:00", end="2027-02-02T00:00:00-06:00")
    assert empty == {"data": {"availabilities": []}}


def test_other_offsets_and_an_unencoded_plus_are_understood(gyg):
    product = gyg.world.product("a")
    answer = gyg.call(
        f"{AVAILABILITY}?productId={product}"
        "&fromDateTime=2027-01-15T14:00:00+00:00&toDateTime=2027-01-15T16:00:00+02:00"
    )
    assert len(answer["data"]["availabilities"]) == 1


def test_vacancies_are_capped(gyg):
    with gyg.world.session() as s, s.begin():
        s.execute(
            update(VehicleRun).where(VehicleRun.id == gyg.world.run_id).values(seats_sellable=9000)
        )
    assert gyg.vacancies() == 5000


@pytest.mark.parametrize(
    "params",
    [
        {},
        {"productId": "x", "fromDateTime": "2027-01-15", "toDateTime": "2027-01-16"},
        {"fromDateTime": "2027-01-16T00:00:00-06:00", "toDateTime": "2027-01-15T00:00:00-06:00"},
        {"fromDateTime": "0001-01-01T00:00:00+14:00", "toDateTime": "2027-01-15T00:00:00-06:00"},
        {"fromDateTime": "2027-01-15T00:00:00", "toDateTime": "2027-01-15T00:00:00-06:00"},
    ],
)
def test_invalid_availability_queries(gyg, params):
    if params:
        params = {"productId": gyg.world.product("a"), **params}
    assert gyg.call(AVAILABILITY, params=params)["errorCode"] == "VALIDATION_FAILURE"


# --- reserve ---


def test_reserve_then_cancel_moves_the_vacancies_as_gyg_checks(gyg):
    answer = gyg.reserve([{"category": "ADULT", "count": 2}, {"category": "CHILD", "count": 1}])
    assert answer["data"]["reservationExpiration"] == "2027-01-10T16:00:00+00:00"
    assert gyg.vacancies("a") == gyg.vacancies("b") == 7
    assert gyg.cancel(answer["data"]["reservationReference"]) == {"data": {}}
    assert gyg.vacancies() == 10


def test_paths_work_without_the_trailing_slash(gyg):
    gyg.availability()
    params = {"productId": "nope", "fromDateTime": "2027-01-15T00:00:00-06:00"}
    assert "errorCode" in gyg.call(AVAILABILITY.rstrip("/"), params=params)
    assert gyg.call(RESERVE.rstrip("/"), {})["errorCode"] == "VALIDATION_FAILURE"


def test_repeated_reserve_and_fields_we_do_not_know(gyg):
    first = gyg.reserve(gygActivityReference="1", somethingNew={"a": 1})
    assert gyg.reserve() == first
    assert gyg.vacancies() == 8


def test_no_availability_always_agrees_with_the_availability_answer(gyg):
    gyg.world.change_seats(set_to=1)
    assert gyg.reserve()["errorCode"] == "NO_AVAILABILITY"
    assert gyg.vacancies() == 1

    gyg.world.clock.time = gyg.world.starts_at - timedelta(hours=1)
    assert gyg.reserve([{"category": "ADULT", "count": 1}])["errorCode"] == "NO_AVAILABILITY"
    assert gyg.vacancies() == 0

    assert gyg.reserve(dateTime="2027-01-15T09:00:00-06:00")["errorCode"] == "NO_AVAILABILITY"


def test_paused_product_is_not_reported_as_invalid(gyg):
    with gyg.world.session() as s, s.begin():
        s.execute(
            update(Departure).where(Departure.run_id == gyg.world.run_id).values(blocked=True)
        )
    assert gyg.vacancies() == 0
    assert gyg.reserve()["errorCode"] == "NO_AVAILABILITY"


@pytest.mark.parametrize("category", ["SENIOR", "GROUP", "WIZARD"])
def test_category_not_sold(gyg, category):
    answer = gyg.reserve([{"category": "ADULT", "count": 1}, {"category": category, "count": 1}])
    assert (answer["errorCode"], answer["ticketCategory"]) == ("INVALID_TICKET_CATEGORY", category)


def test_child_without_an_adult(gyg):
    answer = gyg.reserve([{"category": "CHILD", "count": 1}])
    assert (answer["errorCode"], answer["ticketCategory"]) == ("INVALID_TICKET_CATEGORY", "CHILD")


def test_party_too_large(gyg):
    answer = gyg.reserve([{"category": "ADULT", "count": 9}])
    assert answer["errorCode"] == "INVALID_PARTICIPANTS_CONFIGURATION"
    assert answer["participantsConfiguration"] == {"min": 1, "max": 8}


@pytest.mark.parametrize(
    "changes",
    [
        {"productId": None},
        {"dateTime": None},
        {"dateTime": "tomorrow"},
        {"dateTime": "2027-01-15T08:00:00"},
        {"dateTime": "9999-12-31T23:59:59-06:00"},
        {"dateTime": "2026-12-01T08:00:00-06:00"},
        {"gygBookingReference": None},
        {"gygBookingReference": ""},
        {"items": [{"category": "ADULT", "count": 0}]},
        {"items": [{"category": "ADULT", "count": -2}]},
        {"items": [{"category": "ADULT"}]},
    ],
)
def test_invalid_reservations(gyg, changes):
    assert gyg.reserve(**changes)["errorCode"] == "VALIDATION_FAILURE"
    assert gyg.vacancies() == 10


@pytest.mark.parametrize(
    "body", [b"", b"{", b"[]", b"null", b'{"data": []}', b"\xff\xfe", b"[" * 200_000]
)
def test_malformed_bodies(gyg, body):
    assert gyg.call(RESERVE, body)["errorCode"] == "VALIDATION_FAILURE"


def test_oversized_body(gyg):
    assert "too large" in gyg.call(RESERVE, b" " * 1_000_001)["errorMessage"]


def test_unusual_text_is_stored(gyg):
    assert "data" in gyg.reserve(reference="GYG-Ünï-山田-\x00\ud800")


# --- cancel-reservation ---


def test_gyg_cancels_a_hold_at_the_moment_it_expires(gyg):
    reservation = gyg.reserve()["data"]["reservationReference"]
    gyg.world.clock.advance(minutes=60)
    assert gyg.cancel(reservation) == {"data": {}}
    assert gyg.cancel(reservation) == {"data": {}}
    assert gyg.vacancies() == 10


def test_cancelling_what_does_not_exist_or_is_booked(gyg):
    assert gyg.cancel("NOPE")["errorCode"] == "INVALID_RESERVATION"
    hold = gyg.world.reserve(REFERENCE, adults(2))
    assert gyg.cancel(hold.reference, "GYG-OTHER")["errorCode"] == "INVALID_RESERVATION"
    gyg.world.book(hold, REFERENCE)
    assert gyg.cancel(hold.reference)["errorCode"] == "INVALID_RESERVATION"
    assert gyg.vacancies() == 8


# --- login ---


@pytest.mark.parametrize("path", [AVAILABILITY, RESERVE, CANCEL])
@pytest.mark.parametrize(
    "header",
    [None, "", "Basic", "Basic !!!", "Basic Og==", "Bearer abc", "Basic c3ludGhldGljLXVzZXI6eA=="],
)
def test_bad_credentials(gyg, path, header):
    headers = {} if header is None else {"Authorization": header}
    answer = gyg.call(path, auth=None, headers=headers)
    assert answer["errorCode"] == "AUTHORIZATION_FAILURE"


def test_login_is_checked_before_the_body(gyg):
    answer = gyg.call(RESERVE, b"not json", auth=("synthetic-user", "wrong"))
    assert answer["errorCode"] == "AUTHORIZATION_FAILURE"


def test_previous_credentials_work_during_rotation(gyg):
    assert "data" in gyg.availability(auth=OLD)
    mixed = (NEW[0], OLD[1])
    assert gyg.availability(auth=mixed)["errorCode"] == "AUTHORIZATION_FAILURE"


@pytest.mark.parametrize("path", [AVAILABILITY, RESERVE, CANCEL])
def test_password_guessing_is_limited_but_never_locks_gyg_out(gyg, path):
    for _ in range(FAILURES_PER_MINUTE):
        assert gyg.call(path, auth=("a", "b"))["errorCode"] == "AUTHORIZATION_FAILURE"
    assert gyg.call(path, auth=("a", "b"))["errorCode"] == "RATE_LIMIT_EXCEEDED"
    assert "data" in gyg.availability()


def test_guessing_limit_ends_after_a_minute():
    now = [0.0]
    authenticator = Authenticator([NEW], timer=lambda: now[0])

    def code():
        with pytest.raises(GygError) as error:
            authenticator.check(None)
        return error.value.body["errorCode"]

    codes = [code() for _ in range(FAILURES_PER_MINUTE + 1)]
    assert codes[-1] == "RATE_LIMIT_EXCEEDED"
    now[0] = 61
    assert code() == "AUTHORIZATION_FAILURE"


# --- unexpected failures ---


@pytest.mark.parametrize("path", [AVAILABILITY, RESERVE, CANCEL])
def test_unexpected_errors_are_reported_without_details(gyg, monkeypatch, caplog, path):
    def broken(*_, **__):
        raise RuntimeError("secret detail")

    monkeypatch.setattr(routes.inventory, "availability", broken)
    monkeypatch.setattr(routes.reservations, "reserve", broken)
    monkeypatch.setattr(routes.reservations, "cancel_reservation", broken)
    answer = {
        AVAILABILITY: gyg.availability,
        RESERVE: gyg.reserve,
        CANCEL: lambda: gyg.cancel("X"),
    }[path]()
    assert answer["errorCode"] == "INTERNAL_SYSTEM_FAILURE"
    assert "secret" not in answer["errorMessage"]
    assert "secret detail" in caplog.text


def test_a_stuck_database_is_answered_within_gygs_limit(gyg):
    with gyg.world.session() as s, s.begin():
        s.get_one(VehicleRun, gyg.world.run_id, with_for_update=True)
        assert gyg.reserve()["errorCode"] == "INTERNAL_SYSTEM_FAILURE"
    assert gyg.vacancies() == 10


# --- logging ---


def exchanges(gyg):
    with gyg.world.session() as s:
        return s.scalars(
            select(ApiExchange)
            .where(ApiExchange.channel == gyg.world.channel("gyg"))
            .order_by(ApiExchange.id)
        ).all()


def test_requests_are_logged_without_personal_data(gyg):
    gyg.reserve(comment="allergic to nuts", travelers=[{"firstName": "Zoë"}])
    gyg.reserve([{"category": "ADULT", "count": 9}])
    gyg.availability()
    good, bad, listing = exchanges(gyg)
    assert good.endpoint == "1/reserve"
    assert good.request["data"]["gygBookingReference"] == REFERENCE
    assert good.request["data"]["comment"] == "[hidden]"
    assert good.request["data"]["travelers"] == "[hidden]"
    assert (good.error_code, bad.error_code) == (None, "INVALID_PARTICIPANTS_CONFIGURATION")
    assert listing.response == {"data": {"availabilities": 1}}

    with gyg.world.session() as s:
        event = s.scalars(select(AuditEvent).where(AuditEvent.request_id == good.request_id)).one()
    assert event.action == "reservation.held"


def test_credentials_are_never_logged(gyg):
    gyg.call(RESERVE, b"{}", auth=("intruder", "hunter2-hunter2"))
    [entry] = exchanges(gyg)
    assert entry.request is None
    assert "hunter2" not in str(vars(entry))


def test_logging_failure_does_not_fail_the_request(gyg, monkeypatch):
    monkeypatch.setattr("horizon.channels.gyg.gateway.ApiExchange", None)
    assert "data" in gyg.reserve()


# --- concurrency ---


def test_simultaneous_reservations_through_the_api(gyg):
    with ThreadPoolExecutor(12) as pool:
        answers = list(pool.map(lambda i: gyg.reserve(reference=f"GYG{i}"), range(12)))
    assert sum("data" in a for a in answers) == 5
    assert gyg.vacancies() == 0


# --- keep last: checks what the tests above produced ---


@pytest.mark.parametrize("path", [AVAILABILITY, RESERVE, CANCEL])
def test_every_documented_error_code_was_produced(gyg, path):
    params = {
        "productId": "nope",
        "fromDateTime": "2027-01-15T00:00:00-06:00",
        "toDateTime": "2027-01-16T00:00:00-06:00",
    }
    assert gyg.call(AVAILABILITY, params=params)["errorCode"] == "INVALID_PRODUCT"
    assert gyg.reserve(productId="nope")["errorCode"] == "INVALID_PRODUCT"
    assert gyg.call(CANCEL, {})["errorCode"] == "VALIDATION_FAILURE"
    assert seen[path] == documented_codes(path)
