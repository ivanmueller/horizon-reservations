"""Plays GetYourGuide against the sandbox and checks the seats after every step.

Uses only the synthetic products, and cancels everything it books. Run by GitHub after each
deployment: python3 scripts/sync_check.py https://address   (password in GYG_PASSWORD)
"""

import base64
import json
import os
import random
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import UTC, datetime, timedelta

LAKE, TWO_LAKES = "HT-TEST-LAKE", "HT-TEST-TWOLAKES"  # Two products on one 14-seat bus.
SEATS = 14
USERNAME = "gyg-horizon-sandbox"


class Failed(Exception):
    pass


class GetYourGuide:
    def __init__(self, address: str, password: str) -> None:
        self.address = address.rstrip("/")
        login = base64.b64encode(f"{USERNAME}:{password}".encode()).decode()
        self.headers = {"Authorization": f"Basic {login}", "Content-Type": "application/json"}
        self.open: list[tuple[str, dict[str, str]]] = []  # What still has to be cancelled.
        self.run = f"{int(time.time()):X}"
        self.lines: list[str] = []

    def call(self, path: str, data: dict | None = None, query: dict | None = None) -> dict:
        url = f"{self.address}/1/{path}/"
        if query:
            url += "?" + urllib.parse.urlencode(query)
        body = None if data is None else json.dumps({"data": data}).encode()
        request = urllib.request.Request(url, body, self.headers)
        with urllib.request.urlopen(request, timeout=27) as response:
            return json.load(response)

    def slots(self, product: str, day: str) -> dict[str, int]:
        query = {
            "productId": product,
            "fromDateTime": f"{day}T00:00:00-06:00",
            "toDateTime": f"{day}T23:59:59-06:00",
        }
        found = self.call("get-availabilities", query=query)["data"]["availabilities"]
        return {slot["dateTime"]: slot["vacancies"] for slot in found}

    def reserve(self, product: str, at: str, people: int, reference: str) -> dict:
        answer = self.call(
            "reserve",
            {
                "productId": product,
                "dateTime": at,
                "bookingItems": [{"category": "ADULT", "count": people}],
                "gygBookingReference": reference,
            },
        )
        if "data" in answer:
            hold = {
                "reservationReference": answer["data"]["reservationReference"],
                "gygBookingReference": reference,
            }
            self.open.append(("cancel-reservation", hold))
        return answer

    def book(self, product: str, at: str, people: int, reference: str, hold: dict) -> str:
        data = {
            "productId": product,
            "dateTime": at,
            "reservationReference": hold["data"]["reservationReference"],
            "gygBookingReference": reference,
            "currency": "CAD",
            "bookingItems": [{"category": "ADULT", "count": people, "retailPrice": 5000}],
            "travelers": [
                {
                    "firstName": "Test",
                    "lastName": "Traveler",
                    "email": "test@example.com",
                    "phoneNumber": "+1 555 0100",
                }
            ],
            "comment": "Synthetic booking",
        }
        booking = self.call("book", data)
        if "data" not in booking:
            raise Failed(f"book was refused: {booking}")
        ours = booking["data"]["bookingReference"]
        if self.call("book", data)["data"]["bookingReference"] != ours:
            raise Failed("a repeated book made a second booking")
        self.open = [
            o for o in self.open if o[1].get("reservationReference") != data["reservationReference"]
        ]
        self.open.append(
            (
                "cancel-booking",
                {"bookingReference": ours, "gygBookingReference": reference, "productId": product},
            )
        )
        return ours

    def cancel(self, value: str) -> None:
        [entry] = [o for o in self.open if value in o[1].values()]
        answer = self.call(*entry)
        if "data" not in answer:
            raise Failed(f"{entry[0]} was refused: {answer}")
        self.open.remove(entry)

    def report(self, step: str, result: object) -> None:
        self.lines.append(f"| {step} | {result} |")
        print(f"{step}: {result}")


def check(gyg: GetYourGuide) -> None:
    for _ in range(20):
        day = f"{datetime.now(UTC) + timedelta(days=random.randint(120, 330)):%Y-%m-%d}"
        lake, two = gyg.slots(LAKE, day), gyg.slots(TWO_LAKES, day)
        if len(lake) == 2 and len(two) == 1 and lake[min(lake)] == two[min(two)] == SEATS:
            break
    else:
        raise Failed("found no empty test bus")
    at, two_at = min(lake), min(two)
    gyg.report("Test departure", at)

    def seats(step: str, expected: int) -> None:
        now = gyg.slots(LAKE, day)[at], gyg.slots(TWO_LAKES, day)[two_at]
        if now != (expected, expected):
            raise Failed(f"{step}: {now[0]} and {now[1]} seats free, expected {expected}")
        gyg.report(step, f"{expected} free, on both products")

    first, second, third = (f"GYGSYNC{gyg.run}{letter}" for letter in "ABC")
    seats("Start", 14)

    hold = gyg.reserve(LAKE, at, 2, first)
    seats("Customer starts paying for 2 seats", 12)
    gyg.cancel(hold["data"]["reservationReference"])
    seats("Customer gives up", 14)

    old = gyg.book(LAKE, at, 2, first, gyg.reserve(LAKE, at, 2, first))
    seats("Customer books 2 seats (sent twice)", 12)

    hold = gyg.reserve(LAKE, at, 4, first)
    new = gyg.book(LAKE, at, 4, first, hold)
    gyg.cancel(old)
    seats("Customer changes 2 seats to 4", 10)

    other = gyg.book(TWO_LAKES, two_at, 10, second, gyg.reserve(TWO_LAKES, two_at, 10, second))
    seats("Other product takes the last 10 seats", 0)
    code = gyg.reserve(LAKE, at, 1, third).get("errorCode")
    if code != "NO_AVAILABILITY":
        raise Failed(f"the full bus was not refused: {code}")
    gyg.report("One more person tries", "refused, bus is full")

    gyg.cancel(new)
    seats("Customer cancels 4 seats", 4)
    again = {"bookingReference": new, "gygBookingReference": first, "productId": LAKE}
    code = gyg.call("cancel-booking", again).get("errorCode")
    if code != "BOOKING_ALREADY_CANCELED":
        raise Failed(f"a repeated cancellation answered {code}")
    gyg.report("The same cancellation arrives again", "recognised, nothing changes")
    seats("After the repeated cancellation", 4)
    gyg.cancel(other)
    seats("Everything cancelled", 14)


def notifications(gyg: GetYourGuide) -> None:
    time.sleep(20)  # The worker sends every 5 seconds.
    try:
        with urllib.request.urlopen(f"{gyg.address}/health/worker", timeout=27) as response:
            status = json.load(response)["status"]
    except urllib.error.HTTPError as error:
        status = json.load(error)["status"]
    gyg.report("Background worker", status)
    if status != "ok":
        print(f"::warning::The background worker reports: {status}")


def main() -> int:
    gyg = GetYourGuide(sys.argv[1], os.environ["GYG_PASSWORD"])
    problem = None
    try:
        check(gyg)
    except (Failed, OSError, KeyError, ValueError) as error:
        problem = f"{type(error).__name__}: {error}"
    for path, data in list(gyg.open):
        gyg.call(path, data)
    notifications(gyg)
    gyg.report("Result", problem or "in sync at every step")
    if summary := os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(summary, "a") as file:
            file.write("## Sync check\n\n| Step | Result |\n|---|---|\n")
            file.write("\n".join(gyg.lines) + "\n")
    if problem:
        print(f"::error::Sync check failed. {problem}")
    return 1 if problem else 0


if __name__ == "__main__":
    sys.exit(main())
