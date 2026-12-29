"""Background work: expired holds, notifications to channels, and data retention.

Run one worker per environment. A second one waits as a standby.
"""

import logging
import threading
from collections.abc import Callable
from datetime import timedelta

import httpx
from sqlalchemy import Engine, exists, select, text
from sqlalchemy.orm import Session

from horizon.channels.gyg.notifier import Notifier
from horizon.clock import Clock, system_clock
from horizon.config import GygNotifySettings, Settings
from horizon.engine.inventory import expire_holds, runs_with_overdue_holds
from horizon.models import NotificationOutbox, Reservation
from horizon.retention import anonymise_old_bookings, delete_old_api_log

logger = logging.getLogger(__name__)

SECONDS_BETWEEN_ROUNDS = 5
ROUNDS_BETWEEN_RETENTION = 720  # hourly
_LOCK_ID = 4_867_001
# Longer than any normal wait, including the pause after "too many requests".
LATE = timedelta(minutes=30)


def worker_is_late(session: Session, now: Clock) -> bool:
    """Whether work has been due for so long that the worker must have stopped."""
    limit = now() - LATE
    holds = exists().where(Reservation.status == "held", Reservation.held_until < limit)
    messages = exists().where(
        NotificationOutbox.failed_at.is_(None), NotificationOutbox.next_attempt_at < limit
    )
    return bool(session.scalar(select(holds | messages)))


class Worker:
    def __init__(self, engine: Engine, clock: Clock, notifier: Notifier | None) -> None:
        self._engine = engine
        self._clock = clock
        self._notifier = notifier
        self._rounds = 0

    def run(self, stop: threading.Event) -> None:
        logger.info("Worker started; notifications %s", "on" if self._notifier else "off")
        while not stop.is_set():
            self.run_round()
            stop.wait(SECONDS_BETWEEN_ROUNDS)
        logger.info("Worker stopped")

    def run_round(self) -> bool:
        """Do everything that is due. Returns False if another worker is active."""
        try:
            with self._engine.connect() as connection:
                locked = connection.scalar(
                    text("SELECT pg_try_advisory_lock(:id)"), {"id": _LOCK_ID}
                )
                # End the transaction; the lock belongs to the connection.
                connection.commit()
                if not locked:
                    return False
                try:
                    self._do_round()
                finally:
                    connection.execute(text("SELECT pg_advisory_unlock(:id)"), {"id": _LOCK_ID})
                    connection.commit()
        except Exception:
            logger.exception("Worker round failed")
        return True

    def _do_round(self) -> None:
        self._attempt("expire holds", self._expire_holds)
        if self._notifier:
            self._attempt("send notifications", self._notifier.send_round)
        if self._rounds % ROUNDS_BETWEEN_RETENTION == 0:
            self._attempt("apply retention", self._apply_retention)
        self._rounds += 1

    @staticmethod
    def _attempt(name: str, job: Callable[[], object]) -> None:
        """One failing job must not stop the others."""
        try:
            job()
        except Exception:
            logger.exception("Could not %s", name)

    def _expire_holds(self) -> None:
        with Session(self._engine) as session:
            run_ids = runs_with_overdue_holds(session, self._clock)
        for run_id in run_ids:
            with Session(self._engine) as session, session.begin():
                expire_holds(session, run_id, self._clock)

    def _apply_retention(self) -> None:
        with Session(self._engine) as session, session.begin():
            deleted = delete_old_api_log(session, self._clock)
        with Session(self._engine) as session, session.begin():
            anonymised = anonymise_old_bookings(session, self._clock)
        if deleted or anonymised:
            logger.info("Deleted %d log rows, anonymised %d bookings", deleted, anonymised)


def prepare_worker(settings: Settings, engine: Engine) -> Callable[[threading.Event], None]:
    """Check the settings now, and give the function that works until told to stop."""
    notify = GygNotifySettings()
    notify.check_allowed(settings.environment)

    def work(stop: threading.Event) -> None:
        if notify.url and notify.username and notify.password:
            auth = (notify.username, notify.password.get_secret_value())
            with httpx.Client(base_url=notify.url, auth=auth, timeout=15) as client:
                Worker(engine, system_clock, Notifier(engine, client, system_clock)).run(stop)
        else:
            Worker(engine, system_clock, None).run(stop)

    return work
