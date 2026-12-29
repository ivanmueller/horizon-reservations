"""Plays the part of GetYourGuide and checks every answer against its specification."""

import json
from collections import defaultdict
from pathlib import Path

import yaml
from fastapi import FastAPI
from fastapi.testclient import TestClient
from jsonschema import Draft4Validator

from horizon.channels.gyg import routes
from horizon.db import make_web_engine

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
BOOK = "/1/book/"
CANCEL_BOOKING = "/1/cancel-booking/"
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

    def book(self, reservation, items=None, reference=REFERENCE, **changes):
        data = {
            "productId": self.world.product("a"),
            "dateTime": "2027-01-15T08:00:00-06:00",
            "bookingItems": items or [{"category": "ADULT", "count": 2, "retailPrice": 9900}],
            "currency": "CAD",
            "gygBookingReference": reference,
            "reservationReference": reservation,
            "travelers": [
                {
                    "firstName": "Zoë",
                    "lastName": "山田",
                    "email": "zoe@example.com",
                    "phoneNumber": "+1 555 0100",
                }
            ],
            "comment": "\n",
            **changes,
        }
        return self.call(BOOK, {"data": {k: v for k, v in data.items() if v is not None}})

    def cancel_booking(self, booking, reference=REFERENCE, product="anything"):
        data = {
            "bookingReference": booking,
            "gygBookingReference": reference,
            "productId": product,
        }
        return self.call(CANCEL_BOOKING, {"data": data})
