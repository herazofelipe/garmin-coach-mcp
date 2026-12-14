"""Best efforts and quality sessions. Garmin is never contacted."""
from datetime import date, timedelta

import pytest


def _run(blocks, step=2.0):
    """blocks: [(seconds, m/s), ...] -> (cumulative distance m, elapsed s)."""
    dist, tim, d, t = [0.0], [0.0], 0.0, 0.0
    for secs, v in blocks:
        for _ in range(int(secs / step)):
            t += step
            d += v * step
            dist.append(d)
            tim.append(t)
    return dist, tim


def _details(dist, tim):
    return {"metricDescriptors": [{"key": "sumDistance", "metricsIndex": 0},
                                  {"key": "sumElapsedDuration", "metricsIndex": 1},
                                  {"key": "directHeartRate", "metricsIndex": 2}],
            "activityDetailMetrics": [{"metrics": [d, t, 150]} for d, t in zip(dist, tim)]}


# ---- best efforts -------------------------------------------------------- #

def test_fast_block_inside_a_slow_run(m):
    # 10 min easy at 3 m/s, 1 km at 4 m/s (250 s), 10 min easy.
    dist, tim = _run([(600, 3.0), (250, 4.0), (600, 3.0)])
    b = m._best_efforts(dist, tim)
    assert b[1000] == pytest.approx(250, abs=1)
    assert b[400] == pytest.approx(100, abs=1)
    assert 5000 not in b                              # run is only ~4.6 km


def test_interpolates_between_sparse_samples(m):
    # Garmin thins long runs: 10-s spacing must still give the exact 5 km time.
    dist, tim = _run([(1800, 3.5)], step=10.0)
    b = m._best_efforts(dist, tim)
    assert b[5000] == pytest.approx(5000 / 3.5, abs=0.5)


def test_gps_jump_is_ignored(m):
    dist, tim = _run([(600, 3.0)])
    jump = [x + (300 if k >= 150 else 0) for k, x in enumerate(dist)]   # +300 m in 2 s
    b = m._best_efforts(jump, tim)
    assert b[400] == pytest.approx(400 / 3.0, abs=1)  # no window across the jump wins


def test_standing_still_makes_it_slower_not_faster(m):
    d1, t1 = _run([(300, 4.0)])
    d2, t2 = _run([(300, 4.0)])
    dist = d1 + [d1[-1] + x for x in d2[1:]]
    tim = t1 + [t1[-1] + 60 + x for x in t2[1:]]      # 60 s stopped, clock running
    b = m._best_efforts(dist, tim)
    assert b[1000] == pytest.approx(250, abs=1)       # a clean km exists on one side
    assert b[1609.344] == pytest.approx(1609.344 / 4 + 60, abs=2)   # mile crosses the stop


def test_series_reads_elapsed_and_skips_bad_rows(m):
    dist, tim = _run([(400, 3.0)])
    det = _details(dist, tim)
    det["activityDetailMetrics"][5]["metrics"][0] = None
    det["activityDetailMetrics"][6]["metrics"][0] = -5.0     # goes backwards
    d, t = m._dist_time_series(det)
    assert len(d) == len(dist) - 2 and d == sorted(d)


def test_auto_pause_counts_so_reps_are_not_joined(m):
    # 2 x 1 km at 4 m/s with a 120-s auto-pause between them: the timer skips the pause,
    # elapsed time does not. The 2 km mark must include the stop.
    d1, t1 = _run([(250, 4.0)])
    d2, t2 = _run([(250, 4.0)])
    dist = d1 + [d1[-1] + x for x in d2[1:]]
    elapsed = t1 + [t1[-1] + 120 + x for x in t2[1:]]
    timer = t1 + [t1[-1] + x for x in t2[1:]]
    det = {"metricDescriptors": [{"key": "sumDistance", "metricsIndex": 0},
                                 {"key": "sumDuration", "metricsIndex": 1},
                                 {"key": "sumElapsedDuration", "metricsIndex": 2}],
           "activityDetailMetrics": [{"metrics": [d, a, b]}
                                     for d, a, b in zip(dist, timer, elapsed)]}
    d, t = m._dist_time_series(det)
    b = m._best_efforts(d, t)
    assert b[1000] == pytest.approx(250, abs=1)
    assert b[1609.344] == pytest.approx(1609.344 / 4 + 120, abs=2)


def test_clock_format(m):
    assert m._clock(95) == "1:35" and m._clock(3725.4) == "1:02:05"


def test_tool_ranks_one_mark_per_activity(m, fake_garmin, monkeypatch):
    monkeypatch.setattr(m, "_effort_cache", {})
    today = date.fromisoformat(m._d(None))
    acts = [
        {"activityId": 1, "activityName": "Series", "startTimeLocal":
         f"{today - timedelta(days=3)} 06:00:00", "activityType": {"typeKey": "running"},
         "distance": 8000, "averageSpeed": 3.3, "trainingEffectLabel": "VO2MAX"},
        {"activityId": 2, "activityName": "Rodaje", "startTimeLocal":
         f"{today - timedelta(days=60)} 06:00:00", "activityType": {"typeKey": "running"},
         "distance": 10000, "averageSpeed": 3.0},
        {"activityId": 3, "activityName": "Cinta", "startTimeLocal":
         f"{today - timedelta(days=5)} 06:00:00",
         "activityType": {"typeKey": "treadmill_running"}, "distance": 5000},
    ]
    fast = _details(*_run([(600, 3.0), (250, 4.0), (600, 3.0)]))
    easy = _details(*_run([(3400, 3.0)]))
    calls = fake_garmin({"get_activities_by_date": acts,
                         "get_activity_details": lambda aid, *a: fast if aid == "1" else easy})
    out = m.garmin_best_efforts(days=90)
    assert out["runs_in_period"] == 2                  # treadmill left out
    km = next(r for r in out["best_efforts"] if r["meters"] == 1000)
    assert km["activity_id"] == "1" and km["time"] == "4:10"
    assert len(km["top_3"]) == 1 and km["top_3"][0]["activity_id"] == "2"
    assert km["change_s"] < 0                           # faster in the last 6 weeks
    assert {c[1][0] for c in calls if c[0] == "get_activity_details"} == {"1", "2"}


def test_tool_single_activity(m, fake_garmin, monkeypatch):
    monkeypatch.setattr(m, "_effort_cache", {})
    fake_garmin({"get_activity_details": _details(*_run([(1300, 4.0)]))})
    out = m.garmin_best_efforts(activity_id="42")
    labels = [r["distance"] for r in out["best_efforts"]]
    assert labels == ["400 m", "1 km", "1 milla", "3 km", "5 km"]
    assert m.garmin_best_efforts(activity_id="12; rm")["error"]


def test_pick_runs_prefers_races_and_hard_sessions(m):
    acts = [{"activityId": i, "averageSpeed": 3.0, "distance": 5000,
             "startTimeLocal": f"2026-01-{i:02d}"} for i in range(1, 21)]
    acts[4]["eventType"] = {"typeKey": "race"}
    acts[9]["trainingEffectLabel"] = "VO2MAX"
    picked = [a["activityId"] for a in m._pick_effort_runs(acts, 5)]
    assert picked[:2] == [5, 10] and len(picked) == 5


# ---- quality sessions ---------------------------------------------------- #

def _act(day, mins, km, zones=None, label=None, ana=None, race=False, aid=1):
    a = {"activityId": aid, "activityName": "x", "startTimeLocal": f"{day} 06:00:00",
         "duration": mins * 60, "distance": km * 1000, "averageSpeed": km * 1000 / (mins * 60)}
    if zones:
        for k, v in enumerate(zones, 1):
            a[f"hrTimeInZone_{k}"] = v * 60
    if label:
        a["trainingEffectLabel"] = label
    if ana is not None:
        a["anaerobicTrainingEffect"] = ana
    if race:
        a["eventType"] = {"typeKey": "race"}
    return a


@pytest.mark.parametrize("kw,kind", [
    ({"race": True, "label": "AEROBIC_BASE"}, "competencia"),
    ({"label": "VO2MAX"}, "intervalos"),
    ({"ana": 2.4}, "intervalos"),
    ({"zones": [10, 20, 5, 4, 6]}, "intervalos"),
    ({"label": "LACTATE_THRESHOLD"}, "umbral"),
    ({"zones": [10, 10, 5, 16, 0]}, "umbral"),
    ({"label": "TEMPO"}, "tempo"),
    ({"zones": [10, 10, 20, 6, 0]}, "tempo"),
    ({"zones": [20, 25, 3, 0, 0], "label": "AEROBIC_BASE"}, "suave"),
])
def test_classification(m, kw, kind):
    assert m._classify_run(_act("2026-01-05", 50, 10, **kw), 10.0)["kind"] == kind


def test_long_run_flags(m):
    assert m._classify_run(_act("2026-01-05", 95, 17), 10.0)["long_run"]
    assert m._classify_run(_act("2026-01-05", 75, 15), 10.0)["long_run"]     # 1.5x median
    assert not m._classify_run(_act("2026-01-05", 75, 12), 10.0)["long_run"]


def test_quality_tool_weekly_summary(m, fake_garmin):
    today = date.fromisoformat(m._d(None))
    monday = today - timedelta(days=today.weekday())
    d = lambda k: (monday - timedelta(days=7) + timedelta(days=k)).isoformat()
    acts = [_act(d(1), 50, 10, zones=[10, 20, 5, 10, 5], label="VO2MAX", aid=1),
            _act(d(2), 45, 8, zones=[15, 28, 2, 0, 0], label="RECOVERY", aid=2),
            _act(d(3), 50, 11, zones=[10, 15, 8, 17, 0], aid=3),
            _act(d(4), 100, 20, zones=[30, 60, 10, 0, 0], aid=4)]
    fake_garmin({"get_activities_by_date": acts})
    out = m.garmin_quality_sessions(weeks=2)
    wk = next(w for w in out["weeks"] if w["week_of"] == d(0))
    assert wk["quality_sessions"] == 2 and wk["by_kind"] == {"intervalos": 1, "umbral": 1}
    assert wk["long_runs"] == 1 and wk["km"] == 49.0
    assert out["back_to_back_hard_days"] == [[d(3), d(4)]]
    assert out["last_quality_session"] == d(3)
    assert [s["activity_id"] for s in out["sessions"]] == [1, 3, 4]   # easy run hidden
    i = out["intensity"]
    assert i["easy_pct"] + i["moderate_pct"] + i["hard_pct"] in (99, 100, 101)
    assert len(m.garmin_quality_sessions(weeks=2, include_easy=True)["sessions"]) == 4


def test_quality_without_zones_warns(m, fake_garmin):
    today = m._d(None)
    fake_garmin({"get_activities_by_date": [_act(today, 40, 8, label="TEMPO")]})
    out = m.garmin_quality_sessions(weeks=2)
    assert out["sessions"][0]["kind"] == "tempo" and "zones_note" in out
    assert out["intensity"] is None


def test_quality_per_week_counts_current_week_by_days(m, fake_garmin, monkeypatch):
    monkeypatch.setattr(m, "_d", lambda v: "2026-12-14")            # a Monday
    acts = [_act("2026-12-09", 50, 10, label="VO2MAX", aid=1),
            _act("2026-12-02", 50, 10, label="TEMPO", aid=2)]
    fake_garmin({"get_activities_by_date": acts})
    out = m.garmin_quality_sessions(weeks=2)
    assert out["quality_per_week"] == round(2 / (1 + 1 / 7), 1)
