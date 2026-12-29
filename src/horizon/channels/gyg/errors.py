"""Translation of errors into GetYourGuide's codes.

Two codes switch a product off at GetYourGuide, so they need care: INVALID_PRODUCT always
does, and NO_AVAILABILITY does if our availability response still shows enough seats.
"""

from typing import Any

from pydantic import ValidationError

from horizon.engine.errors import (
    BookingAlreadyCancelled,
    BookingInPast,
    BookingNotFound,
    BookingRedeemed,
    CategoryNotAllowed,
    DepartureInPast,
    DepartureNotFound,
    EngineError,
    InvalidRequest,
    NotEnoughSeats,
    PartySizeNotAllowed,
    ProductNotFound,
    ReservationNotFound,
    ReservationNotUsable,
)

_CODES: dict[type[EngineError], str] = {
    InvalidRequest: "VALIDATION_FAILURE",
    DepartureInPast: "VALIDATION_FAILURE",
    ProductNotFound: "INVALID_PRODUCT",
    # Consistent with availability, which lists nothing at that time.
    DepartureNotFound: "NO_AVAILABILITY",
    NotEnoughSeats: "NO_AVAILABILITY",
    CategoryNotAllowed: "INVALID_TICKET_CATEGORY",
    PartySizeNotAllowed: "INVALID_PARTICIPANTS_CONFIGURATION",
    ReservationNotFound: "INVALID_RESERVATION",
    ReservationNotUsable: "INVALID_RESERVATION",
    BookingNotFound: "INVALID_BOOKING",
    BookingAlreadyCancelled: "BOOKING_ALREADY_CANCELED",
    BookingInPast: "BOOKING_IN_PAST",
    BookingRedeemed: "BOOKING_REDEEMED",
}


class GygError(Exception):
    def __init__(self, code: str, message: str, **details: Any) -> None:
        super().__init__(message)
        self.body: dict[str, Any] = {"errorCode": code, "errorMessage": message, **details}


def from_engine(error: EngineError) -> GygError:
    details: dict[str, Any] = {}
    if isinstance(error, CategoryNotAllowed):
        details["ticketCategory"] = error.category
    if isinstance(error, PartySizeNotAllowed):
        # GetYourGuide copies these limits into the product's settings.
        details["participantsConfiguration"] = {"min": error.minimum, "max": error.maximum}
    # A missing entry is a bug: KeyError becomes INTERNAL_SYSTEM_FAILURE and is logged.
    return GygError(_CODES[type(error)], str(error), **details)


def from_validation(error: ValidationError) -> GygError:
    problems = error.errors(include_url=False, include_context=False)
    for problem in problems:
        if problem["type"] == "literal_error" and problem["loc"][-1] == "category":
            category = str(problem["input"])[:50]
            return GygError(
                "INVALID_TICKET_CATEGORY",
                f"Unknown ticket category {category}.",
                ticketCategory=category,
            )
    # Field names and reasons only. The values may be personal data.
    summary = "; ".join(
        f"{'.'.join(map(str, problem['loc']))}: {problem['msg']}" for problem in problems[:5]
    )
    return GygError("VALIDATION_FAILURE", summary)
