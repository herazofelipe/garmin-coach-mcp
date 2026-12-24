# garmin-coach-mcp

A remote MCP server that connects Claude (or any MCP client) to **your own** Garmin Connect
account: activities, splits, HR and power zones, aerobic decoupling, HRV against your own
normal range, sleep, stress, readiness, training status, gear, personal records, session weather, skin temperature and
menstrual-cycle context for planning training — and it can create,
schedule and delete running, strength and swim workouts on your watch.

It runs in the cloud, so it also works from the Claude mobile app.

![Session analysis](docs/screenshot-2.png)

[![Deploy to Render](https://render.com/images/deploy-to-render-button.svg)](https://render.com/deploy?repo=https://github.com/herazofelipe/garmin-coach-mcp)

> **Español:** instrucciones al final.

**Prefer a guided setup?** The [Garmin Connect MCP Setup](https://agensi.io/skills/garmin-connect-mcp-setup-deploy-connect-verify) skill walks your agent
through deploying, connecting and verifying this server, and fixes the usual errors.

**Want coach-grade analysis on top of the data?** The
[Garmin Run Coach](https://agensi.io/skills/garmin-run-coach-decoupling-real-weather-workouts) skill on Agensi teaches your agent to
use these tools well: decoupling on the steady block, weather-corrected heart rate, readiness
calls and workouts that upload cleanly.

**Both together:** the [Garmin AI Running Kit: Setup & Coach](https://agensi.io/bundles/garmin-ai-running-kit-setup-coach)
bundle includes the two skills for $8 instead of $10.

## How it stays private

- **Everyone deploys their own copy.** Your Garmin credentials live only in *your* Render
  account's environment variables. This repo contains no credentials and no personal data.
- **The connector URL is the key.** Render generates a random `MCP_SECRET`; the endpoint is
  `https://<your-service>.onrender.com/mcp/<secret>`. Without it, the server answers nothing
  but `/health`. The server refuses to start in the cloud without a secret.
- **Least privilege.** The container runs as an unprivileged user and writes nothing to disk.
  Deleting workouts asks you first, and your "yes" only covers the workouts it listed.
- **Nothing is sent anywhere else**, except Open-Meteo (coordinates and time only) when you
  ask for session weather.

## Setup (about 10 minutes)

1. **Deploy.** Click *Deploy to Render* (free account). Render asks for:
   - `GARMIN_EMAIL`, `GARMIN_PASSWORD` — your Garmin Connect login. Works directly if your
     account has no two-factor authentication (MFA).
   - `GARMIN_TOKENS` — leave empty, unless your account uses MFA (see below).
   - `LOCAL_TZ_OFFSET_HOURS` — your offset from UTC (e.g. `-5`, `-6`, `1`).
   - `MCP_SECRET` is generated for you.
2. **Get your connector URL.** When the deploy is *Live*, open the service's **Logs**: the
   server prints `Conector MCP: https://<tu-servicio>.onrender.com/mcp/...`. Replace
   `<tu-servicio>` with your service's address (shown at the top of the Render page).
   Keep this URL private.
3. **Add it to Claude.** claude.ai (web) → Settings → Connectors → *Add custom connector* →
   paste the URL. It then works in the web, desktop and mobile apps. Test with
   *"check my Garmin connection"*.
4. **Keep it awake (recommended).** Render's free plan sleeps after 15 minutes without traffic.
   Create a free [UptimeRobot](https://uptimerobot.com) HTTP(s) monitor on
   `https://<your-service>.onrender.com/health` every 5 minutes. Use only `/health` there,
   never the URL with your secret. One always-on service fits Render's 750 free hours a month.

**Accounts with MFA:** run `garmin_login.py` on your computer, or open
`garmin_login_colab.ipynb` in Google Colab from your phone. Paste the printed value into
`GARMIN_TOKENS` in Render. Treat it like a password.

## Tools (67)

| Group | Tools |
|---|---|
| Activities | list, by date, last, full analysis (summary, laps, workout blocks, zones in minutes, every Garmin Connect statistic in `stats` including left/right ground contact balance, optional weather; compact), compare, progress summary, personal records |
| Derived metrics | aerobic decoupling Pa:HR / Pw:HR on the active block, cardiac drift, HR recovery, Garmin performance condition (first value and change to the end), HR curve |
| HRV analysis | `garmin_hrv_analysis`: 7-day HRV baseline against your 90-day normal range (checked against 180 days), resting HR, HR-normalized HRV, day-to-day variation and a parasympathetic-saturation check, with a pattern and today's intensity |
| Daily physiology | morning check, HRV (+detail), sleep, stress, Body Battery events, daily summary, altitude vitals, body composition, hydration |
| Cycle & skin temperature | nightly skin-temperature deviation with biphasic shift detection, Garmin menstrual-cycle day/phase, `garmin_cycle_insights` (phase, ovulation and fertile-window estimates, evidence-based training considerations) |
| Trends | `garmin_get_trend` for HRV, sleep, resting HR, stress, VO2max, SpO2, respiration, skin temperature, Body Battery, intensity minutes, hill and endurance score, up to 3 years (long ranges are split into chunks and merged; daily up to 62 days, weekly up to 400, monthly beyond); readiness range up to 366 days |
| Intraday | heart rate and stress for a time window |
| Status | training status (load, ACWR, load balance, acclimation, race predictions), calibration (LTHR, threshold pace/power, VO2max, the runner's 5 Garmin HR zones and whether they follow the current threshold), `garmin_threshold_trend` (weekly lactate threshold, change over 4 and 12 weeks, zones check) |
| Devices & settings | `garmin_device_status` (primary wearable and training device, firmware, last sync of each, sleep schedule; read-only); `garmin_set_hr_zones`, `garmin_set_primary_device`, `garmin_set_sleep_schedule` (change the account: preview first, then `apply=true` with confirmation and read-back) |
| Strength & swim | session detail, exercise search and validation |
| Writing | create running/strength/swim workouts, inspect, delete, calendar, schedule/unschedule, `garmin_reschedule_workout` (move a session in one step), gear, set activity gear, `garmin_update_activity` (name, description, race, perceived effort, how it felt) |
| Courses | `garmin_list_courses`; `garmin_create_course` saves a past activity's route or a GPX as a private course to follow on the watch |
| Sleep and performance | `garmin_sleep_performance`: pace at the same heart rate after your best third of nights against your worst third |
| DFA α1 | `garmin_hrv_dfa`: DFA α1 of heart-rate variability in a session from the FIT file's beat intervals (chest strap and "Log HRV" on the watch): artifacts, minutes per band, first vs last third, and the HR where α1 crosses 0.75 and 0.5 after a ramp |
| Power curve | `garmin_power_curve`: best running power for 1 to 60 min, last 6 weeks against before, and critical power (CP, W') from the 3-20 min bests |
| Best efforts | `garmin_best_efforts`: fastest 400 m, 1 km, mile, 3, 5, 10, 15 km, half, 30 km and marathon inside any stretch of your runs (or of one run), top 3 per distance and last 6 weeks against before |
| Effective VO2max | `garmin_effective_vo2max`: VO2max per run from grade-adjusted pace and HR (Daniels and Gilbert; Swain), 30-day value and weekly trend, Garmin's VO2max beside it, race predictions for 5 km to marathon corrected by the marathon shape as in Runalyze (and without it), calibrated with races marked in Garmin |
| Fitness monitor | `garmin_fitness_monitor`: Garmin's load verdict (status, acute load vs its optimal range, load ratio, load focus) and, as a trend, fitness (42 d), fatigue (7 d) and form %, plus monotony and strain (Foster 1998) |
| Running volume | `garmin_running_volume`: rolling 7, 28 and 365-day km, last 12 weeks, and year comparison (km to date, by month, cumulative week by week) |
| Maps | `garmin_map_tiles` (1 x 1 km squares run through, new ones, max square and max cluster), `garmin_route_map` (one run coloured by HR zone or pace, or all runs of a period overlaid), `garmin_poster` (a year as a grid of run shapes). One run's route and the tiles image sit on the OpenStreetMap street map (`MAP_BASEMAP=0` turns it off); no coordinates; the first and last 300 m of each route are cut for privacy. Images travel only through the connector: no other public address |
| Wind and weather by km | `garmin_run_weather`: head or tail wind, crosswind, temperature, humidity and dew point for each km of a GPS run, from Open-Meteo's hourly data at the route's centre rounded to ~1 km; no coordinates in the answer |
| Plan vs. actual | `garmin_plan_vs_actual`: the workout scheduled that day, step by step (repeats unrolled), against the blocks the watch recorded while following it: on target, faster, slower or HR out, with the share of work steps on target |
| Quality sessions | `garmin_quality_sessions`: each run labelled race, intervals, threshold, tempo or easy (with the reason), long runs, weekly quality count, easy/moderate/hard split and back-to-back hard days |

**Session weather** (`include_weather=true` in the activity analysis): Garmin uses its nearest
weather station, which can be tens of km away. The server also queries Open-Meteo at the run's
GPS point for the hours nearest start and end, and warns when Garmin's station is > 15 km away.

**HRV analysis.** `garmin_hrv_analysis` reads up to 186 nights and compares your 7-day HRV
baseline (ln rMSSD) with your own normal range (90-day mean ± 0.5 SD, checked against a 180-day reference), together with resting HR,
HR-normalized HRV and day-to-day variation. It returns a pattern (stable, accumulated fatigue,
major stressor, saturation or fatigue, abnormally high HRV...) and today's intensity. It is
built for any runner: every number is compared with the runner's own data, never with
population values. HRV is used mainly to hold back (a high value is not a green light), and
how the runner feels overrides the data. It also accounts for a training break
(`training_break`), a change of the device that measures nightly HRV (`device_change` or the
`GARMIN_DEVICE_CHANGE` variable: it compares the new sensor with the old one and rebuilds the
range if it reads differently) and, when there is a sensor, last night's skin temperature
against the runner's own nights (`skin_temp`). Methods and sources: [REFERENCES.md](REFERENCES.md).

**Cycle and skin temperature.** Skin temperature needs a device with a skin-temperature sensor
(Elevate Gen 5 watches such as fēnix 7 Pro/8, epix Pro, Venu 3/4, Venu X1, Forerunner 570/970;
the Index Sleep Monitor; the CIRQA band); the Forerunner 965/265 don't have it. Cycle data needs cycle tracking turned on in Garmin Connect. The server reads
both, detects the post-ovulation temperature shift (3-over-6 rule) and returns training
considerations with references (symptoms first, heat tolerance and HRV in the luteal phase). The
morning check and the calibration add a short cycle block only when the account tracks it.
Ovulation and fertile-window outputs are wellness estimates: **not a medical device and not a
contraceptive method.** Sexual-activity entries and free-text notes are never returned.

**Background tasks and delete confirmation.** Long queries (`garmin_get_trend`,
`garmin_get_readiness_range`, `garmin_hrv_analysis`) run as optional background tasks for clients
that support MCP tasks (in-memory backend, no Redis); other clients get the normal response.
Deleting workouts asks the user for confirmation from the server (MCP elicitation), listing the
workout names; if the client can't show that prompt, the agent must confirm in the chat first.
The settings tools work the same way: without `apply` they only show the change; with
`apply=true` the server asks, writes and reads the value back. By default Garmin moves the HR
zones itself when it detects a new threshold, so `garmin_set_hr_zones` is for when the user
asks. They use the Garmin Connect web requests that the garminconnect library tested against a
real account; a change reaches the watch or band at its next sync.

**Skills over MCP.** The server also publishes a free skill, `garmin-connect-basics`
(`skills/garmin-connect-basics/SKILL.md`, served as `skill://garmin-connect-basics/SKILL.md`), that
teaches the agent to use these tools well. Clients that support Skills over MCP load it together
with the tools; any folder you add under `skills/` with a valid `SKILL.md` is published the same way.

Tool descriptions are in Spanish; Claude answers in your language anyway. What each
calculation is based on is in [REFERENCES.md](REFERENCES.md).

### Garmin's official Personal API (optional backup)

Garmin lets each user create a Personal API key for their own data (Garmin Connect →
Settings → Personal API Key; you accept Garmin's terms once). Add it as
`GARMIN_PERSONAL_API_KEY` and the server requests the 24-hour token itself and renews it
before it expires. The usual session (email and password) still answers everything first;
the official API steps in only when the session fails on a read it covers (HRV, activities
and FIT files, Body Battery, VO2 max, steps, stress, HR zones) or while signing in is paused.
Writes always use the session. `garmin_account_info` shows whether it is active and how many
reads it covered. If the key leaks, it exposes read-only health data, not your account.

## Updating

Your copy does **not** update by itself when this repo changes.

1. **Get the new code.** In Render, open your service → **Manual Deploy** → **Deploy latest
   commit**. Wait until it shows *Live*. Fixes and improvements to existing tools work right
   away, with nothing to change in Claude.
2. **Refresh Claude only when tools are added or changed.** Claude keeps the list of tools and
   their parameters it saw when you connected. If a release adds tools or parameters
   ([commits](https://github.com/herazofelipe/garmin-coach-mcp/commits/main)), go to claude.ai
   (web) → Settings → Connectors, update the Garmin connector's tool list, and open a new chat.
   Only if the new tools still don't show, remove the connector and add it again with the
   same URL.

Your URL, credentials and secret stay the same across updates.

## Logs

Your host's logs get one line per tool call, for example
`llamada herramienta=garmin_get_hrv estado=ok ms=310 garmin=1 garmin_ms=300`:

- `estado`: `ok`, `parcial` (a block is missing, see `fallos`), `error` (see `tipo`: error type, HTTP
  code and code line) or `pendiente` (waiting for your confirmation, or a background
  task, which writes a second line when it ends).
- `ms` is the total time, `garmin` the number of Garmin queries and `garmin_ms` the sum of their times.
  `garmin_fallos` counts failed queries; `login=si` means it had to sign in.

Arguments, answers and error texts are never logged. The startup line does show your connector path,
so don't share the logs. See [SECURITY.md](SECURITY.md).

## Important

- **Unofficial access.** This uses [`python-garminconnect`](https://github.com/cyberjunky/python-garminconnect),
  which talks to Garmin Connect the way the website does. It is not affiliated with or endorsed
  by Garmin, and Garmin can change or block it at any time. Use it with your own account only.
  Garmin also offers an official [Personal API](https://developer.garmin.com/gc-developer-program/personal/personal-faq/)
  (read-only, your own data).
- **Not a medical device.** Heart-rate metrics are training indicators, not clinical measurements.
- **Exercise catalog.** Strength exercise names are validated against a catalog generated at
  build time from Garmin's official `garmin-fit-sdk` package (FIT Protocol License). It is not
  included in this repo.
- **Open-Meteo** is free for non-commercial use; personal analysis of your own runs fits that.

## Run locally

```bash
pip install --require-hashes -r requirements.txt
pip install --require-hashes -r requirements-build.txt
python build_exercise_catalog.py
export GARMIN_EMAIL="..." GARMIN_PASSWORD="..."      # or GARMIN_TOKENS
HOST=127.0.0.1 PORT=8000 python garmin_mcp_server.py # MCP at http://127.0.0.1:8000/mcp
```

## Tests and dependencies

- `tests/` holds security and behaviour tests (Garmin is mocked; no account needed):
  `pip install --require-hashes -r requirements.txt -r requirements-dev.txt && pytest tests`.
  GitHub Actions runs them, plus `pip-audit`, on every push. In Render you can set
  Auto-Deploy to *After CI checks pass* so a failing test blocks the deploy.
- `requirements.txt` pins exact versions with hashes; edit the ranges in `requirements.in` and
  regenerate it with the command in its header. Dependabot opens weekly update PRs.
- If you intentionally change a tool's name or parameters, refresh the snapshot with
  `UPDATE_SNAPSHOT=1 pytest tests` and refresh the connector in Claude.
- A secret scan ([gitleaks](https://github.com/gitleaks/gitleaks), rules in `.gitleaks.toml`)
  checks the whole history on every push: tokens, the connector's secret path and personal
  e-mail addresses fail the build. If you fork this repo, keep it on: your own fork is where a
  pasted token would end up.

## Acknowledgments

Ideas and code adapted, with thanks to their authors:

- [garmin/connect-personal-api-python](https://github.com/garmin/connect-personal-api-python)
  (Apache-2.0): paths and token of Garmin's official Personal API.
- [Taxuspt/garmin_mcp](https://github.com/Taxuspt/garmin_mcp) (MIT): activity editing
  (perceived effort, feel, event type) and building courses from GPX.
- [colincooperio/garmin-mcp](https://github.com/colincooperio/garmin-mcp) (MIT): the idea of
  comparing performance after the best and the worst nights.
- [cyberjunky/python-garminconnect](https://github.com/cyberjunky/python-garminconnect): the
  library the server runs on.

## License

MIT for the code in this repo. See `LICENSE`.

---

## Español

Servidor MCP para conectar Claude con **tu propia** cuenta de Garmin Connect. Cada persona
despliega su copia; tus credenciales quedan solo en tu cuenta de Render. Si prefieres una instalación
guiada, está el skill [Garmin Connect MCP Setup](https://agensi.io/skills/garmin-connect-mcp-setup-deploy-connect-verify). Para análisis de
entrenador sobre estos datos, existe el skill
[Garmin Run Coach](https://agensi.io/skills/garmin-run-coach-decoupling-real-weather-workouts) en Agensi. Los dos juntos
cuestan $8 en lugar de $10 en el pack
[Garmin AI Running Kit: Setup & Coach](https://agensi.io/bundles/garmin-ai-running-kit-setup-coach).

1. Pulsa **Deploy to Render**. Escribe tu correo y contraseña de Garmin (cuentas sin
   verificación en dos pasos) y tu desfase horario (Bogotá/Lima `-5`, Ciudad de México `-6`).
   El secreto `MCP_SECRET` se genera solo.
2. Cuando diga *Live*, abre **Logs** y copia la línea `Conector MCP: ...`. Cambia
   `<tu-servicio>` por la dirección de tu servicio. Esa URL es tu llave: no la compartas.
3. En claude.ai (web) → Ajustes → Conectores → *Agregar conector personalizado* → pega la URL.
4. Opcional: un monitor gratis de UptimeRobot a `.../health` cada 5 minutos para que no se duerma.

Al borrar entrenamientos, el servidor te pide confirmación (si tu cliente lo permite). El servidor publica además un skill gratuito por MCP (`garmin-connect-basics`) que le enseña al
agente a usar bien estas herramientas. Incluye análisis de VFC frente a tu propio rango normal (`garmin_hrv_analysis`: línea base de 7
días frente a 90 días (y 180 de referencia), FC en reposo, VFC normalizada y variación día a día, con la intensidad
recomendada para hoy), temperatura de la piel (dispositivos con sensor: Elevate Gen 5, Index Sleep Monitor o banda CIRQA; no el Forerunner 965/265) y
ciclo menstrual (si está activado en Garmin Connect) para organizar entrenamientos por fase y
síntomas. Las estimaciones de ovulación y ventana fértil son orientativas: no es un dispositivo
médico ni un método anticonceptivo. Las referencias de cada cálculo están en
[REFERENCES.md](REFERENCES.md).

Si tu cuenta usa verificación en dos pasos, genera `GARMIN_TOKENS` con
`garmin_login_colab.ipynb` (Google Colab, funciona desde el celular).

**Actualizar.** Tu copia no se actualiza sola cuando cambia este repositorio.

1. En Render: tu servicio → **Manual Deploy** → **Deploy latest commit**, y espera a que diga
   *Live*. Las mejoras de las herramientas que ya tenías funcionan de inmediato.
2. Solo si la versión agrega herramientas o parámetros nuevos: en claude.ai (web) → Ajustes →
   Conectores, actualiza la lista de herramientas del conector de Garmin y abre un chat nuevo.
   Únicamente si aun así no aparecen, quítalo y agrégalo otra vez con la misma URL.

La URL, las credenciales y el secreto no cambian al actualizar.
