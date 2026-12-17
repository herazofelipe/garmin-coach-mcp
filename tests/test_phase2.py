"""Effective VO2max, fitness monitor and running volume. Garmin is never contacted."""
from datetime import date, timedelta

import math

import pytest


# ---- effective VO2max and race predictions -------------------------------- #

def test_vdot_matches_daniels_tables(m):
    # Daniels' Running Formula: VDOT 50 runs 5 km in 19:57, 10 km 41:21, half 1:31:35,
    # marathon 3:10:49.
    assert m._vdot_from_race(5000, 19 * 60 + 57) == pytest.approx(50, abs=0.3)
    for meters, secs in ((10000, 41 * 60 + 21), (21097.5, 5495), (42195, 11449)):
        assert m._race_time(50, meters) == pytest.approx(secs, rel=0.01)


def test_race_time_is_inverse_of_vdot(m):
    t = m._race_time(45, 10000)
    assert m._vdot_from_race(10000, t) == pytest.approx(45, abs=0.05)


def test_effective_vo2_uses_swain(m):
    # 80 % of max HR -> (80 - 37.182) / 0.6463 = 66.25 % of VO2max.
    v = 200 / 60.0                               # 200 m/min
    vo2 = m._vo2_of_speed(200)
    assert m._effective_vo2(v, 152, 190) == pytest.approx(vo2 / 0.6625, abs=0.2)


def test_effective_vo2_rejects_easy_or_bad_data(m):
    assert m._effective_vo2(3.0, 110, 190) is None     # 58 % of max: Swain overstates
    assert m._effective_vo2(3.0, 200, 190) is None     # above max
    assert m._effective_vo2(None, 150, 190) is None
    assert m._effective_vo2(9.5, 130, 190) is None     # impossible value


def _run(day, mins, km, hr, aid, gap=None, race=False, vo2=None, kind="running"):
    a = {"activityId": aid, "activityName": f"run {aid}", "startTimeLocal": f"{day} 06:00:00",
         "activityType": {"typeKey": kind}, "duration": mins * 60, "distance": km * 1000,
         "averageSpeed": km * 1000 / (mins * 60), "averageHR": hr}
    if gap:
        a["avgGradeAdjustedSpeed"] = gap
    if race:
        a["eventType"] = {"typeKey": "race"}
    if vo2:
        a["vO2MaxValue"] = vo2
    return a


def test_vo2_tool(m, fake_garmin):
    today = date.fromisoformat(m._d(None))
    d = lambda k: (today - timedelta(days=k)).isoformat()
    acts = [_run(d(3), 50, 10, 150, 1, vo2=48),
            _run(d(10), 60, 11, 145, 2, gap=11000 / 3300),
            _run(d(12), 15, 3, 160, 3),                         # too short
            _run(d(5), 40, 8, 150, 4, kind="treadmill_running"),  # treadmill
            _run(d(20), 45, 10, 175, 5, race=True)]
    fake_garmin({"get_heart_rate_zones": [{"sport": "RUNNING", "maxHeartRateUsed": 190}],
                 "get_activities_by_date": acts})
    out = m.garmin_effective_vo2max(days=60)
    ids = [r["activity_id"] for r in out["runs"]]
    assert ids == ["5", "2", "1"]                              # sorted, filtered
    assert out["calibration"]["factor"] > 0 and out["calibration"]["date"] == d(20)
    assert out["vo2max_eff_now"] and out["garmin_vo2max_latest"] == 48
    p5 = out["race_predictions"][0]
    assert p5["distance"] == "5 km" and p5["seconds"] > 0
    assert m._vdot_from_race(5000, p5["seconds_without_shape"]) == pytest.approx(
        out["vo2max_eff_now"], abs=0.1)
    # Poco volumen: la forma de maratón baja la predicción, mucho más en maratón que en 5 km.
    assert out["marathon_shape"]["percent"] < 20
    mar = out["race_predictions"][3]
    assert mar["required_shape_pct"] == 100 and mar["vo2_factor"] < p5["vo2_factor"] <= 1
    assert mar["seconds"] > mar["seconds_without_shape"]
    assert p5["seconds"] >= p5["seconds_without_shape"]
    run2 = next(r for r in out["runs"] if r["activity_id"] == "2")
    assert run2["grade_adjusted"] is True


def test_vo2_tool_without_max_hr(m, fake_garmin):
    fake_garmin({"get_heart_rate_zones": [], "get_activities_by_date": []})
    assert "error" in m.garmin_effective_vo2max()


# ---- fitness monitor ------------------------------------------------------ #

def test_fitness_series_matches_dashboard_formula(m):
    end = date(2026, 3, 10)
    by = {(end - timedelta(days=k)).isoformat(): 100.0 for k in range(0, 70, 2)}
    s = m._fitness_series(by, end)
    assert s[0]["date"] == min(by) and s[-1]["date"] == end.isoformat()
    # Re-run the dashboard's loop by hand.
    seq = [r["date"] for r in s]
    seed = sum(by.get(k, 0) for k in seq[:42]) / 42
    ctl = atl = seed
    for k in seq:
        form, prev = ctl - atl, ctl
        ctl += (by.get(k, 0) - ctl) / 42
        atl += (by.get(k, 0) - atl) / 7
    assert s[-1]["fitness"] == round(ctl, 1) and s[-1]["form_pct"] == round(form / prev * 100, 1)


def test_monotony_and_strain(m):
    mono, strain = m._monotony([100, 0, 100, 0, 100, 0, 100])
    mean = 400 / 7
    sd = (sum((x - mean) ** 2 for x in [100, 0, 100, 0, 100, 0, 100]) / 7) ** 0.5
    assert mono == round(mean / sd, 2) == 1.15
    assert strain == round(400 * mean / sd)
    assert m._monotony([50] * 7) == (None, None)


def test_fitness_tool(m, fake_garmin):
    today = date.fromisoformat(m._d(None))
    acts = [{"startTimeLocal": f"{today - timedelta(days=k)} 07:00:00",
             "activityTrainingLoad": 80 + (k % 3) * 20} for k in range(0, 200)]
    acts.append({"startTimeLocal": f"{today} 18:00:00", "activityTrainingLoad": 50})
    status = {"mostRecentTrainingStatus": {"latestTrainingStatusData": {"d1": {
        "primaryTrainingDevice": True, "trainingStatusFeedbackPhrase": "PRODUCTIVE_1",
        "acuteTrainingLoadDTO": {"dailyTrainingLoadAcute": 396, "minTrainingLoadChronic": 229,
                                 "maxTrainingLoadChronic": 429,
                                 "dailyAcuteChronicWorkloadRatio": 1.3,
                                 "acwrStatus": "OPTIMAL"}}}}}
    fake_garmin({"get_activities_by_date": acts, "get_training_status": status})
    out = m.garmin_fitness_monitor(days=28, include_series=True)
    assert out["date"] == today.isoformat()
    assert out["series"][-1]["load"] > 100                   # two activities on the same day
    assert "acwr" not in out and "form_zone" not in out       # veredicto: el de Garmin
    g = out["garmin_load"]
    assert g["load_ratio"] == 1.3 and g["acute_vs_range"] == "óptimo"
    assert out["trend"]["form_pct"] is not None and out["monotony_7d"] is not None
    assert 4 <= len(out["weekly"]) <= 6
    w = out["weekly"][-1]                                     # mismo momento: cierre del día
    assert w["form_pct"] == round((w["fitness"] - w["fatigue"]) / w["fitness"] * 100, 1)


# ---- running volume ------------------------------------------------------- #

def test_volume_tool(m, fake_garmin, monkeypatch):
    monkeypatch.setattr(m, "_d", lambda v: "2026-03-15")
    acts = [{"startTimeLocal": "2026-03-14 06:00:00", "distance": 10000},
            {"startTimeLocal": "2026-03-01 06:00:00", "distance": 8000},
            {"startTimeLocal": "2026-01-05 06:00:00", "distance": 12000},
            {"startTimeLocal": "2025-03-10 06:00:00", "distance": 5000},
            {"startTimeLocal": "2025-06-10 06:00:00", "distance": 20000},
            {"startTimeLocal": "2024-02-29 06:00:00", "distance": 7000}]
    fake_garmin({"get_activities_by_date": acts})
    out = m.garmin_running_volume(years=3)
    assert out["rolling"]["km_7d"] == 10 and out["rolling"]["km_28d"] == 18
    assert out["rolling"]["km_365d"] == 50          # 2025-03-10 is outside
    y = {r["year"]: r for r in out["years"]}
    assert set(y) == {2024, 2025, 2026}
    assert y[2026]["km_to_date"] == 30 and y[2025]["km_to_date"] == 5
    assert y[2025]["km_total"] == 25 and y[2025]["km_by_month"][5] == 20
    assert out["diff_vs_last_year_to_date_km"] == 25
    assert y[2026]["cumulative_weekly"][-1]["km"] == 30
    assert len(out["last_12_weeks"]) == 12 and out["last_12_weeks"][-1]["km"] == 10


def test_shape_factor_like_runalyze(m):
    assert m._shape_factor(42.195, 100) == pytest.approx(1.0, abs=0.01)
    assert m._shape_factor(42.195, 28) == pytest.approx(0.6 + 0.4 * 0.28, abs=0.01)
    assert m._shape_factor(21.0975, 0) == pytest.approx(0.6 + 0.4 * (1 - 0.425), abs=0.01)
    assert m._shape_factor(10, 50) == 1.0                    # 10 km pide ~17 %
    assert m._shape_factor(100, 0) == pytest.approx(0.6)     # nunca baja de 0,6


def test_marathon_shape_week_and_long_parts(m):
    end = date(2026, 12, 14)
    d = lambda k: (end - timedelta(days=k)).isoformat()
    target_week = 45 ** 1.135                                # ~75 km por semana con VO2 45
    daily = [_run(d(k), 60, target_week / 7, 140, 100 + k) for k in range(182)]
    shape = m._marathon_shape(daily, 45, end)
    assert shape["target_week_km"] == 75 and shape["target_long_run_km"] == 29
    assert shape["week_part_pct"] == pytest.approx(100, abs=1)
    assert shape["long_part_pct"] == 0 and shape["long_runs_70d"] == 0
    longs = [_run(d(k), 170, math.log(45 / 4) * 12, 140, 900 + k) for k in range(0, 70, 7)]
    shape2 = m._marathon_shape(longs, 45, end)
    # 10 tiradas de la distancia de referencia: 2·10 - 2/70·(0+7+…+63) = 11 puntos -> 110 %.
    assert shape2["long_part_pct"] == pytest.approx(110, abs=1)
    old = [_run(d(200), 60, 30, 140, 1)]                     # fuera de las dos ventanas
    assert m._marathon_shape(old, 45, end)["percent"] == 0


def test_volume_skips_years_before_first_run(m, fake_garmin):
    fake_garmin({"get_activities_by_date": [
        {"startTimeLocal": "2026-03-01 06:00:00", "distance": 8000}]})
    out = m.garmin_running_volume(years=3)
    assert [r["year"] for r in out["years"]] == [2026]
    assert out["diff_vs_last_year_to_date_km"] is None
