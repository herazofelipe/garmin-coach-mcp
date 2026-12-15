"""Device status and account settings: read first, show the change, write only with apply=true
and the user's yes, then read back."""
import asyncio
import time
from datetime import timedelta

import pytest
from fastmcp import Client

DEVICES = [
    {"deviceId": 111, "displayName": "My Forerunner", "productDisplayName": "Forerunner 965",
     "softwareVersion": "26.10"},
    {"deviceId": 222, "displayName": "CIRQA", "productDisplayName": "CIRQA Smart Band",
     "softwareVersion": "3.04"},
]
PRIMARY = {"PrimaryTrainingDevice": {"deviceId": 111},
           "WearableDevices": {"deviceWeights": [{"deviceId": 222, "primaryWearableDevice": True},
                                                 {"deviceId": 111, "primaryWearableDevice": False}]}}
NOW_MS = int(time.time() * 1000)
PROFILE = {"id": 1, "userData": {"measurementSystem": "metric"},
           "userSleep": {"sleepTime": 79200, "defaultSleepTime": False,
                         "wakeTime": 19800, "defaultWakeTime": False}}
RUN_LT = {"sport": "RUNNING", "trainingMethod": "LACTATE_THRESHOLD",
          "lactateThresholdHeartRateUsed": 157, "maxHeartRateUsed": 190,
          "zone1Floor": 102, "zone2Floor": 127, "zone3Floor": 141, "zone4Floor": 149,
          "zone5Floor": 157}


async def _yes(message, response_type, params, context):
    return response_type(value=True)


async def _no(message, response_type, params, context):
    return response_type(value=False)


def _tool(m, name, args, **client_kwargs):
    async def run():
        async with Client(m.mcp, **client_kwargs) as c:
            return (await c.call_tool(name, args)).structured_content
    return asyncio.run(run())


def _writes(calls):
    return [c for c in calls if c[0] in ("update_heart_rate_zones", "set_primary_training_device",
                                         "client.put", "update_user_settings")]


# ---- status ----------------------------------------------------------------- #
def test_device_status_flags_primaries_and_sync_age(m, fake_garmin):
    fake_garmin({
        "get_devices": DEVICES, "get_primary_training_device": PRIMARY,
        "get_user_device": lambda did: {"lastUploadTime": NOW_MS - 3 * 3600_000} if did == 222
        else {"lastUploadTime": NOW_MS - 30 * 3600_000},
        "get_device_last_used": {"lastUsedDeviceName": "CIRQA",
                                 "lastUsedDeviceUploadTime": NOW_MS - 3 * 3600_000},
        "get_user_profile": PROFILE,
    })
    r = m.garmin_device_status()
    assert r["primary_wearable"] == "CIRQA"
    assert r["primary_training_device"] == "My Forerunner"
    cirqa = next(d for d in r["devices"] if d["name"] == "CIRQA")
    assert cirqa["primary_wearable"] and not cirqa["primary_training"]
    assert 2.9 <= cirqa["hours_since_sync"] <= 3.1
    assert r["last_synced"]["name"] == "CIRQA"
    assert r["sleep_schedule"] == {"bedtime": "22:00", "wake": "05:30"}
    assert "_notes" not in r


def test_device_status_survives_a_failing_source(m, fake_garmin):
    fake_garmin({"get_devices": DEVICES, "get_primary_training_device": PRIMARY,
                 "get_device_last_used": {}, "get_user_profile": PROFILE})   # no get_user_device
    r = m.garmin_device_status()
    assert r["primary_wearable"] == "CIRQA" and "_notes" in r
    assert all(d["last_sync_utc"] is None for d in r["devices"])


# ---- heart-rate zones -------------------------------------------------------- #
def _zones_backend(fake_garmin, lt_hr, zones=None):
    state = {"zones": [dict(zones or RUN_LT)]}

    def update(new):
        state["zones"] = [dict(z) for z in new]

    calls = fake_garmin({
        "get_heart_rate_zones": lambda: [dict(z) for z in state["zones"]],
        "update_heart_rate_zones": update,
        "get_lactate_threshold": {"speed_and_heart_rate": {"heartRate": lt_hr,
                                                           "calendarDate": "2026-12-01"}},
    })
    return calls, state


def test_zones_up_to_date_when_threshold_matches(m, fake_garmin):
    calls, _ = _zones_backend(fake_garmin, 157)
    r = _tool(m, "garmin_set_hr_zones", {})
    assert r["up_to_date"] is True and not _writes(calls)


def test_zones_preview_rescales_to_new_threshold_without_writing(m, fake_garmin):
    calls, _ = _zones_backend(fake_garmin, 161)
    r = _tool(m, "garmin_set_hr_zones", {})
    assert r["applied"] is False and not _writes(calls)
    assert r["proposed"]["threshold_hr"] == 161
    assert r["proposed"]["zone_floors"][-1] == 161           # Z5 still starts at the threshold
    assert r["proposed"]["zone_floors"] == sorted(r["proposed"]["zone_floors"])


@pytest.mark.parametrize("mode", ["auto", "legacy"])
def test_zones_apply_needs_the_users_yes(m, fake_garmin, mode):
    calls, state = _zones_backend(fake_garmin, 161)
    r = _tool(m, "garmin_set_hr_zones", {"apply": True}, mode=mode, elicitation_handler=_no)
    assert r["cancelado"] is True and not _writes(calls)
    r = _tool(m, "garmin_set_hr_zones", {"apply": True}, mode=mode, elicitation_handler=_yes)
    assert r["applied"] is True and r["confirmacion"] == "usuario"
    assert state["zones"][0]["zone5Floor"] == 161
    assert state["zones"][0]["lactateThresholdHeartRateUsed"] == 161


def test_zones_reject_bad_floors_and_unknown_sport(m, fake_garmin):
    calls, _ = _zones_backend(fake_garmin, 157)
    bad = _tool(m, "garmin_set_hr_zones", {"zone_floors": [100, 120, 119, 150, 160]})
    assert "error" in bad
    over = _tool(m, "garmin_set_hr_zones", {"zone_floors": [100, 120, 140, 160, 195]})
    assert "error" in over                                  # Z5 at or above max HR
    none = _tool(m, "garmin_set_hr_zones", {"sport": "CYCLING"})
    assert "RUNNING" in none["error"]
    assert not _writes(calls)


def test_zones_by_max_hr_need_a_value(m, fake_garmin):
    hrmax = {**RUN_LT, "trainingMethod": "HR_MAX"}
    calls, _ = _zones_backend(fake_garmin, 157, zones=hrmax)
    assert "max_hr" in _tool(m, "garmin_set_hr_zones", {})["error"]
    r = _tool(m, "garmin_set_hr_zones", {"max_hr": 195})
    assert r["proposed"]["max_hr"] == 195 and r["proposed"]["zone_floors"][0] == 105
    assert not _writes(calls)


# ---- primary device ---------------------------------------------------------- #
def _primary_backend(fake_garmin, wearable=222):
    state = {"wearable": wearable, "training": 111}

    def prim():
        return {"PrimaryTrainingDevice": {"deviceId": state["training"]},
                "WearableDevices": {"deviceWeights": [
                    {"deviceId": d["deviceId"], "primaryWearableDevice": d["deviceId"] == state["wearable"]}
                    for d in DEVICES]}}

    def put(domain, path):
        state["wearable"] = int(path.split("/device-info/")[1].split("/")[0])

    calls = fake_garmin({"get_devices": DEVICES, "get_primary_training_device": prim,
                         "client.put": put,
                         "set_primary_training_device": lambda did: state.update(training=did)})
    return calls, state


def test_primary_device_preview_and_unknown_id(m, fake_garmin):
    calls, _ = _primary_backend(fake_garmin)
    same = _tool(m, "garmin_set_primary_device", {"device_id": "222"})
    assert same["up_to_date"] is True
    prev = _tool(m, "garmin_set_primary_device", {"device_id": "111"})
    assert prev["current"] == "CIRQA" and prev["proposed"] == "My Forerunner"
    assert "error" in _tool(m, "garmin_set_primary_device", {"device_id": "999"})
    assert "error" in _tool(m, "garmin_set_primary_device", {"device_id": "111", "role": "x"})
    assert not _writes(calls)


def test_primary_wearable_apply_uses_the_documented_request(m, fake_garmin):
    calls, state = _primary_backend(fake_garmin)
    r = _tool(m, "garmin_set_primary_device", {"device_id": "111", "apply": True},
              elicitation_handler=_yes)
    assert r["applied"] is True and state["wearable"] == 111
    put = next(c for c in calls if c[0] == "client.put")
    assert put[1] == ("connectapi",
                      "/device-service/deviceservice/device-info/111/primary-activity-tracker")


def test_primary_training_apply(m, fake_garmin):
    calls, state = _primary_backend(fake_garmin)
    r = _tool(m, "garmin_set_primary_device",
              {"device_id": "222", "role": "training", "apply": True}, elicitation_handler=_yes)
    assert r["applied"] is True and state["training"] == 222
    assert not any(c[0] == "client.put" for c in calls)


# ---- sleep schedule ------------------------------------------------------------ #
def _sleep_backend(fake_garmin, profile=PROFILE, ignore_windows=False):
    state = {"profile": {**profile, "userSleep": dict(profile.get("userSleep") or {})}
             if "userSleep" in profile else dict(profile)}

    def update(settings):
        # like garminconnect.update_user_settings: top-level keys overlaid on the profile
        for k, v in settings.items():
            if k == "userSleepWindows" and ignore_windows:
                continue
            state["profile"][k] = v

    calls = fake_garmin({"get_user_profile": lambda: state["profile"],
                         "update_user_settings": update})
    return calls, state


def test_sleep_schedule_preview_apply_and_validation(m, fake_garmin):
    calls, state = _sleep_backend(fake_garmin)
    assert _tool(m, "garmin_set_sleep_schedule", {"bedtime": "22:00", "wake": "5:30"})["up_to_date"]
    prev = _tool(m, "garmin_set_sleep_schedule", {"bedtime": "22:30", "wake": "05:15"})
    assert prev["applied"] is False and not _writes(calls)
    assert "error" in _tool(m, "garmin_set_sleep_schedule", {"bedtime": "25:00", "wake": "05:00"})
    r = _tool(m, "garmin_set_sleep_schedule", {"bedtime": "22:30", "wake": "05:15", "apply": True},
              elicitation_handler=_yes)
    assert r["applied"] is True
    assert state["profile"]["userSleep"]["sleepTime"] == 22 * 3600 + 30 * 60
    assert state["profile"]["userData"] == PROFILE["userData"]          # nothing else touched


def test_sleep_schedule_refuses_an_unknown_layout(m, fake_garmin):
    calls, _ = _sleep_backend(fake_garmin, profile={"id": 1, "userData": {}})
    r = _tool(m, "garmin_set_sleep_schedule", {"bedtime": "22:30", "wake": "05:15", "apply": True},
              elicitation_handler=_yes)
    assert "error" in r and not _writes(calls)


def test_write_tools_are_marked_as_writes(m):
    async def run():
        async with Client(m.mcp) as c:
            return {t.name: t.annotations for t in await c.list_tools()}
    ann = asyncio.run(run())
    assert ann["garmin_device_status"].read_only_hint is True
    for name in ("garmin_set_hr_zones", "garmin_set_primary_device", "garmin_set_sleep_schedule"):
        assert ann[name].read_only_hint is False


# ---- threshold trend and zones check ------------------------------------------ #
def _lt_backend(fake_garmin, used=157, now_hr=161):
    end = m_date_today()
    rows = [{"from": (end - timedelta(weeks=w)).isoformat(), "value": now_hr - (w // 4)}
            for w in range(12, -1, -1)]
    return fake_garmin({
        "get_lactate_threshold": lambda latest=True, **kw: (
            {"speed_and_heart_rate": {"heartRate": now_hr, "speed": 3.6,
                                      "calendarDate": end.isoformat()}} if latest else
            {"heart_rate": rows, "speed": [{"from": r["from"], "value": 3.6} for r in rows],
             "power": []}),
        "get_heart_rate_zones": [{**RUN_LT, "lactateThresholdHeartRateUsed": used}],
    })


def m_date_today():
    """The server's own "today" (UTC plus LOCAL_TZ_OFFSET_HOURS), not the machine's clock:
    between the offset and midnight they are different days."""
    from datetime import date

    import garmin_mcp_server
    return date.fromisoformat(garmin_mcp_server._today())


def test_threshold_trend_reports_change_and_lagging_zones(m, fake_garmin):
    calls = _lt_backend(fake_garmin, used=157, now_hr=161)
    r = m.garmin_threshold_trend(12)
    assert r["weekly"][-1]["threshold_hr"] == 161 and r["weekly"][-1]["threshold_pace_min_km"]
    assert r["change_hr_bpm"]["12_weeks"] == 3.0
    assert r["zones_check"]["in_sync"] is False and "157" in r["zones_check"]["note"]
    assert not _writes(calls)


def test_zones_check_in_sync_when_garmin_moved_them(m, fake_garmin):
    _lt_backend(fake_garmin, used=161, now_hr=161)
    assert m.garmin_threshold_trend(4)["zones_check"]["in_sync"] is True


def _lt_rows_backend(fake_garmin, rows, measured_on):
    return fake_garmin({
        "get_lactate_threshold": lambda latest=True, **kw: (
            {"speed_and_heart_rate": {"heartRate": rows[-1]["value"], "speed": 3.6,
                                      "calendarDate": measured_on}} if latest else
            {"heart_rate": rows, "speed": [], "power": []}),
        "get_heart_rate_zones": [RUN_LT],
    })


def test_no_new_measurement_in_4_weeks_is_empty_not_zero(m, fake_garmin):
    end = m_date_today()
    # measured 6 weeks ago; Garmin repeats that value every week afterwards
    rows = [{"from": (end - timedelta(weeks=w)).isoformat(),
             "value": 157 if w <= 6 else 152} for w in range(14, -1, -1)]
    _lt_rows_backend(fake_garmin, rows, (end - timedelta(weeks=6)).isoformat())
    r = m.garmin_threshold_trend(12)
    assert r["change_hr_bpm"]["4_weeks"] is None
    assert r["change_detail"]["4_weeks"]["new_measurements"] == 0
    assert r["change_hr_bpm"]["12_weeks"] == 5.0


def test_12_week_change_without_a_value_exactly_at_the_start(m, fake_garmin):
    end = m_date_today()
    # first data 11 weeks ago (after the 12-week cut), nothing earlier
    rows = [{"from": (end - timedelta(weeks=11)).isoformat(), "value": 150},
            {"from": (end - timedelta(weeks=6)).isoformat(), "value": 157}]
    _lt_rows_backend(fake_garmin, rows, (end - timedelta(weeks=6)).isoformat())
    r = m.garmin_threshold_trend(12)
    assert r["change_hr_bpm"]["12_weeks"] == 7.0
    assert r["change_detail"]["12_weeks"]["from"] == rows[0]["from"]


def test_sparse_measurements_keep_a_repeated_value_and_fill_every_week(m, fake_garmin):
    """Real accounts: one point per week with a measurement, none in between. A new measurement
    with the same value as the previous one still counts and is the end of the change."""
    end = m_date_today()
    d = [(end - timedelta(days=n)).isoformat() for n in (104, 83, 69, 62, 41)]
    rows = [{"from": d[0], "value": 157}, {"from": d[1], "value": 157},
            {"from": d[2], "value": 159}, {"from": d[3], "value": 157},
            {"from": d[4], "value": 157}]
    _lt_rows_backend(fake_garmin, rows, d[4])
    r = m.garmin_threshold_trend(12)
    det = r["change_detail"]["12_weeks"]
    assert r["change_hr_bpm"]["12_weeks"] == 0.0
    assert det["from"] == d[0] and det["to"] == d[4] and det["new_measurements"] == 4
    assert r["change_hr_bpm"]["4_weeks"] is None
    assert r["change_detail"]["4_weeks"]["last_measured"] == d[4]
    weeks = r["weekly"]
    start = end - timedelta(weeks=12)
    assert weeks[0]["week_of"] == (start - timedelta(days=start.weekday())).isoformat()
    assert weeks[-1]["week_of"] == (end - timedelta(days=end.weekday())).isoformat()
    assert len(weeks) in (12, 13) and all(w["threshold_hr"] in (157, 159) for w in weeks)
    assert sorted(w["measured_on"] for w in weeks if w["measured_on"]) == d[1:]


def test_weekly_refill_of_the_same_value_is_not_a_new_measurement(m, fake_garmin):
    end = m_date_today()
    rows = [{"from": (end - timedelta(weeks=w)).isoformat(), "value": 157} for w in range(8, -1, -1)]
    measured = rows[0]["from"]
    _lt_rows_backend(fake_garmin, rows, measured)
    r = m.garmin_threshold_trend(12)
    assert r["change_detail"]["12_weeks"]["new_measurements"] == 1
    assert [w["measured_on"] for w in r["weekly"] if w["measured_on"]] == [measured]


# ---- per-day sleep windows ------------------------------------------------------ #
def _windows(days):
    wins = [{"sleepWindowFrequency": "DAILY", "startSleepTimeSecondsFromMidnight": 79200,
             "endSleepTimeSecondsFromMidnight": 19800}]
    for day in ("MONDAY", "TUESDAY", "WEDNESDAY", "THURSDAY", "FRIDAY", "SATURDAY", "SUNDAY"):
        start, wake = days.get(day, (79200, 19800))
        wins.append({"sleepWindowFrequency": day, "startSleepTimeSecondsFromMidnight": start,
                     "endSleepTimeSecondsFromMidnight": wake})
    return wins


def test_per_day_windows_equal_to_general_are_not_reported_as_different(m, fake_garmin):
    profile = {**PROFILE, "userSleepWindows": _windows({})}
    fake_garmin({"get_devices": DEVICES, "get_primary_training_device": PRIMARY,
                 "get_device_last_used": {}, "get_user_profile": profile})
    s = m.garmin_device_status()["sleep_schedule"]
    assert s["per_day"] == {"days": 7, "differ_from_general": []}
    calls, _ = _sleep_backend(fake_garmin, profile)
    same = _tool(m, "garmin_set_sleep_schedule", {"bedtime": "22:00", "wake": "05:30"})
    assert same["up_to_date"] and "aviso" not in same
    prev = _tool(m, "garmin_set_sleep_schedule", {"bedtime": "22:30", "wake": "05:00"})
    assert len(prev["day_changes"]) == 7 and prev["proposed"]["general"] is True
    assert not _writes(calls)


def test_days_with_their_own_schedule_are_changed_and_read_back(m, fake_garmin):
    profile = {**PROFILE, "userSleepWindows": _windows({"SATURDAY": (82800, 25200)})}
    calls, state = _sleep_backend(fake_garmin, profile)
    # the general already matches, the days do not: not up to date
    same = _tool(m, "garmin_set_sleep_schedule", {"bedtime": "22:00", "wake": "05:30"})
    assert not same.get("up_to_date") and same["day_changes"] == [
        {"day": "SATURDAY", "from": "23:00–07:00", "to": "22:00–05:30"}]
    assert same["proposed"]["general"] is False and not _writes(calls)
    r = _tool(m, "garmin_set_sleep_schedule", {"bedtime": "22:30", "wake": "08:00", "apply": True},
              elicitation_handler=_yes)
    assert r["applied"] is True
    wins = state["profile"]["userSleepWindows"]
    assert all(w["startSleepTimeSecondsFromMidnight"] == 81000 and
               w["endSleepTimeSecondsFromMidnight"] == 28800 for w in wins)   # DAILY too
    assert len(wins) == 8 and state["profile"]["userSleep"]["wakeTime"] == 28800
    assert state["profile"]["userData"] == PROFILE["userData"]


def test_only_the_chosen_days_change(m, fake_garmin):
    profile = {**PROFILE, "userSleepWindows": _windows({})}
    calls, state = _sleep_backend(fake_garmin, profile)
    r = _tool(m, "garmin_set_sleep_schedule",
              {"bedtime": "23:00", "wake": "08:00", "days": ["fin de semana"], "apply": True},
              elicitation_handler=_yes)
    assert r["applied"] is True and r["proposed"]["general"] is False
    by_day = {w["sleepWindowFrequency"]: w["endSleepTimeSecondsFromMidnight"]
              for w in state["profile"]["userSleepWindows"]}
    assert by_day["SATURDAY"] == by_day["SUNDAY"] == 28800
    assert by_day["MONDAY"] == by_day["DAILY"] == 19800
    assert state["profile"]["userSleep"]["wakeTime"] == 19800          # general untouched
    assert "error" in _tool(m, "garmin_set_sleep_schedule",
                            {"bedtime": "23:00", "wake": "08:00", "days": ["funday"]})


def test_days_garmin_did_not_save_are_reported(m, fake_garmin):
    profile = {**PROFILE, "userSleepWindows": _windows({})}
    calls, _ = _sleep_backend(fake_garmin, profile, ignore_windows=True)
    r = _tool(m, "garmin_set_sleep_schedule", {"bedtime": "22:00", "wake": "08:00", "apply": True},
              elicitation_handler=_yes)
    assert r["applied"] is False and "lunes 22:00–05:30" in r["mensaje"]


def test_unknown_window_layout_is_said_not_guessed(m, fake_garmin):
    profile = {**PROFILE, "userSleepWindows": [{"foo": 1}]}
    calls, _ = _sleep_backend(fake_garmin, profile)
    prev = _tool(m, "garmin_set_sleep_schedule", {"bedtime": "22:30", "wake": "05:00"})
    assert prev["current"]["per_day"]["differ_from_general"] is None
    assert "No pude leer" in prev["aviso"] and not _writes(calls)
    sub = _tool(m, "garmin_set_sleep_schedule",
                {"bedtime": "22:30", "wake": "05:00", "days": ["lunes"]})
    assert "error" in sub and not _writes(calls)
