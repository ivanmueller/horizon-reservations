"""Who may use the staff page: passwords, logins and roles."""

import hashlib
import hmac
import re
import secrets
import threading
import time
from collections import defaultdict, deque
from collections.abc import Callable
from datetime import timedelta

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from horizon import audit
from horizon.audit import Actor
from horizon.clock import Clock
from horizon.engine.errors import InvalidRequest
from horizon.models import StaffSession, StaffUser

OWNER = "owner"  # Its password comes from the server's settings, so it can always be reset.
ROLES = ("manager", "viewer")
LOGIN_LASTS = timedelta(hours=12)
MIN_PASSWORD = 12
_NAME = re.compile(r"[a-z][a-z0-9.-]{1,29}")
_COST = {"n": 2**14, "r": 8, "p": 5, "maxmem": 64 * 1024 * 1024}
# Each check needs 16 MB, so many at once would exhaust a small server.
_one_at_a_time = threading.Lock()


def _scrypt(password: str, salt: bytes) -> bytes:
    with _one_at_a_time:
        return hashlib.scrypt(password.encode(), salt=salt, **_COST)


def hash_password(password: str) -> str:
    if not MIN_PASSWORD <= len(password) <= 200:
        raise InvalidRequest(f"A password needs at least {MIN_PASSWORD} characters.")
    salt = secrets.token_bytes(16)
    return f"scrypt${salt.hex()}${_scrypt(password, salt).hex()}"


def password_matches(password: str, stored: str) -> bool:
    _, salt, expected = stored.split("$")
    return hmac.compare_digest(_scrypt(password[:200], bytes.fromhex(salt)).hex(), expected)


# Checked when the name is unknown, so that the answer takes equally long.
_NOBODY = f"scrypt${'00' * 16}${'00' * 64}"


class LoginLimiter:
    """At most 10 failures per name, and 60 in total, in 10 minutes."""

    def __init__(self, timer: Callable[[], float] = time.monotonic) -> None:
        self._timer = timer
        self._lock = threading.Lock()
        self._failures: defaultdict[str, deque[float]] = defaultdict(deque)

    def _recent(self, key: str) -> int:
        times = self._failures[key]
        while times and self._timer() - times[0] > 600:
            times.popleft()
        if not times:
            del self._failures[key]
        return len(times)

    def allows(self, name: str) -> bool:
        with self._lock:
            return self._recent(f"name:{name}") < 10 and self._recent("total") < 60

    def failed(self, name: str) -> None:
        with self._lock:
            self._failures[f"name:{name}"].append(self._timer())
            self._failures["total"].append(self._timer())


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def log_in(session: Session, name: str, password: str, now: Clock) -> str | None:
    """Return a token for the browser, or None if the name or password is wrong."""
    user = session.scalar(select(StaffUser).where(StaffUser.name == name, StaffUser.active))
    if not password_matches(password, user.password_hash if user else _NOBODY) or user is None:
        return None
    session.execute(delete(StaffSession).where(StaffSession.expires_at <= now()))
    token = secrets.token_urlsafe(32)
    session.add(
        StaffSession(token_hash=_token_hash(token), user_id=user.id, expires_at=now() + LOGIN_LASTS)
    )
    return token


def who_is(session: Session, token: str, now: Clock) -> StaffUser | None:
    return session.scalar(
        select(StaffUser)
        .join(StaffSession)
        .where(
            StaffSession.token_hash == _token_hash(token),
            StaffSession.expires_at > now(),
            StaffUser.active,
        )
    )


def log_out(session: Session, token: str) -> None:
    session.execute(delete(StaffSession).where(StaffSession.token_hash == _token_hash(token)))


def _record(session: Session, user: StaffUser, action: str, actor: Actor, now: Clock) -> None:
    audit.record(
        session,
        at=now(),
        actor=actor,
        action=f"staff.{action}",
        entity_type="staff_user",
        entity_id=user.id,
        after={"name": user.name, "role": user.role, "active": user.active},
    )


def add_user(session: Session, name: str, role: str, actor: Actor, now: Clock) -> str:
    """Add a person and return their first password."""
    name = name.strip().lower()
    if not _NAME.fullmatch(name):
        raise InvalidRequest("Use 2 to 30 letters, digits, dots or dashes for the name.")
    if role not in ROLES:
        raise InvalidRequest("Choose what this person may do.")
    if session.scalar(select(StaffUser.id).where(StaffUser.name == name)):
        raise InvalidRequest(f"There is already someone called {name}.")
    password = secrets.token_urlsafe(12)
    user = StaffUser(name=name, role=role, password_hash=hash_password(password), active=True)
    session.add(user)
    session.flush()
    _record(session, user, "added", actor, now)
    return password


def _other_user(session: Session, user_id: int, actor: Actor) -> StaffUser:
    user = session.get(StaffUser, user_id, with_for_update=True)
    if user is None:
        raise InvalidRequest("There is no such person.")
    if user.name == OWNER:
        raise InvalidRequest("The owner account is managed in the server's settings.")
    if actor.name == f"staff:{user.name}":
        raise InvalidRequest("Ask another manager to change your own account.")
    return user


def _end_logins(session: Session, user: StaffUser) -> None:
    session.execute(delete(StaffSession).where(StaffSession.user_id == user.id))


def reset_password(session: Session, user_id: int, actor: Actor, now: Clock) -> tuple[str, str]:
    """Return the person's name and new password."""
    user = _other_user(session, user_id, actor)
    password = secrets.token_urlsafe(12)
    user.password_hash = hash_password(password)
    _end_logins(session, user)
    _record(session, user, "password_reset", actor, now)
    return user.name, password


def set_access(
    session: Session, user_id: int, *, role: str, active: bool, actor: Actor, now: Clock
) -> None:
    if role not in ROLES:
        raise InvalidRequest("Choose what this person may do.")
    user = _other_user(session, user_id, actor)
    user.role, user.active = role, active
    if not active:
        _end_logins(session, user)
    _record(session, user, "access_changed", actor, now)


def change_password(session: Session, name: str, old: str, new: str, now: Clock) -> None:
    user = session.scalars(select(StaffUser).where(StaffUser.name == name).with_for_update()).one()
    if user.name == OWNER:
        raise InvalidRequest("The owner's password is changed in the server's settings.")
    if not password_matches(old, user.password_hash):
        raise InvalidRequest("Your current password is not correct.")
    user.password_hash = hash_password(new)
    _end_logins(session, user)
    _record(session, user, "password_changed", Actor(f"staff:{name}"), now)


def set_owner_password(session: Session, password: str, actor: Actor, now: Clock) -> bool:
    """Create the owner's account, or give it a new password. Returns whether it changed."""
    user = session.scalar(select(StaffUser).where(StaffUser.name == OWNER))
    if user and password_matches(password, user.password_hash):
        return False
    if user is None:
        user = StaffUser(name=OWNER, role="manager", active=True, password_hash="")
        session.add(user)
    user.password_hash = hash_password(password)
    session.flush()
    _end_logins(session, user)
    _record(session, user, "owner_password_set", actor, now)
    return True
