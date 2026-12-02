from __future__ import annotations

from datetime import UTC, datetime, time, timedelta
from functools import lru_cache
from zoneinfo import ZoneInfo

from .market import BAR_SIZE

HORIZONS = ("1h", "1d", "5d")
EASTERN = ZoneInfo("America/New_York")


def utc(value) -> datetime:
    if isinstance(value, str):
        value = datetime.fromisoformat(value)
    if not isinstance(value, datetime) or value.utcoffset() is None:
        raise ValueError("market timestamps must include a timezone")
    return value.astimezone(UTC)


@lru_cache(maxsize=1)
def _calendar():
    from exchange_calendars import get_calendar

    return get_calendar("XNYS", start="2000-01-03", end="2045-12-31")


class SessionClock:
    def __init__(self):
        self.calendar = _calendar()

    def _session(self, value: datetime, direction: str):
        label = utc(value).astimezone(EASTERN).date().isoformat()
        return self.calendar.date_to_session(label, direction=direction)

    def _bounds(self, session) -> tuple[datetime, datetime]:
        return (
            utc(self.calendar.session_open(session).to_pydatetime()),
            utc(self.calendar.session_close(session).to_pydatetime()),
        )

    def replay_boundaries(
        self, start: datetime, end: datetime, *, close_offsets: tuple[int, ...] = (30, 15, 5)
    ) -> tuple[datetime, ...]:
        """Exchange transitions and civil-day settlements in a bounded replay window."""
        start, end = utc(start), utc(end)
        if end < start or any(offset < 0 for offset in close_offsets):
            raise ValueError("Invalid replay clock window or close offset")
        day = start.astimezone(EASTERN).date()
        last = end.astimezone(EASTERN).date()
        times = set()
        while day <= last:
            times.add(utc(datetime.combine(day, time.min, EASTERN)))
            label = day.isoformat()
            if self.calendar.is_session(label):
                opening, closing = self._bounds(label)
                times.update(
                    (
                        utc(datetime.combine(day, time(4), EASTERN)),
                        opening,
                        closing,
                        closing + timedelta(hours=4),
                    )
                )
                times.update(closing - timedelta(minutes=offset) for offset in close_offsets)
            day += timedelta(days=1)
        return tuple(sorted(at for at in times if start <= at <= end))

    def is_regular_bar(self, end: datetime) -> bool:
        label = utc(end).astimezone(EASTERN).date().isoformat()
        if not self.calendar.is_session(label):
            return False
        opening, close = self._bounds(label)
        return opening + BAR_SIZE <= end <= close and (end - opening) % BAR_SIZE == timedelta(0)

    def regular_bar_times(self, start: datetime, end: datetime) -> tuple[datetime, ...]:
        start, end = utc(start), utc(end)
        if start > end:
            return ()
        days = self.calendar.sessions_in_range(
            start.astimezone(EASTERN).date().isoformat(), end.astimezone(EASTERN).date().isoformat()
        )
        times = []
        for day in days:
            opening, closing = self._bounds(day)
            offset = max(1, -((opening - start) // BAR_SIZE))
            stamp = opening + offset * BAR_SIZE
            while stamp <= min(closing, end):
                times.append(stamp)
                stamp += BAR_SIZE
        return tuple(times)

    def previous_close(self, at: datetime) -> datetime:
        session = self._session(at, "previous")
        if session.date() == utc(at).astimezone(EASTERN).date():
            session = self.calendar.previous_session(session)
        _, close = self._bounds(session)
        return close

    def next_entry(self, at: datetime) -> datetime:
        session, anchor = self._anchor(at)
        opening, close = self._bounds(session)
        complete_intervals = (anchor - opening) // BAR_SIZE
        return min(close, opening + (complete_intervals + 1) * BAR_SIZE)

    def pre_event_bar(self, at: datetime) -> datetime:
        session = self._session(at, "previous")
        opening, close = self._bounds(session)
        if at > close:
            return close
        intervals = (at - opening - timedelta(microseconds=1)) // BAR_SIZE
        if intervals >= 1:
            return opening + intervals * BAR_SIZE
        return self.previous_close(at)

    def _anchor(self, at: datetime):
        session = self._session(at, "next")
        opening, close = self._bounds(session)
        if at >= close:
            session = self.calendar.next_session(session)
            opening, _ = self._bounds(session)
        return session, max(at, opening)

    def due_times(self, entry_at: datetime, *, completed_bar: bool = False) -> dict[str, datetime]:
        if completed_bar:
            session, anchor = self._session(entry_at, "next"), entry_at
        else:
            session, anchor = self._anchor(entry_at)
        opening, close = self._bounds(session)
        elapsed = anchor - opening
        remainder = timedelta(hours=1)
        if close - anchor >= remainder:
            hour_due = anchor + remainder
        else:
            next_open, _ = self._bounds(self.calendar.next_session(session))
            hour_due = next_open + remainder - (close - anchor)
        result = {"1h": hour_due}
        for sessions in (1, 5):
            target = self.calendar.session_offset(session, sessions)
            target_open, target_close = self._bounds(target)
            result[f"{sessions}d"] = min(target_close, target_open + max(elapsed, BAR_SIZE))
        return result
