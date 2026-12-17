"""Hora de dormir y despertar, y el hipnograma de una noche."""
from datetime import datetime, timezone

H = 3600 * 1000


def _ms(s):
    return int(datetime.fromisoformat(s).replace(tzinfo=timezone.utc).timestamp() * 1000)


def _night():
    start, end = _ms("2026-12-17T03:30:00"), _ms("2026-12-17T10:45:00")  # GMT
    return {
        "dailySleepDTO": {
            "sleepTimeSeconds": 25200, "deepSleepSeconds": 5400, "lightSleepSeconds": 14400,
            "remSleepSeconds": 4800, "awakeSleepSeconds": 600, "awakeCount": 2,
            "sleepStartTimestampGMT": start, "sleepEndTimestampGMT": end,
            "sleepStartTimestampLocal": start - 5 * H, "sleepEndTimestampLocal": end - 5 * H,
            "sleepScores": {"overall": {"value": 80, "qualifierKey": "GOOD"}},
        },
        "sleepLevels": [
            {"startGMT": "2026-12-17T03:30:00.0", "endGMT": "2026-12-17T03:50:00.0", "activityLevel": 1.0},
            {"startGMT": "2026-12-17T03:50:00.0", "endGMT": "2026-12-17T04:10:00.0", "activityLevel": 1.0},
            {"startGMT": "2026-12-17T04:10:00.0", "endGMT": "2026-12-17T05:00:00.0", "activityLevel": 0.0},
            {"startGMT": "2026-12-17T05:00:00.0", "endGMT": "2026-12-17T05:30:00.0", "activityLevel": 2.0},
            {"startGMT": "2026-12-17T05:30:00.0", "endGMT": "2026-12-17T05:35:00.0", "activityLevel": 3.0},
        ],
    }


def test_get_sleep_gives_local_window_and_hypnogram(m, fake_garmin):
    fake_garmin({"get_sleep_data": lambda d: _night()})
    r = m.garmin_get_sleep("2026-12-17")
    assert r["bed_local"] == "2026-12-16T22:30"
    assert r["wake_local"] == "2026-12-17T05:45"
    assert r["in_bed_h"] == 7.25
    assert r["awake_count"] == 2
    hyp = r["hypnogram"]
    assert [h["stage"] for h in hyp] == ["light", "deep", "rem", "awake"]   # equal stretches merged
    assert hyp[0] == {"start": "2026-12-16T22:30", "end": "2026-12-16T23:10", "stage": "light", "min": 40}
    assert hyp[-1]["end"] == "2026-12-17T00:35"


def test_get_sleep_without_levels_has_no_hypnogram(m, fake_garmin):
    n = _night()
    n.pop("sleepLevels")
    fake_garmin({"get_sleep_data": n})
    r = m.garmin_get_sleep("2026-12-17")
    assert r["hypnogram"] is None and r["bed_local"] == "2026-12-16T22:30"


def test_trend_sleep_range_with_times(m, fake_garmin):
    def daily(a, b):
        return [{"calendarDate": "2026-12-16", "values": {
            "totalSleepTimeInSeconds": 25200, "deepTime": 5400, "remTime": 4800,
            "localSleepStartTimeInMillis": _ms("2026-12-15T23:05:00"),
            "localSleepEndTimeInMillis": _ms("2026-12-16T06:10:00")}}]
    fake_garmin({"get_sleep_daily": daily})
    r = m.garmin_get_trend("sleep", "2026-12-16", "2026-12-16", resolution="daily")
    d = r["days"][0]
    assert d["bed_local"] == "2026-12-15T23:05" and d["wake_local"] == "2026-12-16T06:10"


def test_trend_sleep_range_without_times_fills_from_detail(m, fake_garmin):
    def daily(a, b):
        return [{"calendarDate": "2026-12-17", "values": {
            "totalSleepTimeInSeconds": 25200, "deepTime": 5400, "remTime": 4800}}]
    fake_garmin({"get_sleep_daily": daily, "get_sleep_data": lambda d: _night()})
    r = m.garmin_get_trend("sleep", "2026-12-17", "2026-12-17", resolution="daily")
    d = r["days"][0]
    assert d["total_h"] == 7.0
    assert d["bed_local"] == "2026-12-16T22:30" and d["wake_local"] == "2026-12-17T05:45"
