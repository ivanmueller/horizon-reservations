"""Timezone handling.

Alberta has been UTC-06:00 all year since 2026. Timezone data older than IANA release
2026c puts winter departures an hour out, so the pinned `tzdata` package is always used
in place of the operating system's copy, and startup fails if it is wrong.
"""

import zoneinfo
from datetime import UTC, date, datetime, time, timedelta

zoneinfo.reset_tzpath(to=())

EDMONTON = "America/Edmonton"


class TimezoneDataError(RuntimeError):
    pass


class InvalidLocalTime(ValueError):
    """The local time is skipped or repeated by a clock change."""


def check_timezone_data() -> None:
    offset = datetime(2027, 1, 15, 12, tzinfo=zoneinfo.ZoneInfo(EDMONTON)).utcoffset()
    if offset != timedelta(hours=-6):
        raise TimezoneDataError(
            f"{EDMONTON} is {offset} in January 2027; expected -06:00. Update tzdata."
        )


def to_utc(local_date: date, local_time: time, timezone: str) -> datetime:
    zone = zoneinfo.ZoneInfo(timezone)
    local = datetime.combine(local_date, local_time, tzinfo=zone)
    if local.utcoffset() != local.replace(fold=1).utcoffset():
        raise InvalidLocalTime(f"{local_date} {local_time} is ambiguous or missing in {timezone}")
    return local.astimezone(UTC)
