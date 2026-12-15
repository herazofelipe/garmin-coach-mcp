"""Viento y clima por km, y plan frente a lo hecho. Ni Garmin ni Open-Meteo se contactan."""
import json
from datetime import date, datetime, timezone

import pytest

T0 = datetime(2026, 12, 13, 11, 0, tzinfo=timezone.utc).timestamp()


def _line(n=301, north=True):
    """3 km en línea recta (hacia el norte, o ida y vuelta), una muestra cada 10 m y 3 s."""
    rows = []
    for i in range(n):
        k = i if north or i <= n // 2 else n - 1 - i
        rows.append({"metrics": [4.60 + k * 10 / 111_195, -74.05, (T0 + i * 3) * 1000,
                                 3.33, 140 + (i % 10)]})
    return {"metricDescriptors": [{"key": "directLatitude", "metricsIndex": 0},
                                  {"key": "directLongitude", "metricsIndex": 1},
                                  {"key": "directTimestamp", "metricsIndex": 2},
                                  {"key": "directSpeed", "metricsIndex": 3},
                                  {"key": "directHeartRate", "metricsIndex": 4}],
            "activityDetailMetrics": rows}


def _om(wind_from=0.0, speed=20.0, temp=14.0):
    hours = [T0 - 3600 + k * 3600 for k in range(4)]
    return {"hourly": {"time": hours, "temperature_2m": [temp] * 4,
                       "relative_humidity_2m": [70] * 4, "dew_point_2m": [8.6] * 4,
                       "apparent_temperature": [13.0] * 4, "wind_speed_10m": [speed] * 4,
                       "wind_direction_10m": [wind_from] * 4, "wind_gusts_10m": [30] * 4}}


def test_wind_parts_head_tail_cross(m):
    assert m._wind_parts(0, 0, 20) == pytest.approx((20, 0), abs=1e-6)      # de frente
    assert m._wind_parts(0, 180, 20)[0] == pytest.approx(-20)                # a favor
    assert m._wind_parts(90, 0, 20) == pytest.approx((0, 20), abs=1e-6)      # lateral
    assert m._bearing_deg(0, 0, 1, 0) == pytest.approx(0, abs=0.01)
    assert m._bearing_deg(0, 0, 0, 1) == pytest.approx(90, abs=0.01)


def test_run_weather_headwind_by_km(m, fake_garmin, monkeypatch):
    sent = {}

    def om_get(url, params):
        sent.update(params)
        return _om(wind_from=0, speed=20)
    monkeypatch.setattr(m, "_om_get", om_get)
    fake_garmin({"get_activity_details": lambda aid, *a: _line()})
    out = m.garmin_run_weather("123")
    assert [r["km"] for r in out["kms"]] == [1, 2, 3]
    assert all(r["headwind_kmh"] == pytest.approx(20, abs=0.5) for r in out["kms"])
    assert out["kms"][0]["pace_min_km"] and out["kms"][0]["avg_hr"]
    assert out["notes"] and "km" in out["notes"][0]
    assert "wind_direction_10m" in sent["hourly"]
    # Ni la respuesta ni lo pedido llevan más de 2 decimales de coordenadas.
    assert "4.6" not in json.dumps(out) and "-74.05" not in json.dumps(out)
    assert sent["latitude"] == round(sent["latitude"], 2)


def test_run_weather_out_and_back_cancels(m, fake_garmin, monkeypatch):
    monkeypatch.setattr(m, "_om_get", lambda url, p: _om(wind_from=0, speed=20))
    fake_garmin({"get_activity_details": lambda aid, *a: _line(north=False)})
    kms = m.garmin_run_weather("123")["kms"]
    assert kms[0]["headwind_kmh"] > 15 and kms[-1]["headwind_kmh"] < -15   # ida y vuelta


def test_run_weather_without_gps(m, fake_garmin):
    fake_garmin({"get_activity_details": {"metricDescriptors": [], "activityDetailMetrics": []}})
    assert "error" in m.garmin_run_weather("123")
    assert "error" in m.garmin_run_weather("12; x")


def _workout():
    def step(order, kind, secs=None, meters=None, target=None):
        s = {"type": "ExecutableStepDTO", "stepOrder": order,
             "stepType": {"stepTypeKey": kind},
             "endCondition": {"conditionTypeKey": "time" if secs else "distance"},
             "endConditionValue": secs or meters, "targetType": None}
        if target:
            s["targetType"] = {"workoutTargetTypeKey": target[0]}
            s["targetValueOne"], s["targetValueTwo"] = target[1], target[2]
        return s
    pace = ("pace.zone", 1000 / 285, 1000 / 275)          # 4:45 a 4:35 /km
    return {"workoutName": "3x1 km", "workoutSegments": [{"workoutSteps": [
        step(1, "warmup", secs=600, target=("heart.rate.zone", 120, 140)),
        {"type": "RepeatGroupDTO", "stepOrder": 2, "numberOfIterations": 3, "workoutSteps": [
            step(3, "interval", meters=1000, target=pace),
            step(4, "recovery", secs=120)]},
        step(5, "cooldown", secs=600)]}]}


def _block(kind, secs, meters, hr):
    return {"type": kind, "duration": secs, "distance": meters, "averageHR": hr}


def test_plan_vs_actual_steps(m, fake_garmin):
    blocks = [_block("INTERVAL_WARMUP", 600, 1800, 135),
              _block("INTERVAL_ACTIVE", 280, 1000, 160),       # 4:40 en el rango
              _block("INTERVAL_RECOVERY", 120, 300, 140),
              _block("INTERVAL_ACTIVE", 265, 1000, 165),       # 4:25 más rápido
              _block("INTERVAL_RECOVERY", 120, 300, 140),
              _block("INTERVAL_ACTIVE", 300, 1000, 158),       # 5:00 más lento
              _block("INTERVAL_RECOVERY", 120, 300, 140),
              _block("INTERVAL_COOLDOWN", 600, 1700, 130),
              {"type": "RWD_RUN", "duration": 10, "distance": 30}]
    fake_garmin({
        "get_activity": {"activityName": "3x1", "startTimeLocal": "2026-12-10 06:00:00",
                         "duration": 3000, "distance": 9400},
        "get_scheduled_workouts": lambda y, mo: {"calendarItems": [
            {"itemType": "workout", "date": "2026-12-10", "id": 9, "workoutId": 44,
             "title": "3x1 km"}]},
        "get_workout_by_id": lambda wid: _workout(),
        "get_activity_typed_splits": lambda aid: {"splits": blocks},
        "get_heart_rate_zones": []})
    out = m.garmin_plan_vs_actual(activity_id="555")
    assert out["done"] is True and out["planned_steps"] == 8
    res = [r["result"] for r in out["steps"]]
    assert res[0] == "en el objetivo"                          # FC 135 en 120-140
    assert [res[i] for i in (1, 3, 5)] == ["en el objetivo", "más rápido", "más lento"]
    assert out["steps"][3]["off_s_km"] == -10 and out["steps"][5]["off_s_km"] == 15
    s = out["summary"]
    assert s["work_steps_with_target"] == 3 and s["on_target_pct"] == 33
    assert s["steps_not_done"] == 0


def test_plan_vs_actual_without_plan_or_blocks(m, fake_garmin):
    fake_garmin({"get_scheduled_workouts": lambda y, mo: {"calendarItems": []},
                 "get_activities_by_date": lambda s, e, *a: [
                     {"activityId": 7, "activityType": {"typeKey": "running"}, "duration": 1800}]})
    out = m.garmin_plan_vs_actual(date="2026-12-11")
    assert out["planned"] is None and out["activity_id"] == "7"
    fake_garmin({
        "get_scheduled_workouts": lambda y, mo: {"calendarItems": [
            {"itemType": "workout", "date": "2026-12-12", "id": 1, "workoutId": 2}]},
        "get_workout_by_id": lambda wid: _workout(),
        "get_activities_by_date": lambda s, e, *a: [
            {"activityId": 8, "activityType": {"typeKey": "running"}, "duration": 2400,
             "distance": 7000}],
        "get_activity_typed_splits": lambda aid: {"splits": []},
        "get_heart_rate_zones": []})
    out = m.garmin_plan_vs_actual(date="2026-12-12")
    assert out["steps"] is None and out["totals"]["done_km"] == 7.0
    fake_garmin({
        "get_scheduled_workouts": lambda y, mo: {"calendarItems": [
            {"itemType": "workout", "date": "2026-12-12", "id": 1, "workoutId": 2}]},
        "get_workout_by_id": lambda wid: _workout(),
        "get_activities_by_date": lambda s, e, *a: []})
    out = m.garmin_plan_vs_actual(date="2026-12-12")
    assert out["done"] is False


def test_open_meteo_retries_429_and_caches(m, monkeypatch):
    import io
    import urllib.error
    calls = []

    def urlopen(req, timeout=None):
        calls.append(req.full_url)
        if len(calls) == 1:
            raise urllib.error.HTTPError(req.full_url, 429, "Too Many Requests", {}, None)
        return io.BytesIO(b'{"hourly": {"time": [1]}}')
    monkeypatch.setattr(m.urllib.request, "urlopen", urlopen)
    monkeypatch.setattr(m.time, "sleep", lambda s: None)
    monkeypatch.setattr(m, "_om_cache", {})
    assert m._om_get(m.OM_ARCHIVE_URL, {"a": 1}) == {"hourly": {"time": [1]}}
    assert len(calls) == 2
    m._om_get(m.OM_ARCHIVE_URL, {"a": 1})                      # de la caché
    assert len(calls) == 2


def test_run_weather_falls_back_to_garmin_station(m, fake_garmin, monkeypatch):
    def down(url, params):
        raise OSError("429")
    monkeypatch.setattr(m, "_om_get", down)
    fake_garmin({"get_activity_details": lambda aid, *a: _line(),
                 "get_activity_weather": {"windDirection": 180, "windSpeed": 9, "temp": 59,
                                          "dewPoint": 50, "relativeHumidity": 72}})
    out = m.garmin_run_weather("123")
    assert out["source"] == "garmin_station" and out["notes"]
    assert out["kms"][0]["headwind_kmh"] == pytest.approx(-9, abs=0.5)   # a favor
    assert out["kms"][0]["temp_c"] == 15.0


def test_hr_floor_of_60_is_a_ceiling(m):
    st = {"stepType": {"stepTypeKey": "interval"}, "endCondition": {"conditionTypeKey": "time"},
          "endConditionValue": 180, "targetType": {"workoutTargetTypeKey": "heart.rate.zone"},
          "targetValueOne": 60, "targetValueTwo": 185}
    p = m._planned_step(st)
    assert p["target"] == {"type": "hr", "low": None, "high": 185}
    r = m._check_step(p, {"duration": 180, "distance": 700, "averageHR": 190}, None)
    assert r["result"] == "FC por encima" and r["target"] == {"type": "hr", "high": 185}


def _paused_run(with_garmin_fields=True, n=351, pause_at=150, pause_s=300):
    """3.43 km by Garmin (9.8 m per sample; GPS measures 10 m), one sample every 3 s and a
    5-min pause in km 2: wall-clock time jumps, timer time does not."""
    rows = []
    for i in range(n):
        ts = T0 + i * 3 + (pause_s if i > pause_at else 0)
        met = [4.60 + i * 10 / 111_195, -74.05, ts * 1000, 3.27, 140]
        if with_garmin_fields:
            met += [i * 9.8, i * 3.0]
        rows.append({"metrics": met})
    descs = [{"key": "directLatitude", "metricsIndex": 0},
             {"key": "directLongitude", "metricsIndex": 1},
             {"key": "directTimestamp", "metricsIndex": 2},
             {"key": "directSpeed", "metricsIndex": 3},
             {"key": "directHeartRate", "metricsIndex": 4}]
    if with_garmin_fields:
        descs += [{"key": "sumDistance", "metricsIndex": 5},
                  {"key": "sumDuration", "metricsIndex": 6}]
    return {"metricDescriptors": descs, "activityDetailMetrics": rows}


@pytest.mark.parametrize("garmin_fields", [True, False])
def test_run_weather_pace_ignores_pauses_and_uses_garmin_distance(m, fake_garmin, monkeypatch,
                                                                  garmin_fields):
    # Pauses used to count in the pace and km were cut by GPS distance (longer than Garmin's),
    # so a fast finish came out 30-40 s/km slower than the watch's splits.
    monkeypatch.setattr(m, "_om_get", lambda url, p: _om(wind_from=0, speed=20))
    fake_garmin({"get_activity_details": lambda aid, *a: _paused_run(garmin_fields),
                 "get_activity": {"summaryDTO": {"distance": 3430.0}}})
    out = m.garmin_run_weather("123")
    kms = out["kms"]
    assert [r["km"] for r in kms] == [1, 2, 3, 4]
    assert sum(r["meters"] for r in kms) == pytest.approx(3430, abs=2)
    for r in kms[:3]:                                   # 1000 m / 9.8 m × 3 s = 306 s
        assert r["pace_min_km"] == "5:06" and r["partial"] is False
    assert kms[3]["partial"] is True and kms[3]["meters"] == pytest.approx(430, abs=15)
    assert kms[3]["pace_min_km"] == "5:06"
    assert all(r["headwind_kmh"] == pytest.approx(20, abs=0.5) for r in kms)


def test_plan_hr_tolerance_and_length(m):
    st = {"stepType": {"stepTypeKey": "interval"}, "endCondition": {"conditionTypeKey": "time"},
          "endConditionValue": 3600, "targetType": {"workoutTargetTypeKey": "heart.rate.zone"},
          "targetValueOne": 60, "targetValueTwo": 138}
    p = m._planned_step(st)
    # 1 bpm over the ceiling: on target, flagged within_tolerance.
    r = m._check_step(p, {"duration": 3600, "distance": 9750, "averageHR": 139}, None)
    assert r["result"] == "en el objetivo" and r["within_tolerance"] and r["off_bpm"] == 1
    assert "length" not in r
    r = m._check_step(p, {"duration": 3600, "distance": 9750, "averageHR": 141}, None)
    assert r["result"] == "FC por encima" and r["off_bpm"] == 3
    st["endConditionValue"] = 1200                            # 20 min planned
    p = m._planned_step(st)
    r = m._check_step(p, {"duration": 1746, "distance": 5550, "averageHR": 137}, None)
    assert r["duration_pct"] == 146 and r["length"] == "más largo"
    r = m._check_step(p, {"duration": 600, "distance": 2000, "averageHR": 137}, None)
    assert r["length"] == "más corto"


def _ceiling_step(m, secs=3600, ceiling=138):
    st = {"stepType": {"stepTypeKey": "interval"}, "endCondition": {"conditionTypeKey": "time"},
          "endConditionValue": secs, "targetType": {"workoutTargetTypeKey": "heart.rate.zone"},
          "targetValueOne": 60, "targetValueTwo": ceiling}
    return m._planned_step(st)


def _hr_block(hrs, step_s=3, start="2026-12-13T14:05:00.0", pause_at=None, pause_s=0):
    t0 = m_gmt(start)
    samples, t = [], t0
    for i, h in enumerate(hrs):
        samples.append((t, float(h)))
        t += step_s + (pause_s if pause_at is not None and i == pause_at else 0)
    end = samples[-1][0]
    import datetime as _dt
    iso = lambda e: _dt.datetime.fromtimestamp(e, _dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.0")
    avg = sum(hrs) / len(hrs)
    block = {"duration": len(hrs) * step_s, "distance": 9750, "averageHR": avg,
             "startTimeGMT": start, "endTimeGMT": iso(end)}
    return block, samples


def m_gmt(s):
    import datetime as _dt
    return _dt.datetime.fromisoformat(s.split(".")[0]).replace(tzinfo=_dt.timezone.utc).timestamp()


def test_ceiling_judged_by_time_above(m):
    p = _ceiling_step(m)
    # Media 136 (bajo el techo de 138) pero 30 % del tiempo en 141: por encima.
    hrs = [134.7] * 840 + [141] * 360
    b, s = _hr_block(hrs)
    r = m._check_step(p, b, None, s)
    assert round(b["averageHR"]) == 137
    assert r["result"] == "FC por encima" and r["judged_by"] == "tiempo sobre el techo"
    assert r["hr_time"]["above_pct"] == 30
    # Media 139 (1 lpm sobre el techo) con solo 8 % del tiempo arriba: en el objetivo.
    hrs = [137] * 1100 + [162] * 100
    b, s = _hr_block(hrs)
    r = m._check_step(p, b, None, s)
    assert r["result"] == "en el objetivo" and r["hr_time"]["above_pct"] == 8
    assert r["off_bpm"] == 1
    # Todo el bloque a 139-140 (1-2 lpm sobre el techo): ruido del sensor, en el objetivo.
    b, s = _hr_block([139, 140] * 600)
    r = m._check_step(p, b, None, s)
    assert r["result"] == "en el objetivo" and r["hr_time"]["above_pct"] == 0
    # En el calentamiento la FC sube a propósito: se juzga por la media, no por el tiempo.
    st = {"stepType": {"stepTypeKey": "warmup"}, "endCondition": {"conditionTypeKey": "time"},
          "endConditionValue": 600, "targetType": {"workoutTargetTypeKey": "heart.rate.zone"},
          "targetValueOne": 60, "targetValueTwo": 135}
    b, s = _hr_block([120] * 100 + [140] * 100)
    r = m._check_step(m._planned_step(st), b, None, s)
    assert r["result"] == "en el objetivo" and "judged_by" not in r
    assert r["hr_time"]["above_pct"] == 50


def test_ceiling_time_ignores_pauses_and_falls_back_to_mean(m):
    p = _ceiling_step(m)
    # 5 min de pausa con FC alta justo antes de reanudar: la pausa no suma tiempo.
    hrs = [130] * 1000 + [150] * 200
    b, s = _hr_block(hrs, pause_at=999, pause_s=300)
    r = m._check_step(p, b, None, s)
    assert r["hr_time"]["minutes"] == pytest.approx(60, abs=0.2)
    assert r["hr_time"]["above_pct"] == 17 and r["result"] == "FC por encima"
    # Sin serie: vuelve a la media con 2 lpm de tolerancia.
    r = m._check_step(p, {"duration": 3600, "distance": 9750, "averageHR": 139}, None, None)
    assert r["result"] == "en el objetivo" and r["within_tolerance"] and "hr_time" not in r


def test_hr_range_reports_time_but_keeps_mean_rule(m):
    st = {"stepType": {"stepTypeKey": "interval"}, "endCondition": {"conditionTypeKey": "time"},
          "endConditionValue": 600, "targetType": {"workoutTargetTypeKey": "heart.rate.zone"},
          "targetValueOne": 150, "targetValueTwo": 160}
    p = m._planned_step(st)
    hrs = [140] * 60 + [155] * 140             # la FC tarda en subir al empezar la serie
    b, s = _hr_block(hrs)
    r = m._check_step(p, b, None, s)
    assert r["result"] == "en el objetivo" and r["hr_time"]["below_pct"] == 30
    assert "judged_by" not in r
