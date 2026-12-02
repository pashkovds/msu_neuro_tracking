"""Local calendar time for recording names; capture timestamps stay UTC."""

import os
import re
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

DEFAULT_RECORDING_TIMEZONE = "+03:00"  # Moscow local time


def recording_timezone():
    """An explicit zone, independent of a Docker container's system zone.

    Fixed offsets work without a timezone database on native Windows. Other
    deployments may use an IANA zone if system zone data or tzdata is installed.
    """
    name = os.environ.get("RECORDING_TIMEZONE", "").strip() or DEFAULT_RECORDING_TIMEZONE
    if name.upper() in ("UTC", "Z"):
        return timezone.utc
    match = re.fullmatch(r"([+-])(\d{2}):(\d{2})", name)
    if match:
        sign, hours, minutes = match.groups()
        if int(hours) >= 24 or int(minutes) >= 60:
            raise ValueError(f"invalid RECORDING_TIMEZONE offset: {name!r}")
        offset = timedelta(hours=int(hours), minutes=int(minutes))
        return timezone(offset if sign == "+" else -offset)
    try:
        return ZoneInfo(name)
    except ZoneInfoNotFoundError as exc:
        raise ValueError(f"unknown RECORDING_TIMEZONE {name!r}; use an offset "
                         "such as +03:00, or install tzdata for IANA zones") from exc


def recording_datetime(when=None):
    """Convert an instant to recording local time; naive inputs are local."""
    zone = recording_timezone()
    if when is None:
        return datetime.now(zone)
    if when.tzinfo is None:
        return when.replace(tzinfo=zone)
    return when.astimezone(zone)
