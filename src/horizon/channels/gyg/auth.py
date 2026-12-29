"""HTTP Basic authentication, the only scheme GetYourGuide supports."""

import base64
import binascii
import hmac
import time
from collections import deque
from collections.abc import Callable, Sequence

from horizon.channels.gyg.errors import GygError

FAILURES_PER_MINUTE = 30


class Authenticator:
    """Checks credentials.

    Many failures in a minute switch the answer to RATE_LIMIT_EXCEEDED, which is cheap and
    is not logged to the database. Correct credentials always work, so an attacker cannot
    lock GetYourGuide out.
    """

    def __init__(
        self,
        credentials: Sequence[tuple[str, str]],
        timer: Callable[[], float] = time.monotonic,
    ) -> None:
        self._accepted = [f"{name}:{password}".encode() for name, password in credentials]
        self._timer = timer
        self._failures: deque[float] = deque(maxlen=FAILURES_PER_MINUTE)

    def check(self, header: str | None) -> None:
        given = _decode(header)
        # Compare against every pair, without stopping early, to keep the timing constant.
        matches = [hmac.compare_digest(given, accepted) for accepted in self._accepted]
        if any(matches):
            return
        now = self._timer()
        limited = len(self._failures) == FAILURES_PER_MINUTE and now - self._failures[0] < 60
        if limited:
            raise GygError("RATE_LIMIT_EXCEEDED", "Too many failed authentication attempts.")
        self._failures.append(now)
        raise GygError(
            "AUTHORIZATION_FAILURE", "The provided authentication credentials are not valid."
        )


def _decode(header: str | None) -> bytes:
    scheme, _, encoded = (header or "").partition(" ")
    if scheme.lower() != "basic":
        return b""
    try:
        return base64.b64decode(encoded.strip(), validate=True)
    except (binascii.Error, ValueError):
        return b""
