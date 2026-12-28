"""Engine errors. Each channel translates these into its partner's error codes."""


class EngineError(Exception):
    pass


class InvalidRequest(EngineError):
    pass


class ProductNotFound(EngineError):
    pass


class DepartureNotFound(EngineError):
    pass


class DepartureInPast(EngineError):
    pass


class NotEnoughSeats(EngineError):
    def __init__(self, requested: int, available: int) -> None:
        super().__init__(f"Not enough seats: requested {requested}, available {available}.")
        self.requested = requested
        self.available = available


class CategoryNotAllowed(EngineError):
    """The product does not sell this category, or not without an adult."""

    def __init__(self, category: str, message: str) -> None:
        super().__init__(message)
        self.category = category


class PartySizeNotAllowed(EngineError):
    def __init__(self, minimum: int, maximum: int) -> None:
        super().__init__(f"A booking must be for {minimum} to {maximum} people.")
        self.minimum = minimum
        self.maximum = maximum


class ReservationNotFound(EngineError):
    pass


class ReservationNotUsable(EngineError):
    """The reservation exists but was cancelled, expired or already used."""


class BookingNotFound(EngineError):
    pass


class BookingAlreadyCancelled(EngineError):
    pass


class BookingInPast(EngineError):
    pass


class BookingRedeemed(EngineError):
    pass


class SeatChangeRejected(EngineError):
    pass
