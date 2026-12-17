"""Workspace-timezone helpers for Dealership Brain.

Every deadline is stored as epoch milliseconds (UTC). All parsing of
spoken/written local times ("today at 3:00 PM") and all rendering happens
in the workspace's own timezone, so the chat confirmation and the SLA
panel always agree. The demo workspace defaults to America/New_York.
"""
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

DEFAULT_TIMEZONE = "America/New_York"


def tz_for(name):
    """Return a ZoneInfo for `name`, falling back to the default."""
    try:
        return ZoneInfo(name) if name else ZoneInfo(DEFAULT_TIMEZONE)
    except Exception:
        return ZoneInfo(DEFAULT_TIMEZONE)


def valid_timezone(name):
    try:
        ZoneInfo(name)
        return True
    except Exception:
        return False


def now_in(tz):
    return datetime.now(tz)


def to_ms(dt):
    """Aware datetime -> epoch milliseconds (UTC)."""
    return int(dt.timestamp() * 1000)


def from_ms(ms, tz):
    return datetime.fromtimestamp(ms / 1000, tz)


def clock_label(dt):
    """'3:00 PM EST' for an aware datetime."""
    return dt.strftime("%I:%M %p").lstrip("0") + " " + dt.strftime("%Z")


def when_label(dt, now=None):
    """'today at 3:00 PM EST' / 'tomorrow at 3:00 PM EST' / 'on Sat, Dec 20 at 3:00 PM EST'.

    `dt` and `now` must share the workspace timezone.
    """
    now = now or datetime.now(dt.tzinfo)
    clock = clock_label(dt)
    if dt.date() == now.date():
        return f"today at {clock}"
    if dt.date() == (now + timedelta(days=1)).date():
        return f"tomorrow at {clock}"
    return f"on {dt.strftime('%a, %b')} {dt.day} at {clock}"


def fmt_ms(ms, tz):
    """Epoch ms -> 'Dec 18, 3:00 PM EST' in the workspace timezone."""
    dt = from_ms(ms, tz)
    return f"{dt.strftime('%b')} {dt.day}, {clock_label(dt)}"


def parse_local(value, tz):
    """Parse an HTML datetime-local value ('2026-12-20T15:00') as workspace
    local time. Returns an aware datetime or None."""
    if not value:
        return None
    try:
        naive = datetime.fromisoformat(str(value).strip())
    except ValueError:
        return None
    if naive.tzinfo is not None:
        return naive.astimezone(tz)
    return naive.replace(tzinfo=tz)


def biz_ms(tz, days_offset, hour, minute=0):
    """Epoch ms for a sane business time `days_offset` days from today in `tz`."""
    d = (datetime.now(tz) + timedelta(days=days_offset)).date()
    return to_ms(datetime(d.year, d.month, d.day, hour, minute, tzinfo=tz))


def next_saturday(tz):
    """Date of the coming Saturday in the workspace timezone."""
    today = datetime.now(tz).date()
    return today + timedelta(days=(5 - today.weekday()) % 7 or 7)
