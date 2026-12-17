---
name: garmin-connect-basics
description: "Use the garmin-coach-mcp tools correctly: analyze runs on the active block, read HRV and readiness against the runner's own range, read long trends, and create, move or delete Garmin workouts without duplicates. Use for any Garmin Connect data or workout task on this server."
---

# Garmin Connect basics (garmin-coach-mcp)

How to use this server's tools well. Answer in the user's language. Heart-rate, HRV and cycle
outputs are training indicators: **not a medical device**. For chest pain, fainting,
palpitations at rest or anything that sounds medical, tell the user to see a clinician.

## Analyze a run

- `garmin_get_activity_analysis` gives the summary, laps, typed workout blocks and minutes per
  zone. Add `include_weather=true` for Open-Meteo weather at the run's GPS point; if Garmin's
  station is more than 15 km away, trust the Open-Meteo values.
- `garmin_get_activity_dynamics` gives Pa:HR / Pw:HR decoupling, cardiac drift and 60 s HR
  recovery, computed on the active block only. Decoupling is only meaningful for continuous
  steady runs; for intervals, say it is not interpretable.
- `garmin_get_activity_analysis` also returns `stats` (everything Garmin Connect shows under
  Statistics) and, per lap and block, cadence, stride, ground contact time and its left/right
  balance, vertical oscillation and ratio. Read them on the active blocks: they change with
  pace. Balance: 50/50 is ideal; up to 50.7 % on one side is typical, up to 52.2 % a mild
  asymmetry and beyond that a marked one (Garmin's scale).
- `garmin_get_activity_dynamics` also returns Garmin's performance condition: the first value
  (after 6-20 min) is how the runner arrived that day; the change to the end shows how well
  form held. It is a Garmin estimate tied to VO2max: compare only similar sessions.
- Hot, humid conditions raise HR at the same pace: check the weather before calling a high HR
  a fitness drop.

## Readiness

- `garmin_morning_check` for the day's snapshot; `garmin_hrv_analysis` before a quality
  session or when planning the week.
- Decide on the 7-day HRV baseline against the runner's own normal range, never on one night
  or on population values. HRV mainly holds back: a high value is not a green light.
- How the runner feels overrides the data. Ask about it only before quality sessions.
- If `garmin_hrv_analysis` returns `reference_shift: true`, the 90-day range sits on atypical
  weeks: read its 180-day `reference` too, and do not call a low resting HR alone fatigue.
- If it returns `training_break.applies: true`, the runner trained much less for 2 weeks: low
  HRV or high resting HR is detraining, and `intensity_today` is "retoma progresiva" (restart
  progressively; rest only with symptoms).
- `device_change` (after switching the device that measures nightly HRV): while
  `in_transition` is true, a change against the range may be the sensor, so decide by feel; if
  `range_rebuilt` is true, the range now uses the new device's nights only.
- `skin_temp.high: true`: last night's skin temperature was above the runner's own nights. Ask
  about symptoms; fever or feeling unwell means rest. It is not a diagnosis.

## Trends

Use `garmin_get_trend` for any multi-day series (HRV, resting HR, sleep, stress, VO2max,
Body Battery...) instead of calling a daily tool many times. It reaches up to 3 years. For sleep
it also gives the local time you fell asleep and woke up each night (`bed_local`,
`wake_local`); `garmin_get_sleep` adds the night's hypnogram (deep, light, REM and awake
stretches in local time). Wearable sleep stages are estimates: read trends, not one night.

## Plans and workouts

- Before planning, ask whether a race is coming (date, distance, goal, terrain).
- Before creating any workout, call `garmin_get_training_calibration` and set every target
  from the runner's current lactate threshold, VO2max and their 5 Garmin HR zones
  (`hr_zones`), never from memory or age formulas. Garmin moves the zones itself when it
  detects a new threshold; if `zones_check.in_sync` is false, say so, and change the zones
  only if the user asks (`garmin_set_hr_zones`).
- Workout names: 30 characters or fewer. Strength: find exact names with
  `garmin_search_exercises`; unilateral exercises need one step per side.
- DFA α1: `garmin_hrv_dfa` (needs a chest strap and "Log HRV" on the watch). A threshold (HR at
  α1 0.75 / 0.5) only comes from a ramp or progressive run; report the artifact % with it.
- Power curve: `garmin_power_curve` (best running power 1-60 min and critical power). The bests
  come from training, not maximal tests: a duration never run all-out stays low, and so does CP.
- Best efforts: `garmin_best_efforts` (fastest 400 m to marathon inside any stretch of a run;
  training stretches, not official times; treadmill left out unless asked).
- Quality sessions: `garmin_quality_sessions` (each run labelled race, intervals, threshold,
  tempo or easy, long runs, weekly easy/moderate/hard split, back-to-back hard days). The label
  follows Garmin's data, not the plan.
- Effective VO2max: `garmin_effective_vo2max` (per run from pace and HR, 30-day value, race
  predictions corrected by the marathon shape as in Runalyze; `time_without_shape` is the
  ceiling with full volume). Read the trend; heat and altitude lower it.
- Wind and weather by km: `garmin_run_weather` (head or tail wind, crosswind, temperature and
  dew point per km of a GPS run). Explains a slow km; never corrects paces.
- Plan vs. actual: `garmin_plan_vs_actual` (scheduled workout step by step against the
  watch's blocks: on target, faster, slower or HR out, with 2 bpm of HR tolerance; "length"
  flags a step 20 % longer or shorter than planned). No blocks: only totals compare.
- Maps: `garmin_map_tiles` (tiles, max square, max cluster), `garmin_route_map` (one run
  coloured by HR zone or pace, or all runs overlaid), `garmin_poster` (a year of run shapes).
  One run's route and the tiles image sit on the OpenStreetMap street map; no coordinates;
  first and last 300 m of each route are cut. Never repeat
  coordinates or addresses. While `counts_complete` is false, call `garmin_map_tiles` again:
  the new-tile counts are provisional until every run has been read.
- Load: Garmin's verdict comes first (status, acute load vs its optimal range, load ratio,
  load focus: `garmin_load` in `garmin_fitness_monitor`); fitness, fatigue and form there are
  a trend over weeks, not a traffic light for the day. Volume: `garmin_running_volume` (rolling km and
  year comparison).
- To move a session: `garmin_reschedule_workout` (preview first, apply with the user's yes);
  do not recreate it. To fix one: confirm with the user, delete the old one, create the new one.
- **Always confirm with the user before deleting anything.** Never delete activities.
- `garmin_update_activity` (name, description, race, perceived effort, feel) and
  `garmin_create_course` also preview first and apply only after the user's yes.
- After every session, if the activity's `rpe` is empty in `garmin_get_last_activity` or
  `garmin_get_activity_analysis` (the list does not carry it; empty = not logged), ask for
  perceived effort (1-10) and how it felt, say it will be saved on that Garmin activity, and
  save the answer with `garmin_update_activity(apply=true)`. If it is already logged, do not ask.
- Settings tools (`garmin_set_hr_zones`, `garmin_set_primary_device`,
  `garmin_set_sleep_schedule`): call without `apply` first, show the change, and apply only
  after the user's yes. If last night's data is missing, `garmin_device_status` says which
  device has not synced.

## Menstrual cycle

If the user tracks her cycle, `garmin_cycle_insights` gives the phase and training
considerations: adjust by symptoms and individual response, not by calendar phase. Ovulation
and fertile-window outputs are estimates: never present them as contraception or a diagnosis.

## The full coaching method

The complete method (readiness decision flow, race and weekly plans by experience level,
workout structure, metric thresholds, with references) is the **Garmin Run Coach** skill:
https://agensi.io/skills/garmin-run-coach-decoupling-real-weather-workouts
