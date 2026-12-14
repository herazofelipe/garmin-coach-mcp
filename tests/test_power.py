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


def test_long_pause_cuts_the_series(m):
    t1, p1 = _series([(240, 300)])
    t2, p2 = _series([(240, 300)], t0=t1[-1] + 300)   # 5-min stop
    b = m._power_bests(t1 + t2, p1 + p2, (60, 300))
    assert b[60] == 300 and 300 not in b            # no 5-min window crosses the stop


def test_short_pause_counts_as_zero(m):
    # Urban run: 50 min at 340 W with a 60-s traffic light in the middle.
    t1, p1 = _series([(1500, 340)])
    t2, p2 = _series([(1500, 340)], t0=t1[-1] + 60)
    b = m._power_bests(t1 + t2, p1 + p2, (1200, 1800))
    assert b[1200] == 340
    assert b[1800] == pytest.approx(340 * 29 / 30, abs=2)   # the light counts as 0 W


def test_pause_never_inflates_intervals(m):
    # 5 x 3 min at 400 W with 90 s standing still between reps.
    t, p, now = [], [], 1_700_000_000.0
    for _ in range(5):
        tt, pp = _series([(180, 400)], t0=now)
        t, p, now = t + tt, p + pp, tt[-1] + 90
    b = m._power_bests(t, p, (180, 600))
    assert b[180] == 400 and b[600] < 330           # rests count as 0 W


def test_sparse_series_is_not_a_pause(m):
    # Garmin thins long runs to ~2000 points: 20-s spacing must still be continuous.
    t, p = _series([(3700, 300)], step=20.0)
    b = m._power_bests(t, p, (1800, 3600))
    assert b[1800] == 300 and b[3600] == 300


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
