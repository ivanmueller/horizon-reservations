"""The endpoints GetYourGuide calls."""

import re
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from pydantic import AwareDatetime, BaseModel, Field, field_validator
from sqlalchemy import Engine
from sqlalchemy.orm import Session

from horizon.audit import Actor
from horizon.channels.gyg.auth import Authenticator
from horizon.channels.gyg.errors import GygError
from horizon.channels.gyg.gateway import Gateway, Handler
from horizon.channels.gyg.generated.supplier_api import (
    BookingCancellationRequest,
    ReservationCancellationRequest,
    ReservationRequest,
)
from horizon.channels.gyg.generated.supplier_api import Data2 as BookingData
from horizon.clock import Clock
from horizon.engine import inventory, reservations
from horizon.engine.reservations import Contact, PartyItem

CHANNEL = "getyourguide"
# GetYourGuide caps vacancies at this number.
MAX_VACANCIES = 5000


class AvailabilityQuery(BaseModel):
    """The specs generate no model for query parameters, so this one is written by hand."""

    product_id: str = Field(alias="productId", min_length=1)
    from_date_time: AwareDatetime = Field(alias="fromDateTime")
    to_date_time: AwareDatetime = Field(alias="toDateTime")

    @field_validator("from_date_time", "to_date_time", mode="before")
    @classmethod
    def _restore_plus(cls, value: Any) -> Any:
        # An unencoded "+02:00" in a URL arrives as " 02:00".
        return re.sub(r" (\d\d:?\d\d)$", r"+\1", value) if isinstance(value, str) else value


def _sane(moment: datetime) -> datetime:
    if not 2000 <= moment.year <= 2100:
        raise GygError("VALIDATION_FAILURE", "The date is out of range.")
    return moment


def local_time(moment: datetime, timezone: str) -> str:
    """Activity times use the local offset, such as 2027-01-15T08:00:00-06:00."""
    return moment.astimezone(ZoneInfo(timezone)).isoformat(timespec="seconds")


def expiry_time(moment: datetime) -> str:
    """Expiry times must end in +00:00. GetYourGuide may reject "Z"."""
    return moment.astimezone(UTC).isoformat(timespec="seconds")


def _price(item: Any) -> int | None:
    """The price charged, or None if it is missing or makes no sense."""
    price = item.get("retailPrice") if isinstance(item, dict) else None
    return price if type(price) is int and 0 <= price < 2**63 else None


def parse_booking(payload: dict[str, Any]) -> tuple[BookingData, list[int | None]]:
    """Read a booking and its prices, tolerating gaps in fields we can do without.

    The customer has already paid. GetYourGuide says a price must never fail a booking, and
    its own examples omit fields that its specification requires.
    """
    data = payload.get("data")
    if not isinstance(data, dict):
        raise GygError("VALIDATION_FAILURE", "data: Field required")
    items = data.get("bookingItems")
    prices = [_price(item) for item in items] if isinstance(items, list) else []
    travelers = data.get("travelers")
    blank = dict.fromkeys(("firstName", "lastName", "email", "phoneNumber"), "")

    def without_nulls(value: dict[str, Any]) -> dict[str, Any]:
        return {key: item for key, item in value.items() if item is not None}

    data = {"currency": "", "comment": "", **without_nulls(data)}
    if isinstance(items, list):
        data["bookingItems"] = [
            {**item, "retailPrice": 0} if isinstance(item, dict) else item for item in items
        ]
    if isinstance(travelers, list):
        data["travelers"] = [
            {**blank, **without_nulls(person)} if isinstance(person, dict) else person
            for person in travelers
        ]
    return BookingData.model_validate(data), prices


def create_router(
    engine: Engine,
    credentials: Sequence[tuple[str, str]],
    clock: Clock,
    channel: str = CHANNEL,
) -> APIRouter:
    router = APIRouter()
    gateway = Gateway(engine, Authenticator(credentials), clock, channel)

    def get_availabilities(
        session: Session, payload: dict[str, Any], actor: Actor
    ) -> dict[str, Any]:
        query = AvailabilityQuery.model_validate(payload)
        found = inventory.availability(
            session,
            channel,
            query.product_id,
            _sane(query.from_date_time),
            _sane(query.to_date_time),
            clock,
        )
        return {
            "availabilities": [
                {
                    "dateTime": local_time(departure.starts_at, departure.timezone),
                    "productId": query.product_id,
                    "cutoffSeconds": departure.cutoff_seconds,
                    "vacancies": min(departure.seats, MAX_VACANCIES),
                }
                for departure in found
            ]
        }

    def reserve(session: Session, payload: dict[str, Any], actor: Actor) -> dict[str, Any]:
        data = ReservationRequest.model_validate(payload).data
        hold = reservations.reserve(
            session,
            channel=channel,
            channel_reference=data.gyg_booking_reference,
            external_product_id=data.product_id,
            starts_at=_sane(data.date_time),
            party=[PartyItem(item.category, item.count) for item in data.booking_items],
            actor=actor,
            now=clock,
        )
        return {
            "reservationReference": hold.reference,
            "reservationExpiration": expiry_time(hold.expires_at),
        }

    def cancel_reservation(
        session: Session, payload: dict[str, Any], actor: Actor
    ) -> dict[str, Any]:
        data = ReservationCancellationRequest.model_validate(payload).data
        reservations.cancel_reservation(
            session,
            channel=channel,
            reference=data.reservation_reference,
            channel_reference=data.gyg_booking_reference,
            actor=actor,
            now=clock,
        )
        return {}

    def book(session: Session, payload: dict[str, Any], actor: Actor) -> dict[str, Any]:
        data, prices = parse_booking(payload)
        if data.addon_items:
            raise GygError("INVALID_ADDONS_CONFIGURATION", "Add-ons are not sold.")
        people = [
            Contact(p.first_name, p.last_name, p.email or None, p.phone_number or None)
            for p in data.travelers
        ]
        booking = reservations.book(
            session,
            channel=channel,
            reservation_reference=data.reservation_reference,
            channel_reference=data.gyg_booking_reference,
            external_product_id=data.product_id,
            starts_at=_sane(data.date_time),
            party=[
                PartyItem(item.category, item.count, price)
                for item, price in zip(data.booking_items, prices, strict=True)
            ],
            contact=people[0] if people else Contact("", ""),
            travelers=people if len(people) > 1 else (),
            currency=data.currency or None,
            pickup=data.traveler_hotel,
            language=data.language,
            # GetYourGuide sends a lone line break when there is no comment.
            comment=data.comment.strip() or None,
            actor=actor,
            now=clock,
        )
        return {
            "bookingReference": booking.reference,
            "tickets": [
                {
                    "category": passenger.category,
                    "ticketCode": passenger.ticket_code,
                    "ticketCodeType": "QR_CODE",
                }
                for passenger in booking.passengers
            ],
        }

    def cancel_booking(session: Session, payload: dict[str, Any], actor: Actor) -> dict[str, Any]:
        # The product ID is not compared: the booking reference identifies the booking, and
        # GetYourGuide's own example sends something else in that field.
        data = BookingCancellationRequest.model_validate(payload).data
        reservations.cancel_booking(
            session,
            channel=channel,
            reference=data.booking_reference,
            channel_reference=data.gyg_booking_reference,
            actor=actor,
            now=clock,
        )
        return {}

    def add(method: str, path: str, handler: Handler) -> None:
        async def endpoint(request: Request) -> JSONResponse:
            return await gateway.serve(request, handler)

        # GetYourGuide documents a trailing slash. Accept both, without a redirect.
        for variant in (path, path + "/"):
            router.add_api_route(variant, endpoint, methods=[method])

    add("GET", "/1/get-availabilities", get_availabilities)
    add("POST", "/1/reserve", reserve)
    add("POST", "/1/cancel-reservation", cancel_reservation)
    add("POST", "/1/book", book)
    add("POST", "/1/cancel-booking", cancel_booking)
    return router
