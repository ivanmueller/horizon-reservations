"""Tells GetYourGuide when departures sell out or open up.

GetYourGuide allows 1,000 requests per 10 minutes and may disable the endpoint if it is
abused. Each round sends at most `REQUESTS_PER_ROUND` and the worker waits between rounds,
which stays well below that.
"""

import logging
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

import httpx
from sqlalchemy import Engine, select
from sqlalchemy.orm import Session, joinedload

from horizon.channels.gyg.routes import CHANNEL, MAX_VACANCIES, local_time
from horizon.clock import Clock
from horizon.engine.inventory import seats_for_sale, taken_seats
from horizon.models import (
    ApiExchange,
    Channel,
    ChannelProduct,
    Departure,
    NotificationOutbox,
    VehicleRun,
)

logger = logging.getLogger(__name__)

PATH = "/1/notify-availability-update"
REQUESTS_PER_ROUND = 5
SLOTS_PER_REQUEST = 100
FIRST_WAIT = timedelta(seconds=30)
LONGEST_WAIT = timedelta(minutes=30)
# Applies to everything after "too many requests" or refused credentials.
PAUSE = timedelta(minutes=10)


@dataclass(frozen=True)
class Message:
    product: str
    slots: list[dict[str, Any]]
    rows: list[tuple[int, int]]  # outbox ID and version


class Notifier:
    def __init__(
        self,
        engine: Engine,
        client: httpx.Client,
        clock: Clock,
        channel: str = CHANNEL,
    ) -> None:
        self._engine = engine
        self._client = client
        self._clock = clock
        self._channel = channel
        self._paused_until: datetime | None = None

    def send_round(self) -> int:
        """Send what is due and return how many requests were made."""
        sent = 0
        while sent < REQUESTS_PER_ROUND:
            if self._paused_until and self._clock() < self._paused_until:
                break
            # No transaction is open while waiting for GetYourGuide, so a slow answer
            # never holds up a customer's reservation.
            message = self._next_message()
            if message is None:
                break
            self._send(message)
            sent += 1
        return sent

    def _next_message(self) -> Message | None:
        moment = self._clock()
        with Session(self._engine) as session, session.begin():
            self._drop_departed(session, moment)
            due = (
                select(
                    NotificationOutbox, ChannelProduct, Departure, VehicleRun, taken_seats(moment)
                )
                .join(Departure, Departure.id == NotificationOutbox.departure_id)
                .join(VehicleRun, VehicleRun.id == Departure.run_id)
                .join(Channel, Channel.id == NotificationOutbox.channel_id)
                .join(
                    ChannelProduct,
                    (ChannelProduct.product_id == Departure.product_id)
                    & (ChannelProduct.channel_id == Channel.id),
                )
                .options(joinedload(ChannelProduct.product))
                .where(
                    Channel.code == self._channel,
                    # Switched off: whatever is waiting stays in the queue.
                    Channel.notify_availability,
                    NotificationOutbox.failed_at.is_(None),
                    NotificationOutbox.next_attempt_at <= moment,
                )
            )
            first = session.execute(
                due.order_by(NotificationOutbox.next_attempt_at, NotificationOutbox.id).limit(1)
            ).first()
            if first is None:
                return None
            listing = first[1]
            rows = session.execute(
                due.where(ChannelProduct.id == listing.id)
                .order_by(Departure.starts_at)
                .limit(SLOTS_PER_REQUEST)
            ).all()
            return Message(
                product=listing.external_id,
                rows=[(row.id, row.version) for row, *_ in rows],
                slots=[
                    {
                        "dateTime": local_time(departure.starts_at, listing.product.timezone),
                        "productId": listing.external_id,
                        "vacancies": min(
                            seats_for_sale(listing, departure, run, int(taken), moment),
                            MAX_VACANCIES,
                        ),
                        "cutoffSeconds": listing.product.cutoff_seconds,
                    }
                    for _, _, departure, run, taken in rows
                ],
            )

    def _drop_departed(self, session: Session, moment: datetime) -> None:
        for row in session.scalars(
            select(NotificationOutbox)
            .join(Departure)
            .join(Channel)
            .where(Channel.code == self._channel, Departure.starts_at <= moment)
            .order_by(NotificationOutbox.departure_id)
            .with_for_update(of=NotificationOutbox, skip_locked=True)
        ):
            session.delete(row)

    def _send(self, message: Message) -> None:
        body = {"data": {"productId": message.product, "availabilities": message.slots}}
        started = time.monotonic()
        status = 0
        answer: dict[str, Any] = {}
        try:
            response = self._client.post(PATH, json=body)
            status = response.status_code
            try:
                parsed = response.json()
            except ValueError:
                parsed = None
            answer = parsed if isinstance(parsed, dict) else {}
        except httpx.HTTPError as error:
            answer = {"errorCode": "NO_RESPONSE", "errorMessage": type(error).__name__}
        duration_ms = round((time.monotonic() - started) * 1000)
        self._record(message, body, status, answer, duration_ms)

    def _record(
        self,
        message: Message,
        body: dict[str, Any],
        status: int,
        answer: dict[str, Any],
        duration_ms: int,
    ) -> None:
        moment = self._clock()
        # Exactly what the spec promises. A maintenance page or an empty answer is not proof
        # that GetYourGuide has the update.
        accepted = status == 202 and isinstance(answer.get("data"), dict)
        code = None if accepted else str(answer.get("errorCode") or f"HTTP_{status}")[:100]
        # Repeating these cannot help. INVALID_PRODUCT means the option is not connected or
        # not active at GetYourGuide.
        refused = status == 400 and code in ("INVALID_PRODUCT", "VALIDATION_FAILURE")
        if status in (401, 403, 429):
            self._paused_until = moment + PAUSE
        if not accepted:
            logger.log(
                logging.ERROR if refused or status in (401, 403) else logging.WARNING,
                "GetYourGuide did not accept an update of %s: %s",
                message.product,
                code,
            )

        with Session(self._engine) as session, session.begin():
            versions = dict(message.rows)
            for row in session.scalars(
                select(NotificationOutbox)
                .where(NotificationOutbox.id.in_(versions))
                .order_by(NotificationOutbox.departure_id)
                .with_for_update()
            ):
                if row.version != versions[row.id]:
                    continue  # Changed again while sending: leave it queued.
                if accepted:
                    session.delete(row)
                    continue
                row.attempts += 1
                row.last_error = code
                row.next_attempt_at = moment + min(
                    FIRST_WAIT * 2 ** min(row.attempts - 1, 10), LONGEST_WAIT
                )
                if refused:
                    row.failed_at = moment
            session.add(
                ApiExchange(
                    at=moment,
                    channel=self._channel,
                    request_id=uuid.uuid4().hex,
                    endpoint="sent: 1/notify-availability-update",
                    request=body,
                    response={
                        "status": status,
                        "errorCode": code,
                        "errorMessage": str(answer.get("errorMessage", ""))[:300],
                    },
                    error_code=code,
                    duration_ms=duration_ms,
                )
            )
