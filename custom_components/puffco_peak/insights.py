"""Dab insights: a log of dabs built from the Peak's own counter, and stats on it.

The Peak keeps a lifetime count of heat cycles (totalHeatCycles). Each time it
goes up, a dab happened. This module turns those steps, plus the operating
state, target temperature and profile around them, into a log with one record
per step, and computes usage stats from the log: today's dabs, the daily streak,
the hour you dab most, the most-used profile, the last dab, and the average
temperature and duration.

The log keeps the records themselves rather than running totals, so a new stat
is a new function over the records and covers everything already logged.
Record times are stored in UTC and turned into local days and hours when stats
are computed, so they stay right across daylight saving and time zone changes.

It has no Home Assistant imports, so the same code runs live, replays recorded
history, and runs in the unit tests.

Bluetooth to the Peak drops often. While it is down, dabs still happen and the
counter keeps going; the next read after a reconnect sees the jump and logs
every one of them, at the time it is seen. A lost link makes the state unknown,
so only sessions whose start and end were both seen on a live link get the
session details: preheat time, duration, temperature, profile, boosts, peak
heater temperature, battery at start and end, chamber, and whether it was on
power.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass, field, fields
from datetime import UTC, date, datetime, timedelta, tzinfo
from typing import Any

from .const import ACTIVE_STATES, PROFILE_COUNT

# operatingState value (/p/app/stat/id) for HeatCyclePreheat.
PREHEATING = 7

# The averages cover the most recent sessions that have the value.
AVERAGE_OVER = 100
# A session longer than this was not watched end to end; it gets no times, and
# its dabs count from when they're seen rather than from when it started.
MAX_SESSION = timedelta(minutes=10)
MIN_SESSION = timedelta(seconds=5)
# Below this the target is the idle placeholder (0 °C), not a heat setting.
MIN_TARGET_C = 100.0
# A target this much above the session's last one is a boost.
BOOST_STEP_C = 1.0
# battChargeSource (/p/bat/chg/src) when nothing is powering the Peak.
NOT_ON_POWER = 3
# How long records are kept. The best streak outlives them.
KEEP = timedelta(days=731)


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


@dataclass(frozen=True, slots=True)
class Dab:
    """One step of the counter: one dab, or several seen at once on a reconnect.

    seen is when the counter was seen to step; start is when the session began,
    if that was seen. The rest is set only for a session seen from start to end,
    and each only if the Peak reported it:

    - preheat_s: from the start of preheat to the start of the heat cycle
    - duration_s: the heat cycle, from the end of preheat to its end; the
      Puffco app's Avg Duration averages the same span
    - temp_c: the heat-cycle target, after any boosts
    - profile: the heat profile (0-3) it ran on
    - boosts: how many times the target was raised during it
    - peak_temp_c: the highest heater temperature reached
    - battery_start, battery_end: charge (%) as it began and ended
    - chamber: the chamber fitted (heaterType)
    - on_power: whether anything was powering the Peak during it
    """

    seen: datetime
    count: int = 1
    start: datetime | None = None
    preheat_s: float | None = None
    duration_s: float | None = None
    temp_c: float | None = None
    profile: int | None = None
    boosts: int | None = None
    peak_temp_c: float | None = None
    battery_start: float | None = None
    battery_end: float | None = None
    chamber: int | None = None
    on_power: bool | None = None

    @property
    def when(self) -> datetime:
        """When it happened, for the day and hour it counts on."""
        return self.start or self.seen

    def as_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {"seen": self.seen.astimezone(UTC).isoformat()}
        if self.count != 1:
            data["count"] = self.count
        if self.start is not None:
            data["start"] = self.start.astimezone(UTC).isoformat()
        for key in DETAILS:
            if (value := getattr(self, key)) is not None:
                data[key] = value
        return data

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> Dab:
        start = data.get("start")
        return cls(
            seen=datetime.fromisoformat(data["seen"]),
            count=int(data.get("count", 1)),
            start=datetime.fromisoformat(start) if start else None,
            **{key: data.get(key) for key in DETAILS},
        )


# The session details, stored only when set.
DETAILS = tuple(
    item.name for item in fields(Dab) if item.name not in ("seen", "count", "start")
)


@dataclass(slots=True)
class _Session:
    """What's been seen of the session in progress."""

    start: datetime
    # When preheat gave way to the heat cycle, if that was seen.
    ready: datetime | None = None
    end: datetime | None = None
    target_c: float | None = None
    profile: int | None = None
    boosts: int = 0
    peak_temp_c: float | None = None
    battery_start: float | None = None
    battery_end: float | None = None
    chamber: int | None = None
    on_power: bool | None = None
    _sources: set[int] = field(default_factory=set)

    def observe_running(self, data: Mapping[str, Any]) -> None:
        """A reading while the cycle runs."""
        # The profile, target and chamber last seen while it runs; the reading
        # taken as preheat starts can still carry the ones from before it.
        profile = data.get("selectedHeatCycle")
        if isinstance(profile, int) and 0 <= profile < PROFILE_COUNT:
            self.profile = profile
        target = _number(data.get("userHeaterTempCommand"))
        if target is not None and target >= MIN_TARGET_C:
            if self.target_c is not None and target >= self.target_c + BOOST_STEP_C:
                self.boosts += 1
            self.target_c = target
        heater = _number(data.get("userHeaterTemp"))
        if heater is not None:
            self.peak_temp_c = (
                heater if self.peak_temp_c is None else max(self.peak_temp_c, heater)
            )
        battery = _number(data.get("battSoc"))
        if battery is not None:
            if self.battery_start is None:
                self.battery_start = battery
            self.battery_end = battery
        chamber = data.get("heaterType")
        if isinstance(chamber, int):
            self.chamber = chamber
        source = data.get("battChargeSource")
        if isinstance(source, int):
            self._sources.add(source)
            self.on_power = bool(self._sources - {NOT_ON_POWER})

    def details(self) -> dict[str, Any]:
        """The session details for its record, once its end was seen."""
        assert self.end is not None
        preheat = duration = None
        if (
            self.ready is not None
            and MIN_SESSION <= self.end - self.start <= MAX_SESSION
        ):
            preheat = _seconds(self.ready - self.start)
            duration = _seconds(self.end - self.ready)
        return {
            "preheat_s": preheat,
            "duration_s": duration,
            "temp_c": self.target_c,
            "profile": self.profile,
            "boosts": self.boosts if self.target_c is not None else None,
            "peak_temp_c": _round(self.peak_temp_c),
            "battery_start": _round(self.battery_start),
            "battery_end": _round(self.battery_end),
            "chamber": self.chamber,
            "on_power": self.on_power,
        }


def _round(value: float | None) -> float | None:
    return round(value, 1) if value is not None else None


def _seconds(span: timedelta) -> float:
    return round(span.total_seconds(), 1)


@dataclass(frozen=True, slots=True)
class Stats:
    """The stats on a log, as of one moment."""

    dabs_today: int
    streak: int
    best_streak: int
    dabs_by_hour: list[int]
    profile_counts: list[int]
    last_dab: datetime | None
    average_temp_c: float | None
    average_duration_s: float | None

    @property
    def top_hour(self) -> int | None:
        """The hour of the day (0-23) with the most dabs; earliest on a tie."""
        if not any(self.dabs_by_hour):
            return None
        return self.dabs_by_hour.index(max(self.dabs_by_hour))

    @property
    def top_profile(self) -> int | None:
        """The heat profile (0-3) most sessions ran on; earliest on a tie."""
        if not any(self.profile_counts):
            return None
        return self.profile_counts.index(max(self.profile_counts))


def streak_ending(days: set[date], today: date) -> int:
    """Consecutive days with a dab, ending today or yesterday.

    A streak isn't broken until a whole day passes without a dab, so it still
    counts yesterday's run before today's first dab.
    """
    day = today if today in days else today - timedelta(days=1)
    length = 0
    while day in days:
        length += 1
        day -= timedelta(days=1)
    return length


def longest_streak(days: Iterable[date]) -> int:
    """The longest run of consecutive days."""
    best = run = 0
    previous: date | None = None
    for day in sorted(days):
        follows = previous is not None and day - previous == timedelta(days=1)
        run = run + 1 if follows else 1
        best = max(best, run)
        previous = day
    return best


def _recent_average(values: Iterable[float | None]) -> float | None:
    kept = [value for value in values if value is not None][-AVERAGE_OVER:]
    return sum(kept) / len(kept) if kept else None


class DabLog:
    """The dab log, kept as plain data so it can be stored."""

    def __init__(self, data: Mapping[str, Any] | None = None) -> None:
        data = data or {}
        self.last_count: int | None = data.get("last_count")
        self.dabs: list[Dab] = [Dab.from_dict(item) for item in data.get("dabs") or []]
        # The best streak among records already dropped for age.
        self.best_streak: int = int(data.get("best_streak") or 0)
        # The session in progress; not stored, a restart mid-session drops it.
        self._state: int | None = None
        self._session: _Session | None = None

    def as_dict(self) -> dict[str, Any]:
        """Everything worth keeping across restarts."""
        return {
            "last_count": self.last_count,
            "best_streak": self.best_streak,
            "dabs": [dab.as_dict() for dab in self.dabs],
        }

    @property
    def total(self) -> int:
        """Dabs in the log."""
        return sum(dab.count for dab in self.dabs)

    # -- recording -----------------------------------------------------------
    def link_lost(self) -> None:
        """The link dropped: what the Peak did until the next reading is unknown."""
        self._state = None

    def observe(self, data: Mapping[str, Any], now: datetime) -> bool:
        """Take one reading of the device; True if a dab was logged.

        now must carry its time zone.
        """
        state = data.get("operatingState")
        if isinstance(state, int):
            self._observe_state(state, now)
        if self._state in ACTIVE_STATES and self._session is not None:
            self._session.observe_running(data)
        # The Peak reports its counter as a float32 (308.0, not 308).
        count = _number(data.get("totalHeatCycles"))
        if count is None:
            return False
        return self._observe_count(round(count), now)

    def _observe_state(self, state: int, now: datetime) -> None:
        # A transition counts only when the state before it is known, so one
        # first seen after the link came back isn't timed at the reconnect.
        was_active = self._state in ACTIVE_STATES
        if state == PREHEATING and self._state not in (None, PREHEATING):
            self._session = _Session(start=now)
        elif (
            self._state == PREHEATING
            and state != PREHEATING
            and state in ACTIVE_STATES
            and self._session is not None
        ):
            # Preheat is done and the heat cycle has begun.
            self._session.ready = now
        elif was_active and state not in ACTIVE_STATES and self._session is not None:
            if self._state == PREHEATING:
                # Canceled before it heated: the Peak doesn't count that as a
                # heat cycle, so no dab comes of it.
                self._session = None
            else:
                self._session.end = now
        self._state = state

    def _observe_count(self, count: int, now: datetime) -> bool:
        if self.last_count is None or count < self.last_count:
            # First reading, or a counter that went backward (a reset or a
            # different Peak): start counting from here.
            self.last_count = count
            return False
        new = count - self.last_count
        self.last_count = count
        if new <= 0:
            return False

        session, self._session = self._session, None
        if session is None or now - session.start > MAX_SESSION:
            # Not this step's session, or not one watched to its end.
            self.add(Dab(seen=now, count=new))
            return True
        details = session.details() if session.end is not None else {}
        self.add(Dab(seen=now, count=new, start=session.start, **details))
        return True

    def keep_older_than(self, rebuilt: DabLog) -> DabLog:
        """rebuilt, plus any of this log's records from before rebuilt's first.

        A rebuild from history only reaches back as far as the recorder keeps
        it, so records logged earlier than that are kept rather than lost.
        """
        first = rebuilt.dabs[0].seen if rebuilt.dabs else None
        older = [dab for dab in self.dabs if first is None or dab.seen < first]
        rebuilt.dabs = older + rebuilt.dabs
        rebuilt.best_streak = max(rebuilt.best_streak, self.best_streak)
        return rebuilt

    def add(self, dab: Dab) -> None:
        """Log a dab, and drop records older than KEEP."""
        self.dabs.append(dab)
        oldest = dab.seen - KEEP
        if self.dabs[0].seen >= oldest:
            return
        # Keep the best streak before its days go.
        zone = dab.seen.tzinfo
        days = {item.when.astimezone(zone).date() for item in self.dabs}
        self.best_streak = max(self.best_streak, longest_streak(days))
        while self.dabs and self.dabs[0].seen < oldest:
            self.dabs.pop(0)

    # -- stats ---------------------------------------------------------------
    def stats(self, now: datetime) -> Stats:
        """The stats as of now, in now's time zone."""
        zone = now.tzinfo
        today = now.date()
        days: dict[date, int] = {}
        hours = [0] * 24
        profiles = [0] * PROFILE_COUNT
        for dab in self.dabs:
            when = dab.when.astimezone(zone)
            days[when.date()] = days.get(when.date(), 0) + dab.count
            hours[when.hour] += dab.count
            if dab.profile is not None:
                profiles[dab.profile] += 1
        return Stats(
            dabs_today=days.get(today, 0),
            streak=streak_ending(set(days), today),
            best_streak=max(self.best_streak, longest_streak(days)),
            dabs_by_hour=hours,
            profile_counts=profiles,
            last_dab=self.dabs[-1].seen.astimezone(zone) if self.dabs else None,
            average_temp_c=_recent_average(dab.temp_c for dab in self.dabs),
            average_duration_s=_recent_average(dab.duration_s for dab in self.dabs),
        )


def history_windows(
    start: datetime, end: datetime, size: timedelta
) -> Iterator[tuple[datetime, datetime]]:
    """Split start to end into windows of at most size, oldest first.

    The recorder's history query leaves out both ends of its window, so each
    window starts a moment before the last one ended; Replay skips the
    overlap.
    """
    while start < end:
        stop = min(start + size, end)
        yield start, stop
        if stop >= end:
            return
        start = stop - timedelta(microseconds=1)


class Replay:
    """Builds a log from recorded readings, a batch at a time, oldest first.

    Each reading is (UTC timestamp, poll field, recorded state). convert turns
    a recorded state back into the value the Peak reported, or None if it was
    unavailable. An unavailable operating state means the link was lost.
    Batches may overlap at their edges; a reading already replayed is skipped.
    """

    def __init__(self, convert: Callable[[str, str], Any], zone: tzinfo) -> None:
        self.log = DabLog()
        self._convert = convert
        self._zone = zone
        self._reading: dict[str, Any] = {}
        self._last_seen: dict[str, float] = {}

    def feed(self, readings: Iterable[tuple[float, str, str]]) -> None:
        """Replay one batch of readings, in any order."""
        for timestamp, name, state in sorted(readings, key=lambda reading: reading[0]):
            if timestamp <= self._last_seen.get(name, float("-inf")):
                continue
            self._last_seen[name] = timestamp
            value = self._convert(name, state)
            if value is None:
                self._reading.pop(name, None)
                if name == "operatingState":
                    self.log.link_lost()
            else:
                self._reading[name] = value
            self.log.observe(
                self._reading, datetime.fromtimestamp(timestamp, tz=self._zone)
            )
