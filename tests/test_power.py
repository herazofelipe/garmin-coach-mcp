"""Running power curve and critical power. Garmin is never contacted."""
import pytest


def _series(blocks, step=3.0, t0=1_700_000_000.0):
    """blocks: [(seconds, watts), ...] -> (t, p) sampled every `step` s."""
    t, p, now = [], [], t0
    for secs, w in blocks:
        n = int(secs / step)
        for _ in range(n):
            t.append(now)
            p.append(w)
            now += step
    return t, p


def test_bests_take_the_hardest_window(m):
    t, p = _series([(600, 250), (300, 400), (600, 250)])
    b = m._power_bests(t, p, (60, 300, 600))
    assert b[60] == 400 and b[300] == pytest.approx(400, abs=3)
    assert 300 < b[600] < 330                       # 5 min at 400 + 5 min at 250


def test_pause_cuts_the_series(m):
    t1, p1 = _series([(240, 300)])
    t2, p2 = _series([(240, 300)], t0=t1[-1] + 120)   # 2-min pause
    b = m._power_bests(t1 + t2, p1 + p2, (60, 300))
    assert b[60] == 300 and 300 not in b            # no 5-min window crosses the pause


def test_bad_values_are_ignored(m):
    t, p = _series([(300, 300)])
    p[10] = 9999
    p[11] = None
    assert m._power_bests(t, p, (60,))[60] == 300


def test_critical_power_from_two_parameter_model(m):
    cp, wp = 300.0, 20000.0
    bests = {d: round(cp + wp / d) for d in (180, 300, 600, 1200)}
    out = m._critical_power({**bests, 60: 999, 3600: 280})
    assert abs(out["cp_w"] - 300) <= 2 and abs(out["w_prime_kj"] - 20) <= 0.5
    assert out["from_durations"] == ["3 min", "5 min", "10 min", "20 min"]
    assert m._critical_power({180: 380, 300: 360}) is None   # under 3 points


def test_power_curve_tool(m, fake_garmin):
    m._power_cache.clear()
    from datetime import date, timedelta
    today = date.today()
    recent = (today - timedelta(days=3)).isoformat()
    old = (today - timedelta(days=60)).isoformat()
    acts = [
        {"activityId": 1, "activityType": {"typeKey": "running"}, "avgPower": 300,
         "startTimeLocal": recent + " 07:00:00", "activityName": "Umbral"},
        {"activityId": 2, "activityType": {"typeKey": "running"}, "avgPower": 280,
         "startTimeLocal": old + " 07:00:00", "activityName": "Largo"},
        {"activityId": 3, "activityType": {"typeKey": "treadmill_running"}, "avgPower": 320,
         "startTimeLocal": recent + " 18:00:00", "activityName": "Cinta"},
        {"activityId": 4, "activityType": {"typeKey": "running"},
         "startTimeLocal": recent + " 06:00:00", "activityName": "Sin potencia"},
    ]
    series = {"1": _series([(300, 250), (1200, 330), (300, 250)]),
              "2": _series([(3700, 290)])}

    def details(aid, *a):
        t, p = series[aid]
        return {"metricDescriptors": [{"key": "directTimestamp", "metricsIndex": 0},
                                      {"key": "directPower", "metricsIndex": 1}],
                "activityDetailMetrics": [{"metrics": [x * 1000, w]} for x, w in zip(t, p)]}
    calls = fake_garmin({"get_activities_by_date": acts, "get_activity_details": details})
    r = m.garmin_power_curve(days=90)
    assert r["runs_with_power"] == 2 and r["skipped"] == {"sin_potencia": 1, "cinta": 1}
    by = {c["seconds"]: c for c in r["curve"]}
    assert by[1200]["best_w"] == 330 and by[1200]["activity_id"] == "1"
    assert by[3600]["best_w"] == 290 and by[3600]["activity_id"] == "2"
    tr = {x["duration"]: x for x in r["last_6_weeks_vs_before"]}
    assert tr["20 min"]["last_6_weeks_w"] == 330 and tr["20 min"]["before_w"] == 290
    n = len([c for c in calls if c[0] == "get_activity_details"])
    m.garmin_power_curve(days=90)                  # second call: cached per activity
    assert len([c for c in calls if c[0] == "get_activity_details"]) == n
