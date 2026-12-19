"""Weekly queue windows evaluated against an explicit IANA time zone."""

from datetime import datetime
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


def validate_schedule(days, start, end, zone):
    if isinstance(days, bool) or not isinstance(days, int) or not 1 <= days <= 127:
        raise ValueError("Select at least one valid weekday")
    if any(isinstance(v, bool) or not isinstance(v, int) or not 0 <= v < 1440 for v in (start, end)) or start == end:
        raise ValueError("Invalid schedule hours")
    if not isinstance(zone, str) or not zone or len(zone) > 80:
        raise ValueError("Invalid time zone")
    try:
        ZoneInfo(zone)
    except (ZoneInfoNotFoundError, ValueError):
        raise ValueError("Time zone is unavailable") from None


def schedule_open(schedule, timestamp):
    if not schedule:
        return True
    try:
        local = datetime.fromtimestamp(timestamp, ZoneInfo(schedule["timezone"]))
    except (ZoneInfoNotFoundError, ValueError, OverflowError, OSError):
        return False
    minute = local.hour * 60 + local.minute
    weekday = local.weekday()
    start, end, days = schedule["start_minute"], schedule["end_minute"], schedule["weekdays"]
    if start < end:
        return bool(days & (1 << weekday)) and start <= minute < end
    if minute >= start:
        return bool(days & (1 << weekday))
    if minute < end:
        return bool(days & (1 << ((weekday - 1) % 7)))
    return False
