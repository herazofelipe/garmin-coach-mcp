"""Core behaviour: tools, skills, tasks, HRV analysis. Garmin is mocked."""
import asyncio
import json
import math
import os
import random
from datetime import date, timedelta

import pytest
from fastmcp import Client

from conftest import ROOT

SNAPSHOT = ROOT / "tests" / "tool_schemas.json"


def _tools(m):
    async def run():
        async with Client(m.mcp) as c:
            return await c.list_tools()
    return asyncio.run(run())


def test_tool_parameters_match_snapshot(m):
    """Any change to tool names or parameters shows up here: after an intended change,
    regenerate with UPDATE_SNAPSHOT=1 and refresh the connector in claude.ai."""
    current = {t.name: t.input_schema for t in _tools(m)}
    if os.environ.get("UPDATE_SNAPSHOT") == "1" or not SNAPSHOT.exists():
        SNAPSHOT.write_text(json.dumps(current, indent=1, sort_keys=True, ensure_ascii=False) + "\n")
    assert current == json.loads(SNAPSHOT.read_text())


def test_no_tool_exposes_a_context_parameter(m):
    for t in _tools(m):
        assert "ctx" not in (t.input_schema or {}).get("properties", {}), t.name


def test_slow_tools_support_background_tasks(m):
    async def modes():
        return {n: (await m.mcp.get_tool(n)).task_config.mode
                for n in ("garmin_get_trend", "garmin_get_readiness_range", "garmin_hrv_analysis")}
    assert set(asyncio.run(modes()).values()) == {"optional"}


def test_published_skills_are_valid_and_match_digest(m):
    import hashlib

    from fastmcp.skills import SkillsClientExtension

    async def run():
        async with Client(m.mcp, extensions=[SkillsClientExtension()]) as c:
            listing = await c.list_skills_mcp()
            out = []
            for sk in listing.skills:
                body = (await c.read_resource(sk.uri))[0].text
                out.append((sk, body))
            return out

    skills = asyncio.run(run())
    assert skills
    for sk, body in skills:
        digest = "sha256:" + hashlib.sha256(body.encode()).hexdigest()
        assert sk.resources[0].digest == digest
        assert body.startswith("---\nname: ")


def test_coach_guide_tool_matches_skill_when_present(m):
    coach = ROOT / "skills" / "garmin-run-coach" / "SKILL.md"
    names = {t.name for t in _tools(m)}
    if not coach.exists():
        assert "garmin_coach_guide" not in names
        return
    out = m.garmin_coach_guide()
    assert "name: garmin-run-coach" not in out["text"]          # frontmatter stripped
    assert out["text"].strip() in coach.read_text()
    assert m.garmin_coach_guide(section="planning")["text"].startswith("## Appendix - Planning")


# --------------------------------------------------------------------------- #
# HRV analysis against the runner's own range (synthetic nights)
# --------------------------------------------------------------------------- #
END = date(2026, 11, 24)
_rnd = random.Random(7)
_n1 = {(END - timedelta(days=i)).isoformat(): _rnd.gauss(0, 1) for i in range(200)}
_n2 = {(END - timedelta(days=i)).isoformat(): _rnd.gauss(0, 1) for i in range(200)}


def _back(d):
    return (END - d).days


def _hrv(d):
    return 55 * math.exp(0.10 * _n1[d.isoformat()])


def _hr(d):
    return 50 - 1.5 * _n1[d.isoformat()] + 0.5 * _n2[d.isoformat()]


SCENARIOS = {
    "estable": (_hrv, _hr, ("estable", "inestable")),
    "fatiga": (lambda d: _hrv(d) * (0.78 if _back(d) < 7 else 1), _hr, ("fatiga_acumulada",)),
    "estres": (lambda d: _hrv(d) * (0.75 if _back(d) < 7 else 1),
               lambda d: _hr(d) + (6 if _back(d) < 7 else 0), ("estres_grande",)),
    "saturacion": (lambda d: 48 * math.exp(0.05 * _n2[d.isoformat()]) if _back(d) < 21 else _hrv(d),
                   lambda d: 45 + 0.8 * _n1[d.isoformat()] if _back(d) < 21 else _hr(d),
                   ("saturacion_o_fatiga",)),
    "alta": (lambda d: _hrv(d) * (1.3 if _back(d) < 7 else 1),
             lambda d: _hr(d) - (5 if _back(d) < 7 else 0), ("vfc_anormalmente_alta",)),
    "pocos_datos": (lambda d: _hrv(d) if _back(d) < 12 else None, _hr, ("sin_vfc",)),
    "sin_vfc": (lambda d: None, _hr, ("sin_vfc",)),
}


def _days(a, b):
    d = date.fromisoformat(a)
    while d <= date.fromisoformat(b):
        yield d
        d += timedelta(days=1)


@pytest.mark.parametrize("name", list(SCENARIOS))
def test_hrv_patterns(m, fake_garmin, name):
    hrv_fn, hr_fn, expected = SCENARIOS[name]

    def hrv_range(a, b):
        return {"hrvSummaries": [{"calendarDate": d.isoformat(), "lastNightAvg": round(v)}
                                 for d in _days(a, b) if (v := hrv_fn(d)) is not None]}

    fake_garmin({
        "get_hrv_data_range": hrv_range,
        "get_rhr_daily": lambda a, b: [{"calendarDate": d.isoformat(), "value": round(hr_fn(d))}
                                       for d in _days(a, b)],
        "get_hrv_data": {}, "get_rhr_day": {},
    })
    r = m.garmin_hrv_analysis(END.isoformat())
    assert "error" not in r, r
    assert r["pattern"] in expected
    assert r["disclaimer"]


def test_trend_runs_as_background_task(m, fake_garmin):
    from fastmcp_tasks import call_tool_task

    fake_garmin({"get_hrv_data_range": lambda a, b: {"hrvSummaries": [
        {"calendarDate": d.isoformat(), "lastNightAvg": 40} for d in _days(a, b)]}})
    args = {"metric": "hrv", "start_date": "2026-09-01", "end_date": "2026-10-30"}

    async def run():
        async with Client(m.mcp) as c:
            plain = (await c.call_tool("garmin_get_trend", args)).structured_content
            task = await call_tool_task(c, "garmin_get_trend", args)
            done = (await task.result()).structured_content
            return plain, done

    plain, done = asyncio.run(run())
    assert plain["count"] == done["count"] == 60


def test_activity_analysis_keeps_all_garmin_stats(m, fake_garmin):
    """The compact format must not drop what Garmin Connect shows in Statistics
    (the left/right ground contact balance was lost once this way)."""
    summary = {"activityId": 1, "activityName": "Cinta", "activityTypeDTO": {"typeKey": "treadmill_running"},
               "summaryDTO": {"duration": 3600, "movingDuration": 3500, "distance": 9800, "averageSpeed": 2.72,
                              "averageHR": 140, "maxHR": 165, "averageRunCadence": 147, "maxRunCadence": 226,
                              "strideLength": 110.4, "verticalRatio": 9.0, "verticalOscillation": 9.6,
                              "groundContactTime": 260, "avgGroundContactBalance": 49.3,
                              "avgRespirationRate": 31.6, "differenceBodyBattery": -14,
                              "trainingEffectLabel": "THRESHOLD", "activityTrainingLoad": 151.2,
                              "avgSomeNewPowerMetric": 3.14159}}
    lap = {"lapIndex": 1, "duration": 600, "distance": 2100, "averageRunCadence": 166,
           "strideLength": 124, "groundContactTime": 239, "groundContactBalanceLeft": 4930,
           "verticalOscillation": 9.1, "verticalRatio": 7.4}
    fake_garmin({"get_activity": summary, "get_activity_splits": {"lapDTOs": [lap]},
                 "get_activity_typed_splits": {"splits": [{**lap, "type": "INTERVAL_ACTIVE"}]},
                 "get_activity_hr_in_timezones": [], "get_activity_power_in_timezones": []})
    r = m.garmin_get_activity_analysis("1")
    rd = r["stats"]["running_dynamics"]
    assert rd["gct_balance"] == {"left_pct": 49.3, "right_pct": 50.7}
    assert (rd["avg_cadence_spm"], rd["max_cadence_spm"], rd["stride_m"]) == (147, 226, 1.1)
    assert (rd["vertical_ratio_pct"], rd["vertical_osc_cm"], rd["gct_ms"]) == (9.0, 9.6, 260)
    assert r["stats"]["respiration"]["avg_brpm"] == 32
    assert r["stats"]["body_battery"]["impact"] == -14
    assert r["stats"]["other_garmin_fields"] == {"avgSomeNewPowerMetric": 3.14}
    assert r["summary"]["gct_balance"] == {"left_pct": 49.3, "right_pct": 50.7}
    for part in (r["laps"][0], r["blocks"][0]):
        assert part["gct_balance"] == {"left_pct": 49.3, "right_pct": 50.7}
        assert (part["vertical_osc_cm"], part["vertical_ratio_pct"]) == (9.1, 7.4)


def test_activity_list_carries_training_load(m, fake_garmin):
    """The dashboard's fitness/fatigue curve needs Garmin's load for every activity."""
    fake_garmin({"get_activities_by_date": [
        {"activityId": 7, "activityName": "Rodaje", "activityType": {"typeKey": "running"},
         "startTimeLocal": "2026-12-01 06:00:00", "distance": 8000, "duration": 2700,
         "activityTrainingLoad": 84.6}]})
    r = m.garmin_get_activities_by_date("2026-12-01", "2026-12-01")
    assert r["activities"][0]["training_load"] == 84.6


def test_hrv_reference_shift_case_2026_12_08(m, fake_garmin):
    """Real case: resting HR 47-49 from March to August, 52.6-53 in September-October
    (back at altitude, vaccines, return to training), 49 again now. Against a reference
    window that sits on the atypical weeks, the normal 49 looks 'below' and used to give
    vfc_normalizada_baja (fatigue). With the 180-day reference it must not."""
    end = date(2026, 12, 8)
    rnd = random.Random(11)
    noise = {(end - timedelta(days=i)).isoformat(): (rnd.gauss(0, 1), rnd.gauss(0, 1))
             for i in range(260)}

    def back(d):
        return (end - d).days

    def rhr(d):
        a, b = noise[d.isoformat()]
        k = back(d)
        if k <= 37:                       # November-December: back to his normal
            return 49 + 0.5 * a
        if k <= 99:                       # September-October: atypical
            return 52.8 + 0.3 * a
        return 48 + 0.6 * a               # March-August: usual level

    def hrv(d):
        a, b = noise[d.isoformat()]
        return 45 * math.exp(0.08 * b)

    fake_garmin({
        "get_hrv_data_range": lambda a, b: {"hrvSummaries": [
            {"calendarDate": d.isoformat(), "lastNightAvg": round(hrv(d))} for d in _days(a, b)]},
        "get_rhr_daily": lambda a, b: [{"calendarDate": d.isoformat(), "value": round(rhr(d))}
                                       for d in _days(a, b)],
        "get_hrv_data": {}, "get_rhr_day": {},
    })
    short = m.garmin_hrv_analysis(end.isoformat(), reference_days=60)
    assert "error" not in short, short
    assert short["resting_hr"]["status"] == "below"          # the trap the old version fell in
    assert short["reference_shift"] is True
    assert short["pattern"] not in ("vfc_normalizada_baja", "saturacion_o_fatiga", "fatiga_acumulada")

    r = m.garmin_hrv_analysis(end.isoformat())                # default: 90-day reference
    assert "error" not in r, r
    assert r["hrv"]["reference_days"] == 90
    assert r["pattern"] in ("estable", "inestable") or r["reference_shift"] is True
    assert r["pattern"] not in ("vfc_normalizada_baja", "saturacion_o_fatiga", "fatiga_acumulada")
    assert r["reference"]["resting_hr_long_term_mean"] is not None


def test_hrv_reference_days_is_bounded(m, fake_garmin):
    fake_garmin({"get_hrv_data_range": {"hrvSummaries": []}, "get_rhr_daily": []})
    assert "error" in m.garmin_hrv_analysis("2026-12-08", reference_days=10)
    assert "error" in m.garmin_hrv_analysis("2026-12-08", reference_days=400)


def test_hrv_above_short_range_but_normal_long_term_is_not_high(m, fake_garmin):
    """Real case 2026-12-08: weeks of low HRV pulled the short range down; a 7-day HRV
    back at its long-term level then read as 'above' (vfc_alta_estable)."""
    end = date(2026, 12, 8)
    rnd = random.Random(5)
    noise = {(end - timedelta(days=i)).isoformat(): rnd.gauss(0, 1) for i in range(260)}

    def hrv(d):
        k = (end - d).days
        base = 42 if k <= 6 else 36 if k <= 80 else 44     # low weeks, then back to usual
        return base * math.exp(0.04 * noise[d.isoformat()])

    fake_garmin({
        "get_hrv_data_range": lambda a, b: {"hrvSummaries": [
            {"calendarDate": d.isoformat(), "lastNightAvg": round(hrv(d))} for d in _days(a, b)]},
        "get_rhr_daily": lambda a, b: [{"calendarDate": d.isoformat(), "value": 50}
                                       for d in _days(a, b)],
        "get_hrv_data": {}, "get_rhr_day": {},
    })
    r = m.garmin_hrv_analysis(end.isoformat())
    assert "error" not in r, r
    assert r["hrv"]["status"] == "above" and r["reference"]["hrv_vs_long_term"] != "above"
    assert r["reference_shift"] is True
    assert r["pattern"] in ("estable", "inestable")


def test_dynamics_reports_garmin_performance_condition(m, fake_garmin):
    rows = []
    for k in range(0, 3600, 10):
        pc = None if k < 600 else (103 if k < 1800 else 101 if k < 3000 else 98)  # 100 + value
        rows.append({"metrics": [140, 3.0, k, pc]})
    details = {"metricDescriptors": [
        {"key": "directHeartRate", "metricsIndex": 0}, {"key": "directSpeed", "metricsIndex": 1},
        {"key": "sumElapsedDuration", "metricsIndex": 2},
        {"key": "directPerformanceCondition", "metricsIndex": 3}],
        "activityDetailMetrics": rows}
    fake_garmin({"get_activity_details": details, "get_activity_typed_splits": {"splits": []}})
    pc = m.garmin_get_activity_dynamics("1")["performance_condition"]
    assert (pc["first"], pc["end"], pc["change"]) == (3, -2, -5)
    assert pc["first_at_min"] == 10.0


def _break_backend(fake_garmin, recent_load):
    hrv_fn, hr_fn, _ = SCENARIOS["estres"]
    acts = []
    for k in range(56):
        d = END - timedelta(days=k)
        if k % 2 == 0:
            acts.append({"activityId": k, "activityType": {"typeKey": "running"},
                         "startTimeLocal": f"{d.isoformat()} 06:00:00", "distance": 10000,
                         "activityTrainingLoad": recent_load if k < 14 else 100})
    fake_garmin({
        "get_hrv_data_range": lambda a, b: {"hrvSummaries": [
            {"calendarDate": d.isoformat(), "lastNightAvg": round(hrv_fn(d))} for d in _days(a, b)]},
        "get_rhr_daily": lambda a, b: [{"calendarDate": d.isoformat(), "value": round(hr_fn(d))}
                                       for d in _days(a, b)],
        "get_hrv_data": {}, "get_rhr_day": {},
        "get_activities_by_date": lambda a, b, t=None: acts,
    })


def test_hrv_after_training_break_reads_as_detraining(m, fake_garmin):
    """Same rule as the dashboard and the skill: low HRV / high resting HR after two weeks at
    under half the usual load is detraining, not a stressor."""
    _break_backend(fake_garmin, recent_load=20)
    r = m.garmin_hrv_analysis(END.isoformat())
    assert r["pattern"] == "estres_grande"
    assert r["training_break"]["active"] and r["training_break"]["applies"]
    assert r["training_break"]["ratio"] == 0.2
    assert r["intensity_today"] == "retoma progresiva"


def test_hrv_without_break_keeps_stress_reading(m, fake_garmin):
    _break_backend(fake_garmin, recent_load=100)
    r = m.garmin_hrv_analysis(END.isoformat())
    assert r["pattern"] == "estres_grande"
    assert r["training_break"]["active"] is False
    assert r["intensity_today"] == "solo suave o descanso"


def _device_backend(fake_garmin, factor, nights_new, skin=None):
    """Same runner; a new sensor from END - nights_new + 1 that reads HRV x factor."""
    cut = END - timedelta(days=nights_new - 1)

    def hrv(d):
        return _hrv(d) * (factor if d >= cut else 1.0)

    def sleep(iso):
        if skin is None:
            raise RuntimeError("no skin")
        return {"dailySleepDTO": {"avgSkinTempDeviationC": skin(iso)}}

    fake_garmin({
        "get_hrv_data_range": lambda a, b: {"hrvSummaries": [
            {"calendarDate": d.isoformat(), "lastNightAvg": round(hrv(d))} for d in _days(a, b)]},
        "get_rhr_daily": lambda a, b: [{"calendarDate": d.isoformat(), "value": round(_hr(d))}
                                       for d in _days(a, b)],
        "get_hrv_data": {}, "get_rhr_day": {}, "get_sleep_data": sleep,
    })
    return cut


def test_device_change_with_step_rebuilds_range(m, fake_garmin):
    cut = _device_backend(fake_garmin, factor=0.75, nights_new=30)
    r = m.garmin_hrv_analysis(END.isoformat(), device_change=cut.isoformat())
    dc = r["device_change"]
    assert dc["step"] and dc["range_rebuilt"] and dc["nights_with_new_device"] == 30
    assert r["hrv"]["nights_in_reference"] == 30          # only the new sensor's nights
    assert r["hrv"]["status"] == "within"                 # not read as fatigue
    assert r["pattern"] != "fatiga_acumulada"


def test_device_change_in_transition_keeps_range_and_warns(m, fake_garmin):
    cut = _device_backend(fake_garmin, factor=0.75, nights_new=5)
    r = m.garmin_hrv_analysis(END.isoformat(), device_change=cut.isoformat())
    dc = r["device_change"]
    assert dc["in_transition"] and not dc["range_rebuilt"]
    if r["pattern"] not in ("estable", "sin_vfc"):
        assert "Transición de sensor" in r["advice"]


def test_device_change_same_sensor_keeps_range(m, fake_garmin, monkeypatch):
    cut = _device_backend(fake_garmin, factor=1.0, nights_new=30)
    monkeypatch.setenv("GARMIN_DEVICE_CHANGE", cut.isoformat())   # read from the environment
    r = m.garmin_hrv_analysis(END.isoformat())
    assert r["device_change"]["step"] is False and not r["device_change"]["range_rebuilt"]


def test_skin_temperature_flag_against_own_nights(m, fake_garmin):
    last = END.isoformat()
    _device_backend(fake_garmin, factor=1.0, nights_new=200,
                    skin=lambda iso: 1.2 if iso == last else _rnd.gauss(0, 0.15))
    r = m.garmin_hrv_analysis(last)
    assert r["skin_temp"]["high"] is True and "síntomas" in r["advice"]
    t = m.garmin_get_skin_temperature(end_date=last)
    assert t["last_night_vs_usual"]["high"] is True and "alert" in t


def test_no_skin_sensor_is_harmless(m, fake_garmin):
    _device_backend(fake_garmin, factor=1.0, nights_new=200)
    r = m.garmin_hrv_analysis(END.isoformat())
    assert r["skin_temp"] is None and r["device_change"] is None


def test_dynamics_window_uses_timer_minutes_of_active_blocks(m, fake_garmin):
    # Two active blocks of 30 and 20 timer minutes with a 5-min stop inside the first one
    # (wall clock 35 min): the window is 50 min, not 55.
    rows = [{"metrics": [140, 3.0, k]} for k in range(0, 3600, 10)]
    details = {"metricDescriptors": [
        {"key": "directHeartRate", "metricsIndex": 0}, {"key": "directSpeed", "metricsIndex": 1},
        {"key": "sumElapsedDuration", "metricsIndex": 2}],
        "activityDetailMetrics": rows}
    splits = [{"type": "INTERVAL_WARMUP", "startTimeGMT": "2026-12-13T13:00:00.0",
               "endTimeGMT": "2026-12-13T13:05:00.0", "duration": 300},
              {"type": "INTERVAL_ACTIVE", "startTimeGMT": "2026-12-13T13:05:00.0",
               "endTimeGMT": "2026-12-13T13:40:00.0", "duration": 1800},
              {"type": "INTERVAL_ACTIVE", "startTimeGMT": "2026-12-13T13:40:00.0",
               "endTimeGMT": "2026-12-13T14:00:00.0", "duration": 1200}]
    fake_garmin({"get_activity_details": details,
                 "get_activity_typed_splits": {"splits": splits}})
    out = m.garmin_get_activity_dynamics("1")
    assert out["analysis_window"].endswith("50.0 min")
    assert "progresivo" in out["decoupling_note"]


def test_readme_tool_count_matches_the_server():
    import json
    import re
    from conftest import ROOT
    tools = json.loads((ROOT / "tests" / "tool_schemas.json").read_text())
    shown = re.search(r"^## Tools \((\d+)\)", (ROOT / "README.md").read_text(), re.M)
    assert shown and int(shown.group(1)) == len(tools)
