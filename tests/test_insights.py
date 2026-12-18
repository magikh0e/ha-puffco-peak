from datetime import UTC, date, datetime, timedelta
from itertools import pairwise
from zoneinfo import ZoneInfo

import pytest
from puffco_peak.insights import (
    AVERAGE_OVER,
    DETAILS,
    KEEP,
    Dab,
    DabLog,
    Replay,
    history_windows,
)

IDLE = 5
PREHEAT = 7
READY = 8
DAY = date(2026, 12, 15)
LA = ZoneInfo("America/Los_Angeles")


def at(hour, minute=0, second=0, day=DAY, zone=LA):
    return datetime(day.year, day.month, day.day, hour, minute, second, tzinfo=zone)


def started(count=100, day=DAY):
    log = DabLog()
    log.observe({"operatingState": IDLE, "totalHeatCycles": count}, at(0, 0, 1, day))
    return log


def session(
    log, start, count, *, target=285.0, ready_for=40, preheat_for=28, profile=3
):
    """One dab watched end to end, the way the Peak reports it."""
    log.observe(
        {
            "operatingState": PREHEAT,
            "userHeaterTempCommand": 0.0,
            "selectedHeatCycle": profile,
        },
        start,
    )
    log.observe(
        {"operatingState": PREHEAT, "userHeaterTempCommand": target},
        start + timedelta(seconds=4),
    )
    ready = start + timedelta(seconds=preheat_for)
    log.observe({"operatingState": READY, "userHeaterTempCommand": target}, ready)
    end = ready + timedelta(seconds=ready_for)
    log.observe({"operatingState": IDLE, "userHeaterTempCommand": 0.0}, end)
    return log.observe(
        {
            "operatingState": IDLE,
            "userHeaterTempCommand": 0.0,
            "totalHeatCycles": count,
        },
        end + timedelta(seconds=4),
    )


def preheats(log):
    return [dab.preheat_s for dab in log.dabs if dab.preheat_s is not None]


def durations(log):
    return [dab.duration_s for dab in log.dabs if dab.duration_s is not None]


def temps(log):
    return [dab.temp_c for dab in log.dabs if dab.temp_c is not None]


def end_of(day=DAY):
    return at(23, 59, 59, day)


# -- recording -------------------------------------------------------------
def test_the_first_reading_only_sets_where_counting_starts():
    log = DabLog()
    assert not log.observe({"totalHeatCycles": 305}, at(9))
    assert log.last_count == 305
    assert log.dabs == []
    assert log.stats(end_of()).dabs_today == 0


def test_a_watched_session_logs_one_dab_with_its_times_temperature_and_profile():
    log = started(100)
    assert session(log, at(18, 51, 30), 101)
    [dab] = log.dabs
    assert dab.count == 1
    assert dab.start == at(18, 51, 30)
    assert dab.seen == at(18, 52, 42)
    # 28 s of preheat, then the 40 s heat cycle.
    assert (dab.preheat_s, dab.duration_s) == (28.0, 40.0)
    assert dab.temp_c == 285.0
    assert dab.profile == 3


def test_the_counter_as_the_peak_sends_it_a_float32():
    log = DabLog()
    log.observe({"operatingState": IDLE, "totalHeatCycles": 307.0}, at(14, 55))
    assert log.last_count == 307
    assert isinstance(log.last_count, int)
    log.observe(
        {"operatingState": PREHEAT, "userHeaterTempCommand": 285.0}, at(14, 57, 40)
    )
    log.observe({"operatingState": READY}, at(14, 58, 6))
    log.observe({"operatingState": IDLE, "userHeaterTempCommand": 0.0}, at(14, 58, 46))
    assert log.observe({"totalHeatCycles": 308.0}, at(14, 58, 51))
    assert log.last_count == 308
    assert (preheats(log), durations(log)) == ([26.0], [40.0])


def test_the_idle_placeholder_target_is_not_a_dab_temperature():
    log = started(100)
    log.observe({"operatingState": PREHEAT, "userHeaterTempCommand": 0.0}, at(9))
    log.observe({"operatingState": READY, "userHeaterTempCommand": 0.0}, at(9, 0, 20))
    log.observe({"operatingState": IDLE, "userHeaterTempCommand": 0.0}, at(9, 1))
    log.observe({"totalHeatCycles": 101}, at(9, 1, 4))
    assert temps(log) == []
    # Still a watched session, timed as usual.
    assert durations(log) == [40.0]


def test_a_boost_counts_at_the_raised_target():
    log = started(100)
    log.observe({"operatingState": PREHEAT, "userHeaterTempCommand": 285.0}, at(9))
    log.observe({"operatingState": READY, "userHeaterTempCommand": 295.0}, at(9, 0, 50))
    log.observe({"operatingState": IDLE, "userHeaterTempCommand": 0.0}, at(9, 1, 30))
    log.observe({"totalHeatCycles": 101}, at(9, 1, 34))
    assert temps(log) == [295.0]


def test_a_session_counts_for_the_profile_seen_last_while_it_ran():
    log = started(100)
    # The reading as preheat starts still carries the profile from before.
    log.observe({"operatingState": PREHEAT, "selectedHeatCycle": 0}, at(9))
    log.observe({"operatingState": READY, "selectedHeatCycle": 2}, at(9, 0, 30))
    log.observe({"operatingState": IDLE, "totalHeatCycles": 101}, at(9, 1, 10))
    assert [dab.profile for dab in log.dabs] == [2]


def test_dabs_missed_while_disconnected_are_logged_when_it_reconnects():
    log = started(100)
    log.link_lost()
    # The next read sees the counter three ahead.
    assert log.observe({"operatingState": IDLE, "totalHeatCycles": 103}, at(21, 5))
    [dab] = log.dabs
    assert dab.count == 3
    assert dab.when == at(21, 5)
    assert dab.start is None
    assert (dab.duration_s, dab.temp_c, dab.profile) == (None, None, None)
    stats = log.stats(end_of())
    assert stats.dabs_today == 3
    assert stats.dabs_by_hour[21] == 3


def test_a_session_cut_off_by_a_dropout_adds_nothing_to_the_averages():
    log = started(100)
    log.observe(
        {
            "operatingState": PREHEAT,
            "userHeaterTempCommand": 285.0,
            "selectedHeatCycle": 3,
        },
        at(21),
    )
    log.observe({"operatingState": READY}, at(21, 0, 28))
    # The link drops mid-cycle; the first read after it comes back, minutes
    # later, finds it idle and the counter stepped. The end was never seen.
    log.link_lost()
    assert log.observe({"operatingState": IDLE, "totalHeatCycles": 101}, at(21, 4))
    [dab] = log.dabs
    assert dab.when == at(21)
    assert (dab.duration_s, dab.temp_c, dab.profile) == (None, None, None)


def test_a_short_drop_mid_session_keeps_it_when_both_ends_were_seen():
    log = started(100)
    log.observe(
        {
            "operatingState": PREHEAT,
            "userHeaterTempCommand": 285.0,
            "selectedHeatCycle": 3,
        },
        at(21),
    )
    log.observe({"operatingState": READY}, at(21, 0, 28))
    log.link_lost()
    # Back while it's still running, so leaving the cycle is seen live.
    log.observe(
        {"operatingState": READY, "userHeaterTempCommand": 285.0}, at(21, 0, 50)
    )
    log.observe({"operatingState": IDLE}, at(21, 1, 8))
    assert log.observe({"totalHeatCycles": 101}, at(21, 1, 12))
    [dab] = log.dabs
    assert (dab.preheat_s, dab.duration_s) == (28.0, 40.0)
    assert (dab.temp_c, dab.profile) == (285.0, 3)


def test_a_drop_as_the_heat_cycle_starts_leaves_its_times_unknown():
    log = started(100)
    log.observe(
        {
            "operatingState": PREHEAT,
            "userHeaterTempCommand": 285.0,
            "selectedHeatCycle": 3,
        },
        at(21),
    )
    log.link_lost()
    # Back once the heat cycle is running: when preheat ended is unknown.
    log.observe(
        {"operatingState": READY, "userHeaterTempCommand": 285.0}, at(21, 0, 30)
    )
    log.observe({"operatingState": IDLE}, at(21, 1, 8))
    assert log.observe({"totalHeatCycles": 101}, at(21, 1, 12))
    [dab] = log.dabs
    assert dab.start == at(21)
    assert (dab.preheat_s, dab.duration_s) == (None, None)
    assert (dab.temp_c, dab.profile) == (285.0, 3)


def test_a_cycle_canceled_during_preheat_is_not_a_dab():
    log = started(100)
    log.observe({"operatingState": PREHEAT, "userHeaterTempCommand": 285.0}, at(9))
    # Held the button: back to idle before it heated, and the counter stays.
    assert not log.observe(
        {"operatingState": IDLE, "totalHeatCycles": 100}, at(9, 0, 15)
    )
    session(log, at(9, 5), 101)
    [dab] = log.dabs
    assert dab.start == at(9, 5)
    assert (dab.preheat_s, dab.duration_s) == (28.0, 40.0)
    assert log.stats(end_of()).dabs_today == 1


def test_a_dab_hidden_by_a_dropout_takes_nothing_from_a_canceled_one():
    log = started(100)
    log.observe(
        {
            "operatingState": PREHEAT,
            "userHeaterTempCommand": 285.0,
            "selectedHeatCycle": 3,
        },
        at(9),
    )
    log.observe({"operatingState": IDLE}, at(9, 0, 15))
    # The next dab happens while the link is down.
    log.link_lost()
    assert log.observe({"operatingState": IDLE, "totalHeatCycles": 101}, at(9, 6))
    [dab] = log.dabs
    assert dab.start is None
    assert dab.when == at(9, 6)
    assert (dab.temp_c, dab.profile) == (None, None)


def test_a_cycle_cut_short_after_preheat_is_a_dab_with_its_shorter_duration():
    log = started(100)
    assert session(log, at(9), 101, ready_for=25)
    [dab] = log.dabs
    assert (dab.preheat_s, dab.duration_s) == (28.0, 25.0)


def test_a_preheat_first_seen_after_a_reconnect_is_not_timed():
    log = started(100)
    log.link_lost()
    # Reconnected mid-preheat: when it began is unknown.
    log.observe(
        {"operatingState": PREHEAT, "userHeaterTempCommand": 285.0}, at(21, 0, 20)
    )
    log.observe({"operatingState": READY}, at(21, 0, 28))
    log.observe({"operatingState": IDLE}, at(21, 1, 8))
    assert log.observe({"totalHeatCycles": 101}, at(21, 1, 12))
    [dab] = log.dabs
    assert dab.start is None
    assert dab.duration_s is None


def test_a_session_started_too_long_ago_counts_when_it_is_seen():
    log = started(100)
    log.observe({"operatingState": PREHEAT, "userHeaterTempCommand": 285.0}, at(9))
    log.observe({"operatingState": IDLE}, at(9, 1))
    # The counter only steps an hour later.
    log.observe({"totalHeatCycles": 101}, at(10))
    [dab] = log.dabs
    assert dab.when == at(10)
    assert dab.duration_s is None


def test_a_counter_that_goes_backward_starts_counting_again():
    log = started(305)
    assert not log.observe({"totalHeatCycles": 3}, at(9))
    assert log.last_count == 3
    assert log.observe({"totalHeatCycles": 4}, at(9, 5))
    assert log.total == 1


# -- stats -----------------------------------------------------------------
def test_a_dab_that_ends_after_midnight_belongs_to_the_day_it_started():
    log = started(100)
    session(log, at(23, 59, 30), 101)
    assert log.stats(end_of()).dabs_today == 1
    assert log.stats(end_of(DAY + timedelta(days=1))).dabs_today == 0
    assert log.stats(end_of()).dabs_by_hour[23] == 1


def test_the_streak_runs_until_a_whole_day_passes_without_a_dab():
    log = started(100, DAY - timedelta(days=3))
    count = 100
    for offset in (3, 2, 1):
        count += 1
        session(log, at(18, day=DAY - timedelta(days=offset)), count)
    # No dab yet today: yesterday's run still stands.
    assert log.stats(at(9)).streak == 3
    count += 1
    session(log, at(18), count)
    assert log.stats(end_of()).streak == 4
    # A day with no dab breaks it.
    later = log.stats(end_of(DAY + timedelta(days=2)))
    assert later.streak == 0
    assert later.best_streak == 4


def test_the_best_streak_outlives_a_broken_one():
    log = started(100, DAY - timedelta(days=10))
    session(log, at(18, day=DAY - timedelta(days=10)), 101)
    session(log, at(18, day=DAY - timedelta(days=9)), 102)
    session(log, at(18), 103)
    stats = log.stats(end_of())
    assert stats.streak == 1
    assert stats.best_streak == 2


def test_the_top_hour_is_the_busiest_and_the_earliest_on_a_tie():
    log = started(100)
    assert log.stats(end_of()).top_hour is None
    session(log, at(7), 101)
    session(log, at(18), 102)
    assert log.stats(end_of()).top_hour == 7
    session(log, at(18, 30), 103)
    assert log.stats(end_of()).top_hour == 18


def test_each_watched_session_counts_once_for_its_profile():
    log = started(100)
    assert log.stats(end_of()).top_profile is None
    session(log, at(9), 101, profile=1)
    session(log, at(10), 102, profile=3)
    session(log, at(11), 103, profile=3)
    # Missed while disconnected: no profile is known for these.
    log.link_lost()
    log.observe({"totalHeatCycles": 106}, at(12))
    stats = log.stats(end_of())
    assert stats.profile_counts == [0, 1, 0, 2]
    assert stats.top_profile == 3


def test_the_last_dab_is_when_the_counter_was_seen_to_step():
    log = started(100)
    assert log.stats(end_of()).last_dab is None
    session(log, at(18, 51, 30), 101)
    assert log.stats(end_of()).last_dab == at(18, 52, 42)
    log.link_lost()
    log.observe({"totalHeatCycles": 103}, at(21))
    assert log.stats(end_of()).last_dab == at(21)


def test_the_averages_cover_only_the_most_recent_sessions():
    log = started(0)
    for n in range(1, AVERAGE_OVER + 11):
        session(log, at(12) + timedelta(minutes=5 * n), n, target=200.0 + n)
    stats = log.stats(at(23))
    first_kept = 200.0 + 11
    last = 200.0 + AVERAGE_OVER + 10
    assert stats.average_temp_c == pytest.approx((first_kept + last) / 2)
    assert stats.average_duration_s == pytest.approx(40.0)


def test_dabs_seen_on_a_reconnect_dont_dilute_the_averages():
    log = started(100)
    session(log, at(9), 101, ready_for=40)
    log.link_lost()
    log.observe({"operatingState": IDLE, "totalHeatCycles": 105}, at(12))
    stats = log.stats(end_of())
    assert stats.dabs_today == 5
    assert stats.average_duration_s == pytest.approx(40.0)
    assert stats.average_temp_c == pytest.approx(285.0)


# -- time zones and storage ------------------------------------------------
def test_the_log_survives_being_stored_and_loaded():
    log = started(100)
    session(log, at(18), 101)
    log.link_lost()
    log.observe({"totalHeatCycles": 104}, at(21))
    stored = DabLog(log.as_dict())
    assert stored.as_dict() == log.as_dict()
    assert stored.stats(end_of()) == log.stats(end_of())
    assert stored.observe({"totalHeatCycles": 105}, at(22))
    assert stored.total == 5


def test_records_are_stored_in_utc():
    log = started(100)
    session(log, at(18, 51, 30), 101)
    [record] = log.as_dict()["dabs"]
    assert record["start"] == "2026-12-16T02:51:30+00:00"
    assert record["seen"] == "2026-12-16T02:52:42+00:00"
    assert "count" not in record


def test_days_and_hours_follow_the_time_zone_the_stats_are_asked_in():
    log = started(100)
    # 6 PM on the 15th in Los Angeles is 2 AM on the 16th in UTC.
    session(log, at(18), 101)
    in_la = log.stats(end_of())
    in_utc = log.stats(datetime(2026, 12, 16, 23, 0, tzinfo=UTC))
    assert in_la.dabs_today == 1
    assert in_la.dabs_by_hour[18] == 1
    assert in_utc.dabs_today == 1
    assert in_utc.dabs_by_hour[2] == 1


def test_an_hour_stays_right_across_a_daylight_saving_change():
    summer = date(2026, 7, 15)
    log = started(100, summer)
    session(log, at(18, day=summer), 101)
    # Asked in winter, the July dab still counts at 6 PM local time.
    assert log.stats(end_of()).dabs_by_hour[18] == 1


def test_records_older_than_kept_are_dropped_but_their_best_streak_stays():
    first = DAY - KEEP - timedelta(days=5)
    log = started(100, first)
    count = 100
    for offset in range(3):
        count += 1
        session(log, at(18, day=first + timedelta(days=offset)), count)
    count += 1
    session(log, at(18), count)
    assert [dab.when.date() for dab in log.dabs] == [DAY]
    stats = log.stats(end_of())
    assert stats.best_streak == 3
    assert DabLog(log.as_dict()).stats(end_of()).best_streak == 3


def test_a_record_without_optional_fields_loads():
    dab = Dab.from_dict({"seen": "2026-12-16T05:00:00+00:00"})
    assert dab.count == 1
    assert dab.when == datetime(2026, 12, 16, 5, tzinfo=UTC)


# -- a recorded day -------------------------------------------------------
# Readings from a Peak Pro on firmware AX as Home Assistant recorded them, with
# the clock times and counter moved. Each dab: preheat, ready for the 40 s
# profile, then idle, with the counter stepping a few seconds after the cycle
# ends. Between dabs the link dropped several times, and the readings went
# unavailable.
# fmt: off
RECORDED = [
    ("12:40:00", "state", IDLE), ("12:40:00", "count", 300),
    ("12:40:00", "target", 0.0),
    ("12:51:30", "state", PREHEAT), ("12:51:34", "target", 285.0),
    ("12:51:58", "state", READY), ("12:52:38", "state", IDLE),
    ("12:52:42", "target", 0.0), ("12:52:42", "count", 301),
    ("12:54:44", "state", PREHEAT),
    ("12:54:55", "count", None), ("12:54:55", "target", None),
    ("12:55:01", "count", 301), ("12:55:01", "target", 285.0),
    ("12:55:06", "state", READY), ("12:55:46", "state", IDLE),
    ("12:55:51", "target", 0.0), ("12:55:51", "count", 302),
    ("13:24:16", "state", PREHEAT), ("13:24:20", "target", 285.0),
    ("13:24:41", "state", READY), ("13:24:55", "count", None),
    ("13:25:04", "count", 302), ("13:25:21", "state", IDLE),
    ("13:25:26", "target", 0.0), ("13:25:26", "count", 303),
    ("15:27:15", "state", PREHEAT), ("15:27:19", "target", 285.0),
    ("15:27:43", "state", READY), ("15:28:23", "state", IDLE),
    ("15:28:27", "target", 0.0), ("15:28:27", "count", 304),
    ("15:58:11", "state", PREHEAT), ("15:58:15", "target", 285.0),
    ("15:58:37", "state", READY), ("15:59:17", "state", IDLE),
    ("15:59:21", "target", 0.0), ("15:59:21", "count", 305),
    # The Peak was deleted, unpaired and set up again.
    ("16:22:31", "state", None), ("16:22:31", "count", None),
    ("16:22:31", "target", None),
    ("16:25:42", "count", 305), ("16:25:42", "target", 0.0),
    ("16:25:44", "state", IDLE),
    ("17:25:13", "state", PREHEAT), ("17:25:17", "target", 285.0),
    ("17:25:45", "state", READY), ("17:26:25", "state", IDLE),
    ("17:26:29", "target", 0.0), ("17:26:29", "count", 306),
]
# fmt: on
FIELDS = {
    "state": "operatingState",
    "count": "totalHeatCycles",
    "target": "userHeaterTempCommand",
}


def readings(recorded=None):
    """The recorded day as the rebuild reads it: (UTC timestamp, field, state)."""
    for clock, kind, value in recorded or RECORDED:
        hour, minute, second = map(int, clock.split(":"))
        yield at(hour, minute, second).timestamp(), FIELDS[kind], value


def as_recorded(_field, state):
    return state


def check_recorded_day(log):
    stats = log.stats(end_of())
    assert log.total == 6
    assert stats.dabs_today == 6
    assert [stats.dabs_by_hour[h] for h in (12, 13, 15, 17)] == [2, 1, 2, 1]
    assert stats.top_hour == 12
    assert stats.last_dab == at(17, 26, 29)
    assert temps(log) == [285.0] * 6
    # Each preheat, then each heat cycle, which ran its full 40 s every time.
    assert preheats(log) == [28.0, 22.0, 25.0, 28.0, 26.0, 32.0]
    assert durations(log) == [40.0] * 6


def test_recorded_readings_replay_into_the_right_stats():
    replay = Replay(as_recorded, LA)
    replay.feed(readings())
    check_recorded_day(replay.log)


def test_a_replay_in_overlapping_out_of_order_batches_gives_the_same_log():
    all_readings = list(readings())
    replay = Replay(as_recorded, LA)
    # Three batches that overlap at their edges, each out of order.
    for first, last in ((0, 20), (18, 41), (39, len(all_readings))):
        replay.feed(reversed(all_readings[first:last]))
    check_recorded_day(replay.log)


def test_an_unavailable_operating_state_in_history_is_a_lost_link():
    replay = Replay(as_recorded, LA)
    # fmt: off
    replay.feed(
        readings(
            [
                ("12:00:00", "state", IDLE), ("12:00:00", "count", 100),
                ("12:10:00", "state", PREHEAT), ("12:10:04", "target", 285.0),
                ("12:10:30", "state", READY),
                # The Peak drops out, and comes back after the cycle ended.
                ("12:10:40", "state", None),
                ("12:15:00", "state", IDLE), ("12:15:00", "count", 101),
            ]
        )
    )
    # fmt: on
    [dab] = replay.log.dabs
    assert dab.start == at(12, 10)
    assert dab.duration_s is None
    assert dab.temp_c is None


# -- session details -------------------------------------------------------
def running(log, when, **data):
    log.observe({"operatingState": READY, **data}, when)


def test_a_watched_session_records_its_details():
    log = started(100)
    log.observe(
        {
            "operatingState": PREHEAT,
            "userHeaterTempCommand": 0.0,
            "userHeaterTemp": 30.0,
            "battSoc": 81.0,
            "heaterType": 1,
            "battChargeSource": 3,
        },
        at(21),
    )
    running(
        log,
        at(21, 0, 4),
        userHeaterTempCommand=285.0,
        userHeaterTemp=120.0,
        battSoc=80.6,
    )
    running(log, at(21, 0, 30), userHeaterTemp=286.2, battSoc=79.4)
    # Two boosts: the target goes up twice.
    running(log, at(21, 0, 40), userHeaterTempCommand=295.0, userHeaterTemp=284.0)
    running(log, at(21, 0, 50), userHeaterTempCommand=305.0, userHeaterTemp=301.4)
    running(log, at(21, 1, 10), userHeaterTemp=299.0, battSoc=78.04)
    log.observe({"operatingState": IDLE, "userHeaterTempCommand": 0.0}, at(21, 1, 30))
    assert log.observe({"totalHeatCycles": 101}, at(21, 1, 34))
    [dab] = log.dabs
    assert (dab.preheat_s, dab.duration_s) == (4.0, 86.0)
    assert dab.temp_c == 305.0
    assert dab.boosts == 2
    assert dab.peak_temp_c == 301.4
    # Battery as seen while it ran; the reading as preheat starts counts.
    assert (dab.battery_start, dab.battery_end) == (81.0, 78.0)
    assert dab.chamber == 1
    assert dab.on_power is False


def test_a_session_without_a_boost_has_none_counted():
    log = started(100)
    session(log, at(9), 101)
    [dab] = log.dabs
    assert dab.boosts == 0


def test_a_session_is_on_power_if_anything_powered_it_while_it_ran():
    log = started(100)
    log.observe({"operatingState": PREHEAT, "battChargeSource": 3}, at(9))
    running(log, at(9, 0, 30), battChargeSource=1)
    running(log, at(9, 0, 50), battChargeSource=3)
    log.observe({"operatingState": IDLE}, at(9, 1, 8))
    log.observe({"totalHeatCycles": 101}, at(9, 1, 12))
    assert log.dabs[0].on_power is True


def test_details_the_peak_didnt_report_stay_unset():
    log = started(100)
    session(log, at(9), 101)
    [dab] = log.dabs
    assert (dab.peak_temp_c, dab.battery_start, dab.battery_end) == (None, None, None)
    assert (dab.chamber, dab.on_power) == (None, None)
    assert set(log.as_dict()["dabs"][0]) == {
        "seen",
        "start",
        "preheat_s",
        "duration_s",
        "temp_c",
        "profile",
        "boosts",
    }


def test_details_round_trip_through_storage():
    log = started(100)
    log.observe(
        {
            "operatingState": PREHEAT,
            "battSoc": 81.0,
            "heaterType": 2,
            "battChargeSource": 0,
        },
        at(9),
    )
    running(
        log,
        at(9, 0, 10),
        userHeaterTempCommand=285.0,
        userHeaterTemp=286.0,
        battSoc=80.0,
    )
    log.observe({"operatingState": IDLE}, at(9, 1, 8))
    log.observe({"totalHeatCycles": 101}, at(9, 1, 12))
    assert DabLog(log.as_dict()).dabs == log.dabs


def test_a_session_cut_off_by_a_dropout_has_no_details():
    log = started(100)
    log.observe({"operatingState": PREHEAT, "battSoc": 81.0, "heaterType": 1}, at(21))
    running(log, at(21, 0, 10), userHeaterTempCommand=285.0, userHeaterTemp=290.0)
    log.link_lost()
    log.observe({"operatingState": IDLE, "totalHeatCycles": 101}, at(21, 4))
    [dab] = log.dabs
    assert dab.start == at(21)
    assert all(getattr(dab, name) is None for name in DETAILS)


# -- reading history in windows ----------------------------------------------
def test_history_windows_cover_the_span_and_stop_at_its_end():
    start = datetime(2026, 12, 1, tzinfo=UTC)
    end = start + timedelta(days=16, hours=5)
    windows = list(history_windows(start, end, timedelta(days=7)))
    assert len(windows) == 3
    assert windows[0][0] == start
    assert windows[-1][1] == end
    # Each window begins a moment before the last one ended.
    for (_, previous_end), (next_start, _) in pairwise(windows):
        assert next_start == previous_end - timedelta(microseconds=1)


def test_history_windows_for_a_span_shorter_than_one_window():
    start = datetime(2026, 12, 1, tzinfo=UTC)
    end = start + timedelta(hours=3)
    assert list(history_windows(start, end, timedelta(days=7))) == [(start, end)]


def test_history_windows_for_an_empty_span():
    start = datetime(2026, 12, 1, tzinfo=UTC)
    assert list(history_windows(start, start, timedelta(days=7))) == []


def test_a_rebuild_keeps_records_older_than_the_history_it_read():
    # Logged live, starting before the recorder's history does.
    live = started(100, DAY - timedelta(days=20))
    session(live, at(18, day=DAY - timedelta(days=20)), 101)
    session(live, at(18, day=DAY - timedelta(days=2)), 102)
    # The rebuild only reaches back to the 13th, and has the 13th's dab.
    rebuilt = started(101, DAY - timedelta(days=2))
    session(rebuilt, at(18, day=DAY - timedelta(days=2)), 102)
    session(rebuilt, at(18), 103)
    merged = live.keep_older_than(rebuilt)
    assert [dab.when.date() for dab in merged.dabs] == [
        DAY - timedelta(days=20),
        DAY - timedelta(days=2),
        DAY,
    ]
    assert merged.last_count == 103


def test_a_rebuild_with_no_records_keeps_everything_logged():
    live = started(100)
    session(live, at(18), 101)
    merged = live.keep_older_than(DabLog({"last_count": 101}))
    assert merged.total == 1
