"""Reschedule, activity editing, courses and sleep → performance. Garmin is never contacted."""
from datetime import date, timedelta

from test_devices import _tool, _yes


def _writes(calls):
    return [c for c in calls if c[0] in ("reschedule_workout", "set_activity_name",
                                         "set_activity_description", "client.put",
                                         "create_course")]


# ---- reschedule -------------------------------------------------------------- #
def test_reschedule_previews_then_moves_and_reads_back(m, fake_garmin):
    state = {"calendarDate": "2026-12-15", "workout": {"workoutName": "Umbral 4x10"}}
    calls = fake_garmin({
        "get_scheduled_workout_by_id": lambda sid: dict(state),
        "reschedule_workout": lambda sid, d: state.update(calendarDate=d)})
    prev = _tool(m, "garmin_reschedule_workout", {"scheduled_id": "9", "new_date": "2026-12-17"})
    assert prev["from"] == "2026-12-15" and prev["to"] == "2026-12-17" and not _writes(calls)
    same = _tool(m, "garmin_reschedule_workout", {"scheduled_id": "9", "new_date": "2026-12-15"})
    assert same["up_to_date"]
    r = _tool(m, "garmin_reschedule_workout",
              {"scheduled_id": "9", "new_date": "2026-12-17", "apply": True},
              elicitation_handler=_yes)
    assert r["applied"] is True and state["calendarDate"] == "2026-12-17"


# ---- activity edits ------------------------------------------------------------ #
def _activity_backend(fake_garmin, ignore_summary=False):
    act = {"activityId": 5, "activityName": "Carrera", "description": None,
           "eventTypeDTO": {"typeKey": "uncategorized"},
           "summaryDTO": {"startLatitude": 45.1, "startLongitude": 7.6}}

    def put(domain, url, api=False, json=None):
        if "eventTypeDTO" in json:
            act["eventTypeDTO"] = json["eventTypeDTO"]
        if "summaryDTO" in json and not ignore_summary:
            assert set(json["summaryDTO"]) <= {"directWorkoutRpe", "directWorkoutFeel"}
            act["summaryDTO"].update(json["summaryDTO"])
    calls = fake_garmin({
        "get_activity": lambda aid: act,
        "get_activity_event_types": [{"typeId": 1, "typeKey": "race", "sortOrder": 1},
                                     {"typeId": 9, "typeKey": "training", "sortOrder": 9}],
        "set_activity_name": lambda aid, n: act.update(activityName=n),
        "set_activity_description": lambda aid, d: act.update(description=d),
        "client.put": put})
    return calls, act


def test_update_activity_changes_only_what_was_asked(m, fake_garmin):
    calls, act = _activity_backend(fake_garmin)
    args = {"activity_id": "5", "name": "10K race", "event_type": "race", "rpe": 8,
            "feel": "bien"}
    prev = _tool(m, "garmin_update_activity", args)
    assert set(prev["changes"]) == {"name", "event_type", "rpe", "feel"} and not _writes(calls)
    r = _tool(m, "garmin_update_activity", {**args, "apply": True}, elicitation_handler=_yes)
    assert r["applied"] is True
    assert act["summaryDTO"]["directWorkoutRpe"] == 80 and act["summaryDTO"]["directWorkoutFeel"] == 75
    assert act["eventTypeDTO"]["typeKey"] == "race" and act["activityName"] == "10K race"
    assert act["summaryDTO"]["startLatitude"] == 45.1            # rest of the summary untouched


def test_update_activity_rejects_bad_values_and_reports_unsaved_fields(m, fake_garmin):
    calls, _ = _activity_backend(fake_garmin, ignore_summary=True)
    assert "valid" in _tool(m, "garmin_update_activity", {"activity_id": "5", "event_type": "x"})
    assert "error" in _tool(m, "garmin_update_activity", {"activity_id": "5", "rpe": 11})
    assert "valid" in _tool(m, "garmin_update_activity", {"activity_id": "5", "feel": "genial"})
    r = _tool(m, "garmin_update_activity", {"activity_id": "5", "rpe": 6, "apply": True},
              elicitation_handler=_yes)
    assert r["applied"] is False and "rpe" in r["mensaje"]


# ---- courses ---------------------------------------------------------------------- #
PTS = [{"latitude": 45.10 + i * 0.001, "longitude": 7.60, "elevation": 300 + i}
       for i in range(20)]


def test_course_from_activity_previews_then_saves_private(m, fake_garmin):
    saved = {}

    def create(course):
        saved.update(course, courseId=77)
        return {"courseId": 77}
    calls = fake_garmin({
        "convert_activity_to_course": lambda aid: {"geoPoints": PTS, "distanceMeter": 2100.0,
                                                   "rulePK": 4, "courseName": "x"},
        "create_course": create, "get_course": lambda cid: saved})
    prev = _tool(m, "garmin_create_course", {"name": "Largo parque", "activity_id": "5"})
    assert prev["proposed"]["distance_km"] == 2.1 and prev["proposed"]["points"] == 20
    assert not _writes(calls)
    r = _tool(m, "garmin_create_course", {"name": "Largo parque", "activity_id": "5",
                                          "apply": True}, elicitation_handler=_yes)
    assert r["applied"] is True and saved["rulePK"] == 2 and saved["courseName"] == "Largo parque"


def test_course_from_gpx_builds_distance_and_climb(m, fake_garmin):
    calls = fake_garmin({"client.post": lambda *a, **k: {"geoPoints": [dict(p) for p in PTS]}})
    gpx = "<?xml version='1.0'?><gpx version='1.1'>...</gpx>"
    prev = _tool(m, "garmin_create_course", {"name": "Ruta", "gpx": gpx})
    assert 2.0 < prev["proposed"]["distance_km"] < 2.2
    assert prev["proposed"]["elevation_gain_m"] == 19
    assert "error" in _tool(m, "garmin_create_course", {"name": "Ruta", "gpx": "hola"})
    assert "error" in _tool(m, "garmin_create_course", {"name": "Ruta"})
    assert "valid" in _tool(m, "garmin_create_course",
                            {"name": "Ruta", "gpx": gpx, "activity_type": "swim"})


def test_list_courses(m, fake_garmin):
    fake_garmin({"get_courses": [{"courseId": 1, "courseName": "A", "distanceMeter": 5000}]})
    r = m.garmin_list_courses()
    assert r["count"] == 1 and r["courses"][0]["distance_km"] == 5.0


def test_list_courses_reads_the_list_shape(m, fake_garmin):
    # Lo que devuelve /course-service/course/owner/{name}: otros nombres de campo y sin
    # puntos. Antes salía todo en null.
    row = {"courseId": 9, "courseName": "Loop", "distanceInMeters": 12345.6,
           "elevationGainInMeters": 432.1, "elevationLossInMeters": 430.0,
           "activityType": {"typeId": 6, "typeKey": "trail_running", "parentTypeId": 1}}
    fake_garmin({"get_courses": {"coursesForUser": [row]}})
    c = m.garmin_list_courses()["courses"][0]
    assert c["distance_km"] == 12.35 and c["elevation_gain_m"] == 432.1
    assert c["activity_type_id"] == 6 and c["activity_type"] == "trail_running"
    assert "points" not in c


def test_list_courses_type_as_object_in_type_id_field(m, fake_garmin):
    # En vivo Garmin pone el objeto del tipo dentro del campo del id: se saca el número.
    row = {"courseId": 3, "courseName": "H", "distanceInMeters": 1000.0,
           "activityTypeId": {"typeId": 3, "typeKey": "hiking", "parentTypeId": 17}}
    fake_garmin({"get_courses": {"coursesForUser": [row]}})
    c = m.garmin_list_courses()["courses"][0]
    assert c["activity_type_id"] == 3 and c["activity_type"] == "hiking"


# ---- sleep → performance -------------------------------------------------------- #
def _runs_and_nights(effect_mpm):
    runs, nights = [], {}
    d0 = date(2026, 9, 1)
    for i in range(30):
        d = (d0 + timedelta(days=i * 2)).isoformat()
        score = 50 + (i % 10) * 4
        hr = 140 + (i % 5) * 3
        speed = 180 + (hr - 140) * 2.0 + (effect_mpm if score >= 74 else 0) + ((i * 7) % 3 - 1)
        runs.append({"date": d, "speed_mpm": speed, "avg_hr": hr})
        nights[d] = score
    return runs, nights


def test_sleep_perf_finds_a_real_effect_at_the_same_hr(m):
    runs, nights = _runs_and_nights(effect_mpm=8)
    r = m._sleep_perf(runs, nights, "sleep_score")
    assert r["enough_data"] and r["speed_diff_pct_same_hr"] > 2
    assert r["pace_diff_s_per_km_same_hr"] > 5 and r["signal"] == "clara"


def test_sleep_perf_without_effect_says_noise(m):
    runs, nights = _runs_and_nights(effect_mpm=0)
    r = m._sleep_perf(runs, nights, "sleep_score")
    assert r["signal"] != "clara"


def test_sleep_perf_needs_enough_runs(m):
    runs, nights = _runs_and_nights(effect_mpm=0)
    r = m._sleep_perf(runs[:8], nights, "sleep_score")
    assert r["enough_data"] is False


def test_activity_summary_shows_logged_effort_or_none(m):
    a = {"activityId": 1, "distance": 5000, "duration": 1500,
         "summaryDTO": {"directWorkoutRpe": 70, "directWorkoutFeel": 75}}
    s = m._slim_activity(a)
    assert s["rpe"] == 7.0 and s["feel"] == "bien"
    s = m._slim_activity({"activityId": 2, "distance": 5000, "duration": 1500,
                          "summaryDTO": {}})
    assert s["rpe"] is None and s["feel"] is None            # detail without effort: ask
    s = m._slim_activity({"activityId": 3, "distance": 5000, "duration": 1500})
    assert "rpe" not in s                                       # list entry: unknown, not empty
    s = m._slim_activity({"activityId": 4, "summaryDTO": {}, "metadataDTO": {"workoutRpe": 60}})
    assert s["rpe"] == 6.0


def test_last_activity_reads_effort_from_the_detail(m, fake_garmin):
    fake_garmin({"get_last_activity": {"activityId": 9, "distance": 5000, "duration": 1500},
                 "get_activity": lambda aid: {"summaryDTO": {"directWorkoutRpe": 80}}})
    r = m.garmin_get_last_activity()
    assert r["rpe"] == 8.0 and r["feel"] is None
