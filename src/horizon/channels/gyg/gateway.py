"""What every GetYourGuide endpoint shares: login, parsing, errors, format and logging.

Every answer is HTTP 200 with either `data` or `errorCode`, never both. GetYourGuide treats
any other status as a server failure.
"""

import json
import logging
import re
import time
import traceback
import uuid
from collections.abc import Callable
from typing import Any

from fastapi import Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse
from pydantic import ValidationError
from sqlalchemy import Engine
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from horizon.audit import Actor
from horizon.channels.gyg.auth import Authenticator
from horizon.channels.gyg.errors import GygError, from_engine, from_validation
from horizon.clock import Clock
from horizon.engine.errors import EngineError
from horizon.models import ApiExchange

logger = logging.getLogger(__name__)

MAX_BODY_BYTES = 1_000_000

# Only these fields are logged. Anything else, including fields GetYourGuide may add later,
# could be personal data and is replaced.
_LOGGED_FIELDS = {
    "data", "productId", "fromDateTime", "toDateTime", "dateTime", "bookingItems", "category",
    "count", "groupSize", "retailPrice", "currency", "language", "gygBookingReference",
    "gygActivityReference", "reservationReference", "reservationExpiration", "bookingReference",
    "errorCode", "errorMessage", "ticketCategory", "participantsConfiguration", "min", "max",
}  # fmt: skip

# Never logged, but it helps to see that they were sent.
_PERSONAL_FIELDS = {"travelers", "comment", "travelerHotel", "addonItems"}
_CATEGORY_FIELDS = {"category", "ticketCategory"}
_CATEGORY = re.compile(r"[A-Z][A-Z_]{0,29}")

Handler = Callable[[Session, dict[str, Any], Actor], dict[str, Any]]


class Gateway:
    def __init__(
        self, engine: Engine, authenticator: Authenticator, clock: Clock, channel: str
    ) -> None:
        self._engine = engine
        self._authenticator = authenticator
        self._clock = clock
        self.channel = channel

    async def serve(self, request: Request, handler: Handler) -> JSONResponse:
        started = time.monotonic()
        request_id = uuid.uuid4().hex
        payload: dict[str, Any] | None = None
        try:
            # Before the body is read, so strangers cannot make us do any work.
            self._authenticator.check(request.headers.get("authorization"))
            payload = await _read(request)
            data = await run_in_threadpool(self._run, handler, payload, request_id)
            body: dict[str, Any] = {"data": data}
        except GygError as error:
            body = error.body
        except EngineError as error:
            body = self._translate(error, request_id)
        except ValidationError as error:
            body = from_validation(error).body
        except Exception as error:
            body = _unexpected(error, request_id)

        if body.get("errorCode") != "RATE_LIMIT_EXCEEDED":
            duration_ms = round((time.monotonic() - started) * 1000)
            endpoint = request.url.path.strip("/")
            await run_in_threadpool(self._log, request_id, endpoint, payload, body, duration_ms)
        return JSONResponse(body)

    def _run(self, handler: Handler, payload: dict[str, Any], request_id: str) -> dict[str, Any]:
        with Session(self._engine) as session, session.begin():
            return handler(session, payload, Actor(f"channel:{self.channel}", request_id))

    @staticmethod
    def _translate(error: EngineError, request_id: str) -> dict[str, Any]:
        try:
            return from_engine(error).body
        except KeyError as missing:
            return _unexpected(missing, request_id)

    def _log(
        self,
        request_id: str,
        endpoint: str,
        payload: dict[str, Any] | None,
        body: dict[str, Any],
        duration_ms: int,
    ) -> None:
        """Uses its own transaction, so failed requests are kept. Never fails a request."""
        try:
            with Session(self._engine) as session, session.begin():
                session.add(
                    ApiExchange(
                        at=self._clock(),
                        channel=self.channel,
                        request_id=request_id,
                        endpoint=endpoint,
                        request=None if payload is None else redact(payload),
                        response=redact(body),
                        error_code=body.get("errorCode"),
                        duration_ms=duration_ms,
                    )
                )
        except Exception as error:
            log_error("Could not log API exchange", request_id, error)


def log_error(message: str, request_id: str, error: Exception) -> None:
    if not isinstance(error, DBAPIError):
        logger.error("%s, request %s", message, request_id, exc_info=error)
        return
    # PostgreSQL may quote the whole failing row, with customer details, in its error text.
    # Log only its short message and where the error happened.
    diagnostics = getattr(error.orig, "diag", None)
    logger.error(
        "%s, request %s: %s: %s\n%s",
        message,
        request_id,
        type(error.orig).__name__,
        getattr(diagnostics, "message_primary", None),
        "".join(traceback.format_tb(error.__traceback__)),
    )


def _unexpected(error: Exception, request_id: str) -> dict[str, Any]:
    log_error("Unexpected error", request_id, error)
    return GygError(
        "INTERNAL_SYSTEM_FAILURE", f"An unexpected error occurred. Reference: {request_id}"
    ).body


async def _read(request: Request) -> dict[str, Any]:
    if request.method == "GET":
        return {name: _clean(value) for name, value in request.query_params.items()}
    raw = bytearray()
    async for chunk in request.stream():
        raw += chunk
        if len(raw) > MAX_BODY_BYTES:
            raise GygError("VALIDATION_FAILURE", "The request is too large.")
    try:
        payload = _clean(json.loads(raw))
    except (ValueError, RecursionError):
        raise GygError("VALIDATION_FAILURE", "The request is not valid JSON.") from None
    if not isinstance(payload, dict):
        raise GygError("VALIDATION_FAILURE", "The request must be a JSON object.")
    return payload


def _clean(value: Any) -> Any:
    """Remove the few characters that are legal in JSON but that PostgreSQL cannot store."""
    if isinstance(value, str):
        return value.replace("\x00", "").encode("utf-8", "replace").decode()
    if isinstance(value, list):
        return [_clean(item) for item in value]
    if isinstance(value, dict):
        return {_clean(key): _clean(item) for key, item in value.items()}
    return value


def redact(value: Any) -> Any:
    if isinstance(value, dict):
        kept: dict[str, Any] = {}
        unknown = 0
        for key, item in value.items():
            if key == "availabilities":
                kept[key] = len(item)  # A year of departures would swamp the log.
            elif key in _CATEGORY_FIELDS and isinstance(item, str):
                kept[key] = item if _CATEGORY.fullmatch(item) else "[hidden]"
            elif key in _LOGGED_FIELDS:
                kept[key] = redact(item)
            elif key in _PERSONAL_FIELDS:
                kept[key] = "[hidden]"
            else:
                unknown += 1  # Even the name of an unexpected field could be personal.
        if unknown:
            kept["[unknown fields]"] = unknown
        return kept
    if isinstance(value, list):
        return [redact(item) for item in value[:20]]
    if isinstance(value, str):
        return value[:300]
    return value
