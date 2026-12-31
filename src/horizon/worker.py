"""Background work: expired holds, notifications to channels, and data retention.

Run one worker per environment. A second one waits as a standby.
"""

import logging
import threading
from collections.abc import Callable
from datetime import timedelta

import httpx
from sqlalchemy import Connection, Engine, exists, select, text
from sqlalchemy.exc import DBAPIError, SQLAlchemyError
from sqlalchemy.orm import Session

from horizon.channels.gyg.notifier import Notifier
from horizon.clock import Clock, system_clock
from horizon.config import GygNotifySettings, Settings
from horizon.engine.inventory import expire_holds, runs_with_overdue_holds
from horizon.models import Channel, NotificationOutbox, Reservation
from horizon.retention import anonymise_old_bookings, delete_old_api_log

logger = logging.getLogger(__name__)

SECONDS_BETWEEN_ROUNDS = 5
ROUNDS_BETWEEN_RETENTION = 720  # hourly
_LOCK_ID = 4_867_001
# Longer than any normal wait, including the pause after "too many requests".
LATE = timedelta(minutes=30)


def worker_problem(session: Session, now: Clock) -> str | None:
    """What is wrong with the background work, if anything."""
    active = text(
        "SELECT EXISTS (SELECT 1 FROM pg_locks WHERE locktype = 'advisory' AND granted"
        " AND classid = 0 AND objid = :id AND objsubid = 1"
        " AND database = (SELECT oid FROM pg_database WHERE datname = current_database()))"
    )
    if not session.scalar(active, {"id": _LOCK_ID}):
        return "stopped"
    limit = now() - LATE
    waiting = (
        select(NotificationOutbox)
        .join(Channel)
        .where(Channel.notify_availability)
        .with_only_columns(NotificationOutbox.id)
    )
    if session.scalar(
        select(
            exists().where(Reservation.status == "held", Reservation.held_until < limit)
            | waiting.where(
                NotificationOutbox.failed_at.is_(None), NotificationOutbox.next_attempt_at < limit
            ).exists()
        )
    ):
        return "late"
    if session.scalar(select(waiting.where(NotificationOutbox.failed_at.isnot(None)).exists())):
        return "notifications refused"
    return None


class Worker:
    """Holds a database lock for as long as it runs, so that only one is ever active.

    If its connection breaks, the database releases the lock and a standby takes over.
    """

    def __init__(self, engine: Engine, clock: Clock, notifier: Notifier | None) -> None:
        self._engine = engine
        self._clock = clock
        self._notifier = notifier
        self._rounds = 0
        self._lock: Connection | None = None

    def run(self, stop: threading.Event) -> None:
        logger.info("Worker started; notifications %s", "on" if self._notifier else "off")
        try:
            while not stop.is_set():
                self.run_round()
                stop.wait(SECONDS_BETWEEN_ROUNDS)
        finally:
            self.close()
        logger.info("Worker stopped")

    def run_round(self) -> bool:
        """Do everything that is due. Returns False if another worker is active."""
        try:
            if not self._is_active():
                return False
            self._do_round()
        except Exception:
            logger.exception("Worker round failed")
            self.close()
        return True

    def close(self) -> None:
        """Let another worker take over."""
        if self._lock is not None:
            try:
                self._lock.execute(text("SELECT pg_advisory_unlock(:id)"), {"id": _LOCK_ID})
            except SQLAlchemyError:
                pass  # The connection is gone, and the lock with it.
            # Really close it: back in the pool, the connection would keep the lock.
            self._lock.invalidate()
            self._lock.close()
            self._lock = None

    def _is_active(self) -> bool:
        if self._lock is not None:
            try:
                self._lock.execute(text("SELECT 1"))
                self._lock.commit()
                return True
            except DBAPIError:
                logger.warning("Worker lost its database connection")
                self.close()
        connection = self._engine.connect()
        try:
            if connection.scalar(text("SELECT pg_try_advisory_lock(:id)"), {"id": _LOCK_ID}):
                # End the transaction; the lock belongs to the connection.
                connection.commit()
                self._lock = connection
                return True
        finally:
            if self._lock is None:
                connection.close()
        return False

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
