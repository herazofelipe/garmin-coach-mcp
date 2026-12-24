#!/usr/bin/env python3
"""
garmin_mcp — Servidor MCP remoto (Streamable HTTP) que conecta Claude con Garmin Connect,
para análisis de entrenamiento y fisiología y gestión de entrenamientos desde el celular.

Un solo archivo de código + garmin_exercise_catalog.json. Secciones, en orden:
  1. Configuración y cliente Garmin (singleton con re-login automático en _call).
  2. Utilidades y resúmenes compactos (_slim_activity, _slim_training_status, ...).
  3. Catálogo oficial de ejercicios de fuerza (FIT SDK) y validaciones.
  4. Herramientas de lectura: actividades, fisiología diaria, dinámica (desacople,
     deriva, HRR), intradía, fuerza, natación, calibración.
  5. Herramientas de escritura: crear entrenamientos de carrera, fuerza y natación.
  6. Gestión: borrar entrenamientos, buscar/validar ejercicios.
  7. Equipo, récords, tendencias (garmin_get_trend) y eventos de Body Battery.
  7b. Temperatura de la piel y ciclo menstrual (fase, ovulación, ventana fértil,
      consideraciones de entrenamiento).
  8. Calendario: ver, agendar y desagendar.
  9. /health (keep-alive) y arranque.

Autenticación a Garmin:
  - GARMIN_TOKENS (string de garmin_login.py) o GARMIN_EMAIL + GARMIN_PASSWORD (sin MFA).
    Si el token caduca, _call re-autentica con credenciales y reintenta una vez.
Autenticación Claude -> servidor:
  - Secreto embebido en la ruta: MCP_SECRET (Render lo genera) -> /mcp/<secreto>, o
    MCP_PATH explícito. La URL completa es la credencial: solo HTTPS, nunca en el repo
    ni en servicios de terceros.
"""

from __future__ import annotations

import base64
import contextvars
import difflib
import functools
import json
import logging
import math
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date as _date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional

import anyio
import mcp_types
from fastmcp import Context, FastMCP
from fastmcp.server.middleware import Middleware

try:  # Tareas en segundo plano (SEP-2663); opcional: sin el paquete, todo es síncrono.
    from fastmcp_tasks import TasksExtension
except ImportError:  # pragma: no cover
    TasksExtension = None
from garminconnect import (
    Garmin,
    GarminConnectAuthenticationError,
    GarminConnectConnectionError,
    GarminConnectTooManyRequestsError,
)
from garminconnect.workout import (
    RunningWorkout,
    SwimmingWorkout,
    WorkoutSegment,
    create_warmup_step,
    create_interval_step,
    create_recovery_step,
    create_cooldown_step,
    create_repeat_group,
)

# --------------------------------------------------------------------------- #
# Configuración (variables de entorno)
# --------------------------------------------------------------------------- #
GARMIN_TOKENS = os.environ.get("GARMIN_TOKENS")          # string de client.dumps()
GARMIN_EMAIL = os.environ.get("GARMIN_EMAIL")
GARMIN_PASSWORD = os.environ.get("GARMIN_PASSWORD")
GARMIN_MFA = os.environ.get("GARMIN_MFA")                # solo para el primer arranque
GARMIN_IS_CN = os.environ.get("GARMIN_IS_CN", "false").lower() == "true"

# Desfase horario local (horas respecto a UTC) para fechas por defecto y la curva de FC.
# Ej.: Bogotá/Lima = -5, Madrid = 1 (2 en verano), Ciudad de México = -6.
try:
    TZ_OFFSET = int(float(os.environ.get("LOCAL_TZ_OFFSET_HOURS") or "0"))
except ValueError:
    TZ_OFFSET = 0

HOST = os.environ.get("HOST", "0.0.0.0")
PORT = int(os.environ.get("PORT", "8000"))
# Ruta secreta del endpoint MCP: la URL completa es la credencial del conector.
#   - MCP_SECRET (recomendado; Render lo genera solo): ruta = /mcp/<secreto en formato URL>
#   - MCP_PATH   (compatibilidad): ruta completa, p. ej. /mcp/<secreto>
# Sin ninguno de los dos, el servidor solo arranca en local (127.0.0.1).
def _mcp_path() -> str:
    explicit = (os.environ.get("MCP_PATH") or "").strip()
    if explicit and explicit.rstrip("/") != "/mcp":
        return explicit if explicit.startswith("/") else "/" + explicit
    secret = (os.environ.get("MCP_SECRET") or "").strip()
    if secret:
        safe = secret.replace("+", "-").replace("/", "_").rstrip("=")
        return "/mcp/" + safe
    return "/mcp"


MCP_PATH = _mcp_path()


class _HideSecretPath(logging.Filter):
    """Uvicorn registra la ruta de cada petición y la ruta lleva el secreto del conector:
    se reemplaza por /mcp/*** para que no quede en los logs de Render."""

    def filter(self, record: logging.LogRecord) -> bool:
        if MCP_PATH.rstrip("/") != "/mcp" and isinstance(record.args, tuple):
            record.args = tuple(a.replace(MCP_PATH, "/mcp/***") if isinstance(a, str) else a
                                for a in record.args)
        return True


logging.getLogger("uvicorn.access").addFilter(_HideSecretPath())


# FastMCP también escribe la ruta completa al arrancar ("Starting MCP server ... on
# http://0.0.0.0:PORT/mcp/<secreto>"). Se enmascara en cualquier registro de log.
_orig_record_factory = logging.getLogRecordFactory()


def _masked_record(*args, **kwargs):
    rec = _orig_record_factory(*args, **kwargs)
    if MCP_PATH.rstrip("/") != "/mcp":
        if isinstance(rec.msg, str) and MCP_PATH in rec.msg:
            rec.msg = rec.msg.replace(MCP_PATH, "/mcp/***")
        if isinstance(rec.args, tuple):
            rec.args = tuple(x.replace(MCP_PATH, "/mcp/***") if isinstance(x, str) else x
                             for x in rec.args)
    # Si una herramienta falla sin control, FastMCP escribe el error completo, que puede traer
    # datos de Garmin. Se omite: el tipo y la línea ya quedan en el registro de llamadas.
    if rec.name.startswith("fastmcp") and str(rec.msg).startswith("Error calling tool"):
        rec.exc_info = rec.exc_text = None
    return rec


logging.setLogRecordFactory(_masked_record)

# Skills que el servidor publica por MCP (extensión Skills over MCP, SEP-2640).
# Cada carpeta de skills/ con un SKILL.md se sirve como skill://<carpeta>/SKILL.md.
_SKILLS_DIR = Path(__file__).with_name("skills")
_COACH_SKILL = _SKILLS_DIR / "garmin-run-coach" / "SKILL.md"
_BASIC_SKILL = _SKILLS_DIR / "garmin-connect-basics" / "SKILL.md"


def _skill_hint() -> str:
    if _COACH_SKILL.exists():
        return (" Al empezar cualquier tarea de coaching carga el skill "
                "skill://garmin-run-coach/SKILL.md y síguelo; si tu cliente no carga skills, "
                "llama a garmin_coach_guide, que trae el mismo método.")
    if _BASIC_SKILL.exists():
        return (" Antes de una tarea de coaching lee el skill "
                "skill://garmin-connect-basics/SKILL.md.")
    return ""


mcp = FastMCP(
    "garmin_mcp",
    instructions=(
        "Acceso a Garmin Connect para análisis de entrenamiento "
        "(actividades, splits, zonas de FC y potencia, dinámica/decoupling) y de "
        "variables fisiológicas (training readiness, HRV, estrés, Body Battery, sueño, "
        "estado de entrenamiento, VO2max, umbral de lactato, SpO2, composición corporal, "
        "hidratación). Lee además sesiones de FUERZA (ejercicios, series, repeticiones, "
        "carga y volumen) y de NATACIÓN (largos, estilo, SWOLF, ritmo por 100 m). "
        "También puede crear y agendar entrenamientos de carrera, fuerza y natación en el reloj. "
        "Las fechas usan formato ISO 'YYYY-MM-DD'; si se omiten, se asume hoy.\n\n"
        "REGLA IMPORTANTE: antes de crear o agendar cualquier entrenamiento "
        "(garmin_create_running_workout), llama primero a garmin_get_training_calibration "
        "y fija los objetivos (techos/zonas de FC, ritmos) con esos valores ACTUALES "
        "—umbral de lactato y VO2max vigentes—, nunca con cifras asumidas o de memoria.\n\n"
        "Antes de crear un entrenamiento de fuerza, busca los nombres exactos con "
        "garmin_search_exercises: los nombres inválidos se rechazan. Al corregir un "
        "entrenamiento ya subido, borra el anterior con garmin_delete_workout(s) en vez "
        "de dejar duplicados. Al borrar, el servidor le pide confirmación al usuario si tu "
        "cliente lo permite; si no, confírmalo tú en el chat antes de llamar.\n\n"
        "Para trayectorias de varios días (HRV, FC en reposo, sueño, estrés, VO2max, "
        "SpO2, Body Battery, minutos de intensidad) usa garmin_get_trend en vez de "
        "llamar una herramienta diaria repetidas veces. Para MOVER una sesión agendada usa "
        "garmin_reschedule_workout (no borres ni recrees la plantilla).\n\n"
        "CICLO MENSTRUAL: si la usuaria registra su ciclo en Garmin Connect o su reloj mide "
        "temperatura de la piel, llama a garmin_cycle_insights al planificar la semana o antes "
        "de crear entrenamientos, y aplica sus training_considerations: ajustar por síntomas y "
        "respuesta individual (no reprogramar por calendario), más cuidado con el calor en la "
        "fase lútea y leer HRV/FC en reposo frente a la misma fase de ciclos previos. Las "
        "predicciones de ovulación y ventana fértil son orientativas: nunca las presentes como "
        "método anticonceptivo ni como diagnóstico.\n\n"
        "VFC (HRV): antes de una sesión de calidad o al planificar la semana, llama a "
        "garmin_hrv_analysis y decide por su patrón: línea base de 7 días frente al rango "
        "normal del propio corredor, nunca por una noche suelta ni por valores de población. "
        "La VFC sirve sobre todo para frenar (una VFC alta no es luz verde), se ajusta la "
        "intensidad más que el volumen suave, y si las sensaciones del corredor contradicen "
        "los datos, mandan las sensaciones. Pregunta por las sensaciones solo antes de "
        "sesiones de calidad.\n\n"
        "ESFUERZO PERCIBIDO: después de cada sesión mira rpe y feel de la actividad en "
        "garmin_get_last_activity o garmin_get_activity_analysis (la lista no los trae). Si "
        "rpe está vacío (el corredor no lo registró en el reloj), pregúntale su "
        "esfuerzo percibido (1-10) y cómo se sintió, dile que quedará guardado en esa actividad "
        "de Garmin, y con su respuesta guárdalo con garmin_update_activity(apply=true). Si ya "
        "lo registró, no preguntes.\n\n"
        "AJUSTES DE LA CUENTA: garmin_device_status muestra los dispositivos, cuál es el "
        "principal y su última sincronización. Por defecto Garmin ajusta las zonas de FC solo: "
        "no propongas cambiarlas salvo que el usuario lo pida o garmin_threshold_trend muestre "
        "que no siguen al umbral vigente. garmin_set_hr_zones, garmin_set_primary_device "
        "y garmin_set_sleep_schedule CAMBIAN la cuenta: llámalas primero sin apply para ver el "
        "cambio, muéstraselo al usuario y aplica (apply=true) solo con su sí.\n\n"
        "PLANIFICACIÓN: antes de planificar pregunta si hay una carrera próxima. Si la hay, "
        "pide fecha, distancia, objetivo y terreno y arma el plan completo por fases hasta "
        "ella; si no, ajusta semana a semana. Prescribe la intensidad con las 5 zonas de "
        "FC de Garmin del corredor (hr_zones de garmin_get_training_calibration)."
        + _skill_hint()
    ),
)


# --------------------------------------------------------------------------- #
# Registro de llamadas (logs de Render)
# --------------------------------------------------------------------------- #
# Una línea por llamada: herramienta, resultado, duración y cuánto de eso fue Garmin. De un
# error queda solo el tipo, el código HTTP y la línea del código donde ocurrió. NUNCA se
# registran los parámetros, la respuesta ni el texto del error: pueden traer datos de salud,
# ubicación o credenciales. tests/test_call_log.py lo comprueba.
_call_rec: contextvars.ContextVar[Optional[dict]] = contextvars.ContextVar("call_rec", default=None)
_calls_log = logging.getLogger("garmin_mcp.calls")
_calls_log.setLevel(logging.INFO)
_calls_log.propagate = False
if not _calls_log.handlers:
    _calls_log.addHandler(logging.StreamHandler())
_PASS_THROUGH = {"_call", "_call_garmin", "_read", "connectapi", "download", "request",
                 "on_call_tool"}
_SAFE_NAME = re.compile(r"[A-Za-z0-9_]{1,64}")
_HTTP_CODE = re.compile(r"\b(?:HTTP(?: Error)?|status(?: code)?)\W{0,3}([45]\d\d)\b", re.I)
_PARTIAL = re.compile(r"([A-Z][A-Za-z]*(?:Error|Exception|Timeout)): ")


def _error_tag(exc: BaseException) -> str:
    """P. ej. 'KeyError@garmin_get_hrv:2005' o 'GarminConnectConnectionError/503@_sleep:1810'."""
    if type(exc).__name__ == "ToolError" and exc.__cause__ is not None:
        exc = exc.__cause__     # FastMCP envuelve el error real
    code, e, seen = None, exc, 0
    while e is not None and seen < 4 and code is None:
        hit = _HTTP_CODE.search(str(e))
        code = hit.group(1) if hit else None
        e, seen = e.__cause__ or e.__context__, seen + 1
    where, tb = "", exc.__traceback__
    while tb is not None:       # el último punto de este archivo, sin las funciones de paso
        name = tb.tb_frame.f_code.co_name
        if tb.tb_frame.f_code.co_filename == __file__ and name not in _PASS_THROUGH:
            where = f"@{name if _SAFE_NAME.fullmatch(name) else 'lambda'}:{tb.tb_lineno}"
        tb = tb.tb_next
    return type(exc).__name__ + (f"/{code}" if code else "") + where


def _log_call(tool: Any, rec: dict, t0: float, result: Any = None,
              exc: Optional[BaseException] = None) -> None:
    """Escribe la línea. Un fallo aquí nunca debe romper la herramienta."""
    try:
        name = str(tool)
        name = name if _SAFE_NAME.fullmatch(name) else "desconocida"
        data = result if isinstance(result, dict) else getattr(result, "structured_content", None)
        data = data if isinstance(data, dict) else {}
        extra = ""
        if exc is not None:
            state, extra = "error", f" tipo={_error_tag(exc)}"
        elif data.get("error"):
            state, extra = "error", f" tipo={rec['error'] or 'aviso'}"
        elif result is not None and not isinstance(result, dict) and not hasattr(result, "content"):
            state = "pendiente"         # tarea en segundo plano o confirmación al usuario
        else:
            state = "ok"
            notes = data.get("_notes")
            bad = [f"{k}:{hit.group(1)}" for k, v in (notes.items() if isinstance(notes, dict) else ())
                   if _SAFE_NAME.fullmatch(str(k)) and (hit := _PARTIAL.match(str(v)))]
            if bad:
                state, extra = "parcial", " fallos=" + ",".join(bad[:6])
        calls = list(rec["garmin"])
        failed = sum(not ok for _, ok in calls)     # incluye los que la herramienta absorbe
        line = (f"llamada herramienta={name} estado={state} ms={(time.perf_counter() - t0) * 1000:.0f} "
                f"garmin={len(calls)} garmin_ms={sum(ms for ms, _ in calls):.0f}"
                f"{f' garmin_fallos={failed}' if failed else ''}"
                f"{' login=si' if rec['login'] else ''}{extra}")
        (_calls_log.warning if state in ("error", "parcial") else _calls_log.info)(line)
    except Exception:  # noqa: BLE001
        pass


def _new_rec() -> dict:
    return {"garmin": [], "login": False, "error": None}


class _CallLog(Middleware):
    async def on_call_tool(self, context, call_next):
        rec, t0 = _new_rec(), time.perf_counter()
        token = _call_rec.set(rec)
        try:
            result = await call_next(context)
        except Exception as e:
            _log_call(context.message.name, rec, t0, exc=e)
            raise
        finally:
            _call_rec.reset(token)
        _log_call(context.message.name, rec, t0, result=result)
        return result


mcp.add_middleware(_CallLog())


def _parallel(jobs: list[tuple[str, Any]], workers: int = 3) -> dict[str, tuple[Any, Optional[Exception]]]:
    """Consultas independientes a la vez: {clave: (valor, error)} en el orden pedido. Pocas en
    paralelo, para no saturar Garmin Connect (muchas a la vez pueden bloquear la cuenta)."""
    from concurrent.futures import ThreadPoolExecutor

    def one(fn):
        try:
            return fn(), None
        except Exception as e:  # noqa: BLE001 — cada consulta falla por separado
            return None, e

    with ThreadPoolExecutor(max_workers=workers) as pool:
        futs = [(k, pool.submit(contextvars.copy_context().run, one, fn)) for k, fn in jobs]
        return {k: f.result() for k, f in futs}


# --------------------------------------------------------------------------- #
# Tareas en segundo plano y confirmaciones (MCP 2026: SEP-2663 y elicitación)
# --------------------------------------------------------------------------- #
# Las consultas largas (tendencias de años, rangos de readiness, análisis de VFC) se
# registran como tareas OPCIONALES: un cliente que soporta tareas recibe un id y recoge
# el resultado después; uno que no, recibe la respuesta normal. Backend en memoria
# (un solo proceso, como en Render).
_TASKS = TasksExtension is not None
if _TASKS:
    # Máximo 2 tareas a la vez: suficiente para un usuario y amable con los límites de
    # Garmin Connect (muchas consultas simultáneas pueden bloquear la cuenta un rato).
    mcp.add_extension(TasksExtension(concurrency=2))


def _bg_tool(**tool_kwargs):
    """Registra una herramienta lenta como tarea opcional sin tocar la función síncrona
    (que sigue llamándose igual desde el resto del código y las pruebas)."""
    def deco(fn):
        @functools.wraps(fn)
        async def runner(*args, **kwargs):
            work = functools.partial(fn, *args, **kwargs)
            if _call_rec.get() is not None:      # llamada normal: la registra _CallLog
                return await anyio.to_thread.run_sync(work)
            rec, t0 = _new_rec(), time.perf_counter()      # tarea en segundo plano
            token = _call_rec.set(rec)
            try:
                out = await anyio.to_thread.run_sync(work)
            except Exception as e:
                _log_call(fn.__name__, rec, t0, exc=e)
                raise
            finally:
                _call_rec.reset(token)
            _log_call(fn.__name__, rec, t0, result=out)
            return out

        mcp.tool(task=_TASKS, **tool_kwargs)(runner)
        return fn
    return deco


_CONFIRM_KEY = "confirm_delete"


def _client_can_elicit(ctx: Context) -> bool:
    try:
        caps = ctx.session.client_capabilities
    except Exception:  # noqa: BLE001
        return False
    return bool(caps is not None and getattr(caps, "elicitation", None) is not None)


async def _confirm(ctx: Context, message: str, binding: str = "", title: str = "Borrar"):
    """Pide confirmación al usuario desde el servidor.

    Devuelve "si", "no", "sin_soporte" (el cliente no puede preguntar: la confirmación
    queda en el chat) o, en la primera ronda del protocolo 2026, un InputRequiredResult
    que la herramienta devuelve tal cual (el cliente pregunta y repite la llamada).
    Ante cualquier error al preguntar se responde "no": nunca se borra sin respuesta.
    """
    if not _client_can_elicit(ctx):
        return "sin_soporte"
    try:
        if ctx._is_modern_protocol():
            answers = ctx.input_responses
            # La respuesta solo vale para lo que se mostró: request_state va sellado por
            # el framework y debe coincidir con los ids de esta llamada.
            if answers and _CONFIRM_KEY in answers and ctx.request_state == binding:
                r = answers[_CONFIRM_KEY]
                content = getattr(r, "content", None) or {}
                ok = getattr(r, "action", None) == "accept" and content.get("value") is True
                return "si" if ok else "no"
            return mcp_types.InputRequiredResult(
                input_requests={_CONFIRM_KEY: mcp_types.ElicitRequest(
                    method="elicitation/create",
                    params=mcp_types.ElicitRequestFormParams(
                        message=message,
                        requested_schema={
                            "type": "object",
                            "properties": {"value": {"type": "boolean", "title": title,
                                                     "default": False}},
                            "required": ["value"]}))},
                request_state=binding or None,
                result_type="input_required")
        res = await ctx.elicit(message, bool, response_title=title)
        return "si" if getattr(res, "data", None) is True else "no"
    except Exception:  # noqa: BLE001
        return "no"

# --------------------------------------------------------------------------- #
# Cliente Garmin (singleton perezoso con re-autenticación)
# --------------------------------------------------------------------------- #
_client: Optional[Garmin] = None
_lock = threading.Lock()


def _build_client(force_credentials: bool = False) -> Garmin:
    """Crea y autentica un cliente Garmin. Prioriza el token; si falla o se fuerza,
    inicia sesión con credenciales (auto-recuperación, requiere cuenta sin MFA)."""
    def _login_with_credentials():
        prompt = (lambda: GARMIN_MFA) if GARMIN_MFA else None
        g = Garmin(
            email=GARMIN_EMAIL,
            password=GARMIN_PASSWORD,
            is_cn=GARMIN_IS_CN,
            prompt_mfa=prompt,
        )
        g.login()
        return g

    # 1) Camino rápido: resumir sesión desde el string de tokens (si no se fuerza login).
    if not force_credentials and GARMIN_TOKENS:
        try:
            g = Garmin(is_cn=GARMIN_IS_CN)
            # login() trata el argumento como DATA si len > 512; si no, como ruta.
            g.login(GARMIN_TOKENS)
            return g
        except (GarminConnectAuthenticationError, GarminConnectConnectionError) as exc:
            # Garmin rota el token de renovación en memoria; tras un reinicio del servidor
            # el que quedó guardado en GARMIN_TOKENS puede estar ya invalidado (401). En ese
            # caso se entra con correo y contraseña, una sola vez. Si Garmin está limitando
            # (429), no se insiste: otro intento solo alarga el bloqueo.
            cause = _cause_text(exc)
            limited = any(k in cause for k in ("429", "Too Many", "TooMany"))
            if limited or not (GARMIN_EMAIL and GARMIN_PASSWORD):
                raise
            logging.getLogger("garmin_mcp").warning(
                "GARMIN_TOKENS ya no es válido (%s); entrando con correo y contraseña.",
                cause[:120])
            try:
                return _login_with_credentials()
            except Exception as exc2:
                raise exc2 from exc

    # 2) Login con credenciales (sin MFA): es la red de seguridad ante token inválido.
    if GARMIN_EMAIL and GARMIN_PASSWORD:
        return _login_with_credentials()

    # 3) Si se forzó pero no hay credenciales, intentar el token como último recurso.
    if GARMIN_TOKENS:
        g = Garmin(is_cn=GARMIN_IS_CN)
        g.login(GARMIN_TOKENS)
        return g

    raise GarminConnectAuthenticationError(
        "Faltan credenciales: define GARMIN_TOKENS (recomendado) o "
        "GARMIN_EMAIL + GARMIN_PASSWORD en el entorno del servidor."
    )


# Pausa de inicio de sesión: si Garmin rechaza un login, no se vuelve a intentar durante
# unos minutos. Cada intento fallido alarga los bloqueos de Garmin (429 / cuenta en
# pausa); insistir solo empeora. Mientras dura la pausa, las herramientas responden
# con un error claro sin tocar Garmin.
_LOGIN_PAUSE_S = 10 * 60
_login_paused_until = 0.0
_login_pause_reason = ""


def _login(force_credentials: bool = False) -> Garmin:
    """_build_client con pausa tras un fallo (llamar con _lock tomado)."""
    global _login_paused_until, _login_pause_reason
    left = _login_paused_until - time.monotonic()
    if left > 0:
        raise GarminConnectAuthenticationError(
            f"Inicio de sesión en pausa {max(1, round(left / 60))} min más tras un rechazo de "
            f"Garmin ({_login_pause_reason}). Se reintenta solo al terminar la pausa.")
    if (rec := _call_rec.get()) is not None:
        rec["login"] = True
    try:
        client = _build_client(force_credentials=force_credentials)
    except Exception as exc:
        _login_paused_until = time.monotonic() + _LOGIN_PAUSE_S
        _login_pause_reason = _cause_text(exc)[:160]
        raise
    _login_paused_until, _login_pause_reason = 0.0, ""
    return client


def _cause_text(exc: BaseException) -> str:
    """El error con sus causas encadenadas (p. ej. '... <- 429 Too Many Requests'),
    limpio de datos sensibles: distingue un bloqueo de Garmin de una contraseña mala."""
    parts, seen = [], set()
    while exc is not None and id(exc) not in seen and len(parts) < 4:
        seen.add(id(exc))
        parts.append(f"{type(exc).__name__}: {_scrub(exc)}")
        exc = exc.__cause__ or exc.__context__
    return " <- ".join(parts)


# ---- API personal oficial de Garmin (lecturas) ----------------------------- #
# Desde oct 2026 Garmin da a cada usuario una clave de API para leer sus propios datos
# (Garmin Connect → Configuración → Personal API Key). La clave se crea una vez a mano
# (hay que aceptar los términos); con ella el servidor pide solo un token que dura 24 h
# y lo renueva antes de que venza. Es un RESPALDO: la sesión de siempre (usuario y
# contraseña) responde todo primero; si falla en una lectura de la lista de abajo (token
# vencido, 401/429, inicio de sesión en pausa), responde la API oficial, que usa las mismas
# rutas que la web de Garmin Connect y devuelve el mismo formato. Escrituras y todo lo
# demás siempre con la sesión. Rutas y token tomados del cliente oficial de Garmin
# (github.com/garmin/connect-personal-api-python, Apache-2.0).
GARMIN_PERSONAL_API_KEY = os.environ.get("GARMIN_PERSONAL_API_KEY")
_PAPI_BASE = os.environ.get("GARMIN_PERSONAL_API_BASE_URL",
                            "https://personal.connectapi.garmin.com").rstrip("/")
_PAPI_TOKEN_PATH = "/personalapitoken-service/personal-api/personal-api-key/token"
_PAPI_REFRESH_S = 3600          # se renueva si le queda menos de 1 h
_D = r"\d{4}-\d{2}-\d{2}"
_PAPI_ROUTES = tuple(re.compile(p) for p in (
    rf"/hrv-service/hrv/{_D}",
    rf"/hrv-service/hrv/daily/{_D}/{_D}",
    r"/activitylist-service/activities/search/activities",
    r"/activity-service/activity/\d+",
    r"/activity-service/activity/\d+/workouts",
    r"/download-service/files/activity/\d+",
    r"/wellness-service/wellness/bodyBattery/reports/daily",
    rf"/metrics-service/metrics/maxmet/daily/{_D}/{_D}",
    rf"/usersummary-service/stats/(steps|stress|hydration)/daily/{_D}/{_D}",
    rf"/weight-service/weight/range/{_D}/{_D}",
    rf"/fitnessage-service/fitnessage/v2/{_D}",
    r"/userprofile-service/userprofile/settings",
    r"/biometric-service/heartRateZones/v2",
    rf"/periodichealth-service/menstrualcycle/(summary|dayview)/{_D}",
    rf"/wellness-service/wellness/daily/spo2acclimation/{_D}",
))
_papi_lock = threading.Lock()
_papi_token: dict[str, Any] = {"value": None, "exp": 0.0, "at": None}
_papi_stats: dict[str, Any] = {"official": 0, "official_errors": 0,
                               "last_session_error": None, "last_official_error": None}


def _papi_routable(path: str) -> bool:
    p = str(path).split("?", 1)[0]
    return bool(GARMIN_PERSONAL_API_KEY) and any(rx.fullmatch(p) for rx in _PAPI_ROUTES)


def _jwt_exp(token: str) -> float:
    import base64
    try:
        part = token.split(".")[1]
        return float(json.loads(base64.urlsafe_b64decode(part + "=" * (-len(part) % 4)))["exp"])
    except Exception:  # noqa: BLE001
        return time.time() + 23 * 3600


def _papi_bearer(force: bool = False) -> str:
    """Token vigente de la API oficial; pide uno nuevo con la clave si no hay o vence en
    menos de 1 h. Vive en memoria: tras un reinicio se pide otro (una llamada)."""
    with _papi_lock:
        if not force and _papi_token["value"] and _papi_token["exp"] - time.time() > _PAPI_REFRESH_S:
            return _papi_token["value"]
        req = urllib.request.Request(
            _PAPI_BASE + _PAPI_TOKEN_PATH, method="POST", data=b"",
            headers={"Accept": "*/*", "Authorization": f"ApiKey {GARMIN_PERSONAL_API_KEY}"})
        with urllib.request.urlopen(req, timeout=20) as r:
            tok = r.read().decode().strip()
        if not tok or "." not in tok:
            raise RuntimeError("La API oficial de Garmin no devolvió un token válido.")
        _papi_token.update(value=tok, exp=_jwt_exp(tok),
                           at=datetime.now(timezone.utc).isoformat(timespec="minutes"))
        return tok


def _papi_get(path: str, params: Any = None, raw: bool = False) -> Any:
    """GET a la API oficial. Ante un 401 renueva el token y reintenta una vez."""
    url = _PAPI_BASE + path
    if params:
        url += "?" + urllib.parse.urlencode(params, doseq=True)
    for attempt in (0, 1):
        req = urllib.request.Request(url, headers={
            "Authorization": f"Bearer {_papi_bearer(force=attempt == 1)}",
            "Accept": "*/*" if raw else "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                body = r.read()
        except urllib.error.HTTPError as e:
            if e.code == 401 and attempt == 0:
                continue
            raise
        if raw:
            return body
        return json.loads(body) if body else None
    return None


class _RoutedClient:
    """Envuelve el cliente HTTP de garminconnect. La sesión de siempre (usuario y
    contraseña) responde todo primero; la API oficial es solo un respaldo: si la sesión
    falla en una lectura que la API oficial cubre, responde ella. inner=None: no hay
    sesión (el inicio de sesión falló o está en pausa) y solo responden las lecturas
    oficiales."""

    def __init__(self, inner: Any):
        self._inner = inner

    def __getattr__(self, name: str) -> Any:
        if self._inner is None:
            raise GarminConnectAuthenticationError(
                "Sin sesión de Garmin y esta consulta no la cubre la API oficial.")
        return getattr(self._inner, name)

    def _read(self, attr: str, path: str, kw: dict, raw: bool) -> Any:
        if self._inner is not None:
            try:
                return getattr(self._inner, attr)(path, **kw)
            except Exception as e:  # noqa: BLE001
                if not _papi_routable(path):
                    raise
                _papi_stats["last_session_error"] = _scrub(e)[:160]
                session_error = e
        else:
            if not _papi_routable(path):
                return self.__getattr__(attr)(path, **kw)
            session_error = None
        try:
            out = _papi_get(path, kw.get("params"), raw)
        except Exception as e:  # noqa: BLE001
            _papi_stats["official_errors"] += 1
            _papi_stats["last_official_error"] = _scrub(e)[:160]
            if session_error is not None:
                raise session_error
            raise
        _papi_stats["official"] += 1
        logging.getLogger("garmin_mcp").warning(
            "La sesión no respondió; respondió la API oficial (%s).", path.split("/")[1])
        return out

    def connectapi(self, path: str, **kw: Any) -> Any:
        return self._read("connectapi", path, kw, raw=False)

    def download(self, path: str, **kw: Any) -> Any:
        return self._read("download", path, kw, raw=True)

    def request(self, method: str, domain: str, path: str, **kw: Any) -> Any:
        if str(method).upper() == "GET" and self._inner is None and _papi_routable(path):
            return _JsonResponse(_papi_get(path, kw.get("params")))
        return self.__getattr__("request")(method, domain, path, **kw)


class _JsonResponse:
    """Respuesta mínima para quien llama client.request(...).json()."""

    def __init__(self, data: Any):
        self._data = data
        self.status_code = 200
        self.content = b"" if data is None else json.dumps(data).encode()

    def json(self) -> Any:
        return self._data


def _route(g: Garmin) -> Garmin:
    if GARMIN_PERSONAL_API_KEY and not isinstance(getattr(g, "client", None), _RoutedClient):
        g.client = _RoutedClient(g.client)
    return g


def _official_only() -> Garmin:
    g = Garmin(is_cn=GARMIN_IS_CN)
    g.client = _RoutedClient(None)
    return g


def _get_client() -> Garmin:
    global _client
    with _lock:
        if _client is None:
            try:
                _client = _route(_login())
            except (GarminConnectAuthenticationError, GarminConnectConnectionError):
                # Sin sesión, las lecturas que cubre la API oficial siguen funcionando.
                # No se guarda: el inicio de sesión se reintenta al acabar la pausa.
                if GARMIN_PERSONAL_API_KEY:
                    return _official_only()
                raise
        return _client


def _reset_client() -> None:
    global _client
    with _lock:
        _client = None


def _call(method: str, *args, **kwargs) -> Any:
    """_call_garmin midiendo cuánto tarda, para el registro de llamadas."""
    t0, ok = time.perf_counter(), False
    try:
        out = _call_garmin(method, *args, **kwargs)
        ok = True
        return out
    finally:
        if (rec := _call_rec.get()) is not None:
            rec["garmin"].append(((time.perf_counter() - t0) * 1000, ok))


def _call_garmin(method: str, *args, **kwargs) -> Any:
    """Llama un método del cliente. Si la auth falla (p. ej. token caducado o
    invalidado por un cambio de contraseña), reconstruye forzando login con
    credenciales —auto-recuperación— y reintenta una vez."""
    global _client
    stale = _get_client()
    try:
        return _resolve(stale, method)(*args, **kwargs)
    except GarminConnectAuthenticationError:
        with _lock:
            # Solo el primer hilo que ve el fallo vuelve a iniciar sesión; los demás
            # reutilizan el cliente nuevo (evita ráfagas de login que bloquean la cuenta).
            if _client is stale or _client is None:
                _client = _route(_login(force_credentials=True))
            fresh = _client
        return _resolve(fresh, method)(*args, **kwargs)


def _resolve(obj: Any, method: str):
    """Método del cliente por nombre; admite 'client.put' para peticiones que la librería
    no envuelve todavía."""
    for part in method.split("."):
        obj = getattr(obj, part)
    return obj


_SCRUB = (
    (re.compile(r"[\w.+-]+@[\w-]+\.[\w.]+"), "<email>"),                    # correos
    (re.compile(r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-"
                r"[0-9a-fA-F]{12}\b"), "<id>"),                                # UUID de Garmin
    (re.compile(r"[A-Za-z0-9+_=-]{32,}"), "<token>"),                         # tokens / secretos
    (re.compile(r"\?[^\s'\"]*"), ""),                                         # query strings
)


def _scrub(text: Any) -> str:
    """Limpia un mensaje de error antes de devolverlo: sin correos, UUID, tokens,
    parámetros de URL ni la ruta secreta del conector."""
    t = str(text)
    if MCP_PATH.rstrip("/") != "/mcp":
        t = t.replace(MCP_PATH, "/mcp/***")
    for rx, sub in _SCRUB:
        t = rx.sub(sub, t)
    return t[:300]


def _err(e: Exception) -> dict:
    """Mensajes de error accionables (detalle limpio de datos sensibles)."""
    if (rec := _call_rec.get()) is not None:
        rec["error"] = _error_tag(e)
    if isinstance(e, ValueError):
        return {"error": _scrub(e)}
    if isinstance(e, GarminConnectAuthenticationError):
        cause = _cause_text(e)
        if "en pausa" in cause:
            return {"error": "Garmin rechazó hace poco el inicio de sesión y el servidor está "
                              "en pausa para no bloquear la cuenta. Espera unos minutos.",
                    "detail": cause}
        if any(k in cause for k in ("429", "Too Many", "TooMany", "rate")):
            return {"error": "Garmin está limitando los inicios de sesión (429). No es la "
                              "contraseña: espera (a veces hasta una hora) sin reintentar.",
                    "detail": cause}
        return {"error": "Autenticación con Garmin fallida incluso tras intentar re-login. "
                          "Revisa el detalle: si no es un bloqueo temporal, verifica "
                          "GARMIN_EMAIL/GARMIN_PASSWORD (o GARMIN_TOKENS) en el servidor.",
                "detail": cause}
    if isinstance(e, GarminConnectTooManyRequestsError):
        return {"error": "Garmin respondió 429 (demasiadas solicitudes). Espera unos "
                          "minutos antes de reintentar.", "detail": _scrub(e)}
    if isinstance(e, GarminConnectConnectionError):
        return {"error": "Error de conexión con Garmin Connect. Reintenta más tarde.",
                "detail": _scrub(e)}
    return {"error": f"Error inesperado: {type(e).__name__}", "detail": _scrub(e)}


# --------------------------------------------------------------------------- #
# Utilidades
# --------------------------------------------------------------------------- #
def _today() -> str:
    # Fecha local del usuario (evita adelantarse de día por el UTC del servidor).
    return (datetime.now(timezone.utc) + timedelta(hours=TZ_OFFSET)).date().isoformat()


def _d(value: Optional[str]) -> str:
    """Normaliza una fecha a ISO 'YYYY-MM-DD' (hoy si es None)."""
    if not value:
        return _today()
    return datetime.fromisoformat(value).date().isoformat()


# Claves voluminosas (series por punto / polilíneas GPS) que conviene descartar.
_BULKY_KEYS = {
    "metricDescriptors", "activityDetailMetrics", "geoPolylineDTO",
    "polyline", "samples", "detailsAvailable", "metrics",
}


# Identificadores de la cuenta y del reloj: no aportan al análisis y no deben salir
# del servidor (quedan en el historial de los chats).
_PII_KEYS = {
    "userProfilePK", "userProfilePk", "userProfileId", "userId", "ownerId",
    "ownerDisplayName", "ownerFullName", "ownerProfileImageUrlSmall",
    "ownerProfileImageUrlMedium", "ownerProfileImageUrlLarge", "displayName",
    "fullName", "firstName", "lastName", "emailAddress", "email", "deviceId",
    "unitId", "serialNumber", "activityUUID", "userProfileImageUrl",
}


def _strip(obj: Any) -> Any:
    """Quita recursivamente claves voluminosas (para no inflar el contexto) e
    identificadores de la cuenta y del reloj."""
    if isinstance(obj, dict):
        return {k: _strip(v) for k, v in obj.items()
                if k not in _BULKY_KEYS and k not in _PII_KEYS}
    if isinstance(obj, list):
        return [_strip(v) for v in obj]
    return obj


def _pace(speed_mps: Optional[float]) -> Optional[str]:
    """Convierte velocidad (m/s) a ritmo min/km 'M:SS'."""
    if not speed_mps:
        return None
    sec = 1000.0 / speed_mps
    return f"{int(sec // 60)}:{int(sec % 60):02d}"


def _lthr_pace(speed: Optional[float]) -> Optional[str]:
    """Ritmo de umbral a partir del campo 'speed' de Garmin, que a veces viene escalado
    (valores ~0.37 en vez de ~3.7 m/s). Se autocorrige validando que el ritmo sea
    plausible para correr (2:00–20:00/km)."""
    if not speed:
        return None
    sec = 1000.0 / float(speed)
    if sec > 1200:  # >20:00/km imposible para umbral -> el valor venía /10
        sec = 1000.0 / (float(speed) * 10)
    if sec < 120 or sec > 1200:
        return None
    return f"{int(sec // 60)}:{int(sec % 60):02d}"


def _effort(a: dict) -> dict:
    """Esfuerzo percibido (1-10) y "cómo te sentiste", como los registra el reloj al final de
    la actividad o garmin_update_activity. Garmin solo los trae en el DETALLE de la actividad
    (summaryDTO, o metadataDTO en algunas cuentas), no en la lista: sin detalle no se
    devuelven las claves (no se sabe); con detalle, None = no registrado y el coach lo pregunta."""
    s, md = a.get("summaryDTO"), a.get("metadataDTO")
    if not isinstance(s, dict) and not isinstance(md, dict):
        return {}
    s, md = s or {}, md or {}
    rpe = s.get("directWorkoutRpe", md.get("workoutRpe"))
    feel = s.get("directWorkoutFeel", md.get("workoutFeel"))
    return {"rpe": rpe / 10 if isinstance(rpe, (int, float)) and rpe > 0 else None,
            "feel": _FEEL_NAME.get(feel)}


def _slim_activity_raw(a: dict) -> dict:
    """Resumen compacto de una actividad. Acepta tanto el formato plano de la lista de
    actividades como el de get_activity, que anida los datos en 'summaryDTO'."""
    src = {**a, **(a.get("summaryDTO") or {})}
    if not src.get("activityType") and src.get("activityTypeDTO"):
        src["activityType"] = src["activityTypeDTO"]

    def g(*keys, default=None):
        for k in keys:
            if src.get(k) is not None:
                return src[k]
        return default

    return {
        "activity_id": g("activityId"),
        "name": g("activityName"),
        "type": (g("activityType") or {}).get("typeKey"),
        "start_local": g("startTimeLocal"),
        "distance_km": round(g("distance") / 1000.0, 2) if g("distance") else None,
        "duration_min": round(g("duration") / 60.0, 1) if g("duration") else None,
        "avg_pace_min_km": _pace(g("averageSpeed")),
        "avg_hr": g("averageHR"),
        "max_hr": g("maxHR"),
        "avg_cadence_spm": g("averageRunningCadenceInStepsPerMinute", "averageRunCadence"),
        "elev_gain_m": g("elevationGain"),
        "avg_power_w": g("avgPower", "averagePower"),
        "norm_power_w": g("normPower", "normalizedPower"),
        "aerobic_te": g("aerobicTrainingEffect", "trainingEffect"),
        "anaerobic_te": g("anaerobicTrainingEffect"),
        "training_load": g("activityTrainingLoad"),
        "vo2max": g("vO2MaxValue"),
        "calories": g("calories"),
        # Biomecánica (cuando está disponible)
        "ground_contact_ms": g("avgGroundContactTime", "groundContactTime"),
        "vertical_osc_cm": g("avgVerticalOscillation", "verticalOscillation"),
        "vertical_ratio_pct": g("avgVerticalRatio", "verticalRatio"),
        "stride_length_cm": g("avgStrideLength", "strideLength"),
        "gct_balance": _gct_balance(g(*_GCT_BAL_KEYS)),
        **_effort(a),
    }


# --------------------------------------------------------------------------- #
# Catálogo oficial de ejercicios (FIT SDK de Garmin) y validaciones
# --------------------------------------------------------------------------- #
# El catálogo NO se distribuye con el repo (licencia del FIT SDK): build_exercise_catalog.py
# lo genera al construir la imagen desde el paquete oficial garmin-fit-sdk.
_CATALOG_PATH = Path(__file__).with_name("garmin_exercise_catalog.json")
try:
    CATALOG: dict[str, set[str]] = {
        k: set(v) for k, v in json.loads(_CATALOG_PATH.read_text()).items()
    }
except (OSError, ValueError):
    CATALOG = {}
_ALL_NAMES: dict[str, str] = {n: c for c, names in CATALOG.items() for n in names}
WATCH_NAME_LIMIT = 30   # el reloj corta los nombres de entrenamiento a 30 caracteres


def _norm(s: Optional[str]) -> str:
    """El buscador de Garmin ignora mayúsculas, espacios y guiones: replicamos eso."""
    return (s or "").strip().upper().replace(" ", "_").replace("-", "_")


def validate_exercise(category: str, exercise: Optional[str]) -> Optional[str]:
    """None si es válido; si no, un mensaje con sugerencias concretas."""
    if not CATALOG:
        return None  # sin catálogo (no se generó en el build): no se valida
    cat = _norm(category)
    if cat not in CATALOG:
        sug = difflib.get_close_matches(cat, CATALOG.keys(), n=3, cutoff=0.6)
        return f"Categoría '{category}' no existe. ¿Quisiste decir: {', '.join(sug) or 'ninguna parecida'}?"
    if not exercise:
        return None  # solo categoría: Garmin lo acepta (se verá genérico en el reloj)
    ex = _norm(exercise)
    if ex in CATALOG[cat]:
        return None
    if ex in _ALL_NAMES:
        return f"'{ex}' existe pero en la categoría {_ALL_NAMES[ex]}, no en {cat}."
    sug_cat = difflib.get_close_matches(ex, CATALOG[cat], n=4, cutoff=0.5)
    sug_all = [f"{n} ({_ALL_NAMES[n]})"
               for n in difflib.get_close_matches(ex, _ALL_NAMES.keys(), n=3, cutoff=0.6)
               if n not in sug_cat]
    sug = sug_cat + sug_all
    return (f"Ejercicio '{exercise}' no existe en {cat}; Garmin lo descartaría en silencio. "
            f"Sugerencias: {', '.join(sug) or 'ninguna parecida; usa solo la categoría'}.")


def check_workout_name(name: str) -> Optional[str]:
    if len(name) > WATCH_NAME_LIMIT:
        return (f"Aviso: el nombre tiene {len(name)} caracteres; el reloj mostrará solo "
                f"'{name[:WATCH_NAME_LIMIT]}'.")
    return None


def validate_strength_payload(name: str, exercises: list) -> Optional[dict]:
    """Valida TODO antes de subir. Si hay errores no se sube nada (evita workouts a medias)."""
    errors = []
    for i, e in enumerate(exercises, 1):
        msg = validate_exercise(e.get("category", ""), e.get("exercise"))
        if msg:
            errors.append({"posicion": i, "category": e.get("category"),
                           "exercise": e.get("exercise"), "error": msg})
    if errors:
        return {"error": "Nombres de ejercicio inválidos; no se subió nada.", "detalles": errors}
    return None


PW_HR_PLAUSIBLE = 30.0  # % ; más allá de ±30 no es fisiología, es sensor o columna errónea


def sanitize_pw_hr(value: Optional[float]) -> dict:
    """{'aerobic_decoupling_pw_hr_pct': valor|None, 'pw_hr_note': ...}."""
    if value is None:
        return {"aerobic_decoupling_pw_hr_pct": None, "pw_hr_note": "sin datos de potencia"}
    if abs(value) > PW_HR_PLAUSIBLE:
        return {"aerobic_decoupling_pw_hr_pct": None,
                "pw_hr_note": f"valor {value:.1f}% fuera de rango fisiológico; descartado, usa Pa:HR"}
    return {"aerobic_decoupling_pw_hr_pct": round(value, 1), "pw_hr_note": None}


def summary_from_splits(typed_splits: list) -> dict:
    """Reconstruye un resumen básico cuando get_activity devuelve todo null."""
    runs = [s for s in typed_splits if s.get("type", "").startswith("INTERVAL_")]
    if not runs:
        return {}
    dist = sum(s.get("distance", 0) or 0 for s in runs)
    dur = sum(s.get("duration", 0) or 0 for s in runs)
    hr_w = sum((s.get("averageHR") or 0) * (s.get("duration") or 0) for s in runs)
    pace = dur / (dist / 1000) if dist else None
    return {
        "distance_km": round(dist / 1000, 2),
        "duration_min": round(dur / 60, 1),
        "avg_hr": round(hr_w / dur) if dur else None,
        "max_hr": max((s.get("maxHR") or 0) for s in runs) or None,
        "avg_pace_min_km": f"{int(pace // 60)}:{int(pace % 60):02d}" if pace else None,
        "source": "reconstruido desde splits (summary original vino vacío)",
    }


def summary_is_empty(summary: dict) -> bool:
    return all(v is None for k, v in summary.items() if k not in ("activity_id", "name"))


_INT_KEYS = {"avg_hr", "max_hr", "avg_cadence_spm", "elev_gain_m", "avg_power_w",
             "norm_power_w", "calories", "ground_contact_ms", "stride_length_cm"}


def _slim_activity(a: dict) -> dict:
    """_slim_activity_raw + redondeo (Garmin entrega floats de 15 decimales que solo
    inflan el contexto)."""
    out = _slim_activity_raw(a)
    for k, v in out.items():
        if isinstance(v, float):
            out[k] = round(v) if k in _INT_KEYS else round(v, 2 if k == "distance_km" else 1)
    return out


def _hms(seconds: Optional[float]) -> Optional[str]:
    if not seconds:
        return None
    s = int(round(seconds))
    h, rem = divmod(s, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def _fmt_race_predictions(rp: Any) -> Any:
    """Tiempos de predicción en h:mm:ss con ritmo, en vez de segundos crudos."""
    if not isinstance(rp, dict):
        return _strip(rp)
    dist = {"5K": ("time5K", 5.0), "10K": ("time10K", 10.0),
            "21K": ("timeHalfMarathon", 21.0975), "42K": ("timeMarathon", 42.195)}
    out = {"as_of": rp.get("calendarDate")}
    for label, (key, km) in dist.items():
        sec = rp.get(key)
        if sec:
            p = sec / km
            out[label] = {"time": _hms(sec), "pace": f"{int(p // 60)}:{int(p % 60):02d}/km"}
    return out


def _primary(dto_map: Optional[dict]) -> dict:
    """Entrada del dispositivo principal en los mapas {deviceId: {...}} de Garmin."""
    vals = [v for v in (dto_map or {}).values() if isinstance(v, dict)]
    for v in vals:
        if v.get("primaryTrainingDevice"):
            return v
    return vals[0] if vals else {}


def _latest_vo2max(cdate: str, days_back: int = 30) -> dict:
    """VO2max de carrera más reciente hasta cdate. Garmin solo lo guarda los días en que
    lo recalcula (tras carreras con GPS), así que se busca hacia atrás en un rango."""
    d1 = _iso(cdate)
    d0 = d1 - timedelta(days=days_back)
    try:
        raw = _call("get_max_metrics_range", d0.isoformat(), d1.isoformat())
        rows = _rows_by_date(raw)
        for iso in sorted(rows, reverse=True):
            v = _rfirst(rows[iso], "vo2MaxPreciseValue", "vo2MaxValue")
            if isinstance(v, (int, float)):
                return {"vo2max_running": v, "as_of": iso}
    except Exception:  # noqa: BLE001 — sin método de rango: día a día (3 días)
        pass
    for back in range(0, 4):
        iso = (d1 - timedelta(days=back)).isoformat()
        try:
            m = _call("get_max_metrics", iso)
        except Exception:  # noqa: BLE001
            continue
        rec = m[0] if isinstance(m, list) and m else m
        g = (rec or {}).get("generic") or {} if isinstance(rec, dict) else {}
        v = g.get("vo2MaxPreciseValue") or g.get("vo2MaxValue")
        if v:
            return {"vo2max_running": v, "as_of": iso}
    return {"vo2max_running": None}


def _lt_compact() -> dict:
    """Umbral de lactato vigente (FC, ritmo, potencia) en formato legible."""
    lt = _call("get_lactate_threshold", latest=True) or {}
    shr = lt.get("speed_and_heart_rate") or {}
    pw = lt.get("power") or {}
    return {
        "threshold_hr_bpm": shr.get("heartRate"),
        "threshold_pace_min_km": _lthr_pace(shr.get("speed")),
        "measured_on": (shr.get("calendarDate") or "")[:10] or None,
        "functional_threshold_power_w": pw.get("functionalThresholdPower"),
        "power_to_weight": round(pw["powerToWeight"], 2) if pw.get("powerToWeight") else None,
        "weight_kg": pw.get("weight"),
    }


def _garmin_hr_zones() -> Optional[dict]:
    """Las 5 zonas de FC que el corredor tiene configuradas en Garmin, leídas de su última
    carrera (Garmin guarda el límite inferior de cada zona con la actividad)."""
    acts = _call("get_activities", 0, 10, "running") or []
    acts = acts if isinstance(acts, list) else acts.get("activityList", [])
    for a in acts:
        aid = a.get("activityId")
        z = _call("get_activity_hr_in_timezones", aid) if aid else None
        if not isinstance(z, list):
            continue
        lows = sorted((r.get("zoneNumber"), r.get("zoneLowBoundary")) for r in z
                      if isinstance(r, dict) and isinstance(r.get("zoneLowBoundary"), (int, float)))
        if len(lows) < 5:
            continue
        zones = [{"zone": n, "from_bpm": int(lo),
                  "to_bpm": int(lows[i + 1][1]) - 1 if i + 1 < len(lows) else None}
                 for i, (n, lo) in enumerate(lows)]
        return {"zones": zones,
                "from_activity": (a.get("startTimeLocal") or "")[:10] or None,
                "note": "Zonas configuradas en Garmin (por % de FC máxima, de reserva o de "
                        "umbral, según el usuario). Z1-Z2 suave, Z3 moderado; el trabajo de "
                        "umbral va alrededor de la FC de umbral (threshold_hr_zone) y el de "
                        "VO2max por encima."}
    return None


_ENDURANCE_LEVELS = (("elite", "classificationLowerLimitElite"),
                     ("superior", "classificationLowerLimitSuperior"),
                     ("experto", "classificationLowerLimitExpert"),
                     ("muy entrenado", "classificationLowerLimitWellTrained"),
                     ("entrenado", "classificationLowerLimitTrained"),
                     ("intermedio", "classificationLowerLimitIntermediate"))


def _endurance_level(dto: dict) -> dict:
    """Nivel de endurance score según los umbrales que manda Garmin con el dato."""
    sc = dto.get("overallScore")
    if not isinstance(sc, (int, float)):
        return {"score": None}
    label = next((name for name, k in _ENDURANCE_LEVELS
                  if isinstance(dto.get(k), (int, float)) and sc >= dto[k]), "recreativo")
    nxt = next((dto[k] for _, k in reversed(_ENDURANCE_LEVELS)
                if isinstance(dto.get(k), (int, float)) and dto[k] > sc), None)
    return {"date": dto.get("calendarDate"), "score": sc, "level": label,
            "next_level_at": nxt}


def _stress_pcts(s: dict) -> dict:
    """% del tiempo medido en cada zona de estrés de Garmin (0-25 reposo, 26-50 bajo,
    51-75 medio, 76-100 alto), a partir de stressValuesArray."""
    vals = [p[1] for p in (s.get("stressValuesArray") or [])
            if isinstance(p, list) and len(p) > 1 and isinstance(p[1], (int, float))
            and 0 <= p[1] <= 100]
    if not vals:
        return {"rest_pct": None, "low_pct": None, "medium_pct": None, "high_pct": None}
    n = len(vals)
    pct = lambda lo, hi: round(100 * sum(lo <= v <= hi for v in vals) / n)  # noqa: E731
    return {"rest_pct": pct(0, 25), "low_pct": pct(26, 50), "medium_pct": pct(51, 75),
            "high_pct": pct(76, 100)}


def _slim_training_status(ts: Any) -> Any:
    """Resumen legible de get_training_status (el crudo trae ids, URLs de imágenes y
    duplicados por dispositivo)."""
    if not isinstance(ts, dict):
        return _strip(ts)
    st = _primary((ts.get("mostRecentTrainingStatus") or {}).get("latestTrainingStatusData"))
    acwr = st.get("acuteTrainingLoadDTO") or {}
    lb = _primary((ts.get("mostRecentTrainingLoadBalance") or {})
                  .get("metricsTrainingLoadBalanceDTOMap"))
    vo2 = ts.get("mostRecentVO2Max") or {}
    acc = vo2.get("heatAltitudeAcclimation") or ts.get("heatAltitudeAcclimationDTO") or {}

    def _lvl(v):
        return round(v) if isinstance(v, (int, float)) else v

    return {
        "status": st.get("trainingStatusFeedbackPhrase"),
        "status_since": st.get("sinceDate"),
        "fitness_trend": st.get("fitnessTrend"),
        "training_paused": st.get("trainingPaused"),
        "load": {
            "acute": acwr.get("dailyTrainingLoadAcute"),
            "chronic": acwr.get("dailyTrainingLoadChronic"),
            "chronic_optimal_range": [_lvl(acwr.get("minTrainingLoadChronic")),
                                      _lvl(acwr.get("maxTrainingLoadChronic"))],
            "acwr": acwr.get("dailyAcuteChronicWorkloadRatio"),
            "acwr_status": acwr.get("acwrStatus"),
        },
        "load_balance_4w": {
            "feedback": lb.get("trainingBalanceFeedbackPhrase"),
            "aerobic_low": [_lvl(lb.get("monthlyLoadAerobicLow")),
                            lb.get("monthlyLoadAerobicLowTargetMin"),
                            lb.get("monthlyLoadAerobicLowTargetMax")],
            "aerobic_high": [_lvl(lb.get("monthlyLoadAerobicHigh")),
                             lb.get("monthlyLoadAerobicHighTargetMin"),
                             lb.get("monthlyLoadAerobicHighTargetMax")],
            "anaerobic": [_lvl(lb.get("monthlyLoadAnaerobic")),
                          lb.get("monthlyLoadAnaerobicTargetMin"),
                          lb.get("monthlyLoadAnaerobicTargetMax")],
            "format": "[valor, objetivo_min, objetivo_max]",
        } if lb else None,
        "vo2max_running": (vo2.get("generic") or {}).get("vo2MaxPreciseValue"),
        "acclimation": {
            "altitude_pct": acc.get("acclimationPercentage"),
            "altitude_m": acc.get("altitudeAcclimation"),
            "current_altitude_m": acc.get("currentAltitude"),
            "altitude_trend": acc.get("altitudeTrend"),
            "heat_pct": acc.get("heatAcclimationPercentage"),
            "heat_trend": acc.get("heatTrend"),
        } if acc else None,
    }


# --------------------------------------------------------------------------- #
# Clima de la sesión (Open-Meteo) — usado por garmin_get_activity_analysis
# --------------------------------------------------------------------------- #
# Garmin asigna el clima de la estación meteorológica más cercana, que puede estar a
# decenas de km y a otra altitud.
# Open-Meteo modela la rejilla en el punto exacto de la actividad.
# Docs: https://open-meteo.com/en/docs y https://open-meteo.com/en/docs/historical-weather-api
OM_FORECAST_URL = "https://api.open-meteo.com/v1/forecast"        # past_days hasta 92
OM_ARCHIVE_URL = "https://archive-api.open-meteo.com/v1/archive"  # reanálisis (ERA5 ~5 días de retraso)
OM_RECENT_DAYS = 5          # <= este número de días: forecast con past_days; si no, archive
OM_PAST_DAYS_MAX = 92
OM_TIMEOUT_S = 10
OM_HOURLY = ("temperature_2m", "relative_humidity_2m", "dew_point_2m",
             "apparent_temperature", "wind_speed_10m")
STATION_WARN_KM = 15.0


def _haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r = 6371.0088
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))


def _f_to_c(v: Any) -> Optional[float]:
    return round((v - 32) * 5 / 9, 1) if isinstance(v, (int, float)) else None


def _iso_utc_epoch(ts: Optional[str]) -> Optional[float]:
    """'2026-11-15T11:30:23.0' (GMT) -> epoch s."""
    if not ts:
        return None
    try:
        return datetime.fromisoformat(str(ts).split(".")[0]).replace(
            tzinfo=timezone.utc).timestamp()
    except ValueError:
        return None


def _activity_place_time(full: Any, typed: list) -> dict:
    """Coordenadas de inicio y ventana UTC de la actividad. Usa summaryDTO y, si falta,
    los splits tipados."""
    src = {}
    if isinstance(full, dict):
        src = {**full, **(full.get("summaryDTO") or {})}
    lat, lon = src.get("startLatitude"), src.get("startLongitude")
    if lat is None or lon is None:
        for sp in typed or []:
            if sp.get("startLatitude") is not None and sp.get("startLongitude") is not None:
                lat, lon = sp["startLatitude"], sp["startLongitude"]
                break
    t0 = _iso_utc_epoch(src.get("startTimeGMT"))
    dur = src.get("elapsedDuration") or src.get("duration")
    t1 = t0 + dur if (t0 is not None and dur) else None
    if typed:
        starts = [_iso_utc_epoch(x.get("startTimeGMT")) for x in typed]
        ends = [_iso_utc_epoch(x.get("endTimeGMT")) for x in typed]
        starts = [x for x in starts if x is not None]
        ends = [x for x in ends if x is not None]
        t0 = t0 if t0 is not None else (min(starts) if starts else None)
        t1 = t1 if t1 is not None else (max(ends) if ends else None)
    return {"lat": lat, "lon": lon, "t0": t0, "t1": t1 or t0}


_om_cache: dict[str, tuple[float, dict]] = {}


def _om_get(url: str, params: dict) -> dict:
    """GET a Open-Meteo con caché en memoria (el pasado no cambia) y dos reintentos si
    responde 429: desde un servidor compartido como Render el límite se alcanza a ratos."""
    q = urllib.parse.urlencode(params)
    key = f"{url}?{q}"
    hit = _om_cache.get(key)
    ttl = 12 * 3600 if url == OM_ARCHIVE_URL else 1800
    if hit and time.time() - hit[0] < ttl:
        return hit[1]
    req = urllib.request.Request(key, headers={"User-Agent": "garmin-mcp"})
    for wait in (2.0, 5.0, None):
        try:
            with urllib.request.urlopen(req, timeout=OM_TIMEOUT_S) as r:
                data = json.loads(r.read().decode("utf-8"))
            break
        except urllib.error.HTTPError as e:
            if e.code != 429 or wait is None:
                raise
            time.sleep(wait)
    if len(_om_cache) > 200:
        _om_cache.pop(next(iter(_om_cache)))
    _om_cache[key] = (time.time(), data)
    return data


def _om_fetch(lat: float, lon: float, t0: float, t1: float,
              hourly: tuple = OM_HOURLY) -> tuple[dict, str]:
    """Pide la serie horaria a Open-Meteo. Devuelve (json, endpoint usado)."""
    d0 = datetime.fromtimestamp(t0, timezone.utc).date()
    d1 = datetime.fromtimestamp(t1, timezone.utc).date()
    days_ago = (datetime.now(timezone.utc).date() - d0).days
    # 2 decimales (~1 km): suficiente para el clima (rejilla de 1-11 km) y no revela
    # a Open-Meteo el punto exacto de salida (a menudo la casa).
    base = {"latitude": round(lat, 2), "longitude": round(lon, 2),
            "hourly": ",".join(hourly), "timezone": "GMT",
            "timeformat": "unixtime", "wind_speed_unit": "kmh"}

    def forecast() -> dict:
        return _om_get(OM_FORECAST_URL, {**base, "past_days": min(days_ago + 1, OM_PAST_DAYS_MAX),
                                         "forecast_days": 1})

    def archive() -> dict:
        return _om_get(OM_ARCHIVE_URL, {**base, "start_date": d0.isoformat(),
                                        "end_date": d1.isoformat()})

    if days_ago <= OM_RECENT_DAYS:
        return forecast(), "forecast"
    data = archive()
    temps = (data.get("hourly") or {}).get("temperature_2m") or []
    if (not temps or all(v is None for v in temps)) and days_ago < OM_PAST_DAYS_MAX:
        return forecast(), "forecast (archive aún sin datos)"
    return data, "archive"


def _om_at(data: dict, epoch: float) -> Optional[dict]:
    """Valores de la hora más cercana a `epoch`."""
    h = data.get("hourly") or {}
    times = h.get("time") or []
    if not times:
        return None
    i = min(range(len(times)), key=lambda k: abs(times[k] - epoch))
    if abs(times[i] - epoch) > 3600:
        return None

    def v(k):
        arr = h.get(k) or []
        return arr[i] if i < len(arr) else None

    return {
        "hour_utc": datetime.fromtimestamp(times[i], timezone.utc).strftime("%Y-%m-%dT%H:%M"),
        "hour_local": datetime.fromtimestamp(times[i] + TZ_OFFSET * 3600,
                                             timezone.utc).strftime("%Y-%m-%dT%H:%M"),
        "temp_c": v("temperature_2m"),
        "rh_pct": v("relative_humidity_2m"),
        "dew_point_c": v("dew_point_2m"),
        "apparent_temp_c": v("apparent_temperature"),
        "wind_kmh": v("wind_speed_10m"),
    }


def _garmin_station(gw: Any, lat: Optional[float], lon: Optional[float]) -> Optional[dict]:
    """Clima de Garmin compactado, en °C, con la distancia de su estación a la actividad."""
    if not isinstance(gw, dict):
        return None
    st = gw.get("weatherStationDTO") or {}
    slat, slon = gw.get("latitude"), gw.get("longitude")
    dist = (round(_haversine_km(lat, lon, slat, slon), 1)
            if None not in (lat, lon, slat, slon) else None)
    return {
        "station_id": st.get("id"),
        "station_name": st.get("name") or None,
        "station_lat": round(slat, 3) if isinstance(slat, (int, float)) else None,
        "station_lon": round(slon, 3) if isinstance(slon, (int, float)) else None,
        "distance_km": dist,
        "observed_utc": gw.get("issueDate"),
        "temp_c": _f_to_c(gw.get("temp")),
        "apparent_temp_c": _f_to_c(gw.get("apparentTemp")),
        "dew_point_c": _f_to_c(gw.get("dewPoint")),
        "rh_pct": gw.get("relativeHumidity"),
        "wind_raw": gw.get("windSpeed"),
        "conditions": (gw.get("weatherTypeDTO") or {}).get("desc"),
        "note": "Garmin entrega °F (convertido a °C); la unidad del viento no está "
                "documentada, por eso va sin convertir.",
    }


def _session_weather(full: Any, typed: list, garmin_weather: Any) -> dict:
    """Bloque `weather`: Open-Meteo en el punto y hora de la actividad (inicio y fin)
    + estación de Garmin con su distancia."""
    pt = _activity_place_time(full, typed)
    lat, lon, t0, t1 = pt["lat"], pt["lon"], pt["t0"], pt["t1"]
    out: dict[str, Any] = {"source": "open-meteo"}
    warnings: list[str] = []

    if lat is None or lon is None:
        out["source"] = None
        warnings.append("La actividad no tiene GPS (cinta o interior): no hay punto "
                        "para consultar Open-Meteo.")
    elif t0 is None:
        out["source"] = None
        warnings.append("No se pudo determinar la hora de inicio de la actividad.")
    else:
        out["location"] = {"lat": round(lat, 2), "lon": round(lon, 2),
                           "precision": "~1 km (redondeado por privacidad)"}
        try:
            data, endpoint = _om_fetch(lat, lon, t0, t1)
            out["endpoint"] = endpoint
            out["grid_elevation_m"] = data.get("elevation")
            out["start"] = _om_at(data, t0)
            out["end"] = _om_at(data, t1)
            if not any(b and b.get("temp_c") is not None for b in (out["start"], out["end"])):
                out["source"] = None
                warnings.append("Open-Meteo no tiene datos para esa fecha y lugar.")
        except (urllib.error.URLError, TimeoutError, ValueError, OSError) as e:
            out["source"] = None
            warnings.append(f"Open-Meteo no respondió ({type(e).__name__}: {_scrub(e)[:120]}).")

    st = _garmin_station(garmin_weather, lat, lon)
    out["garmin_station"] = st
    if st and st.get("distance_km") is not None and st["distance_km"] > STATION_WARN_KM:
        tail = ("usa el de Open-Meteo." if out.get("source") else
                "tómalo con cautela (Open-Meteo no disponible).")
        warnings.append(f"La estación de Garmin está a {st['distance_km']} km de la "
                        f"actividad (> {STATION_WARN_KM:g} km): su clima probablemente "
                        f"no representa el lugar; {tail}")
    out["units"] = {"temp": "°C", "rh": "%", "wind": "km/h (10 m)"}
    out["warnings"] = warnings
    return out


# --------------------------------------------------------------------------- #
# Herramientas — conexión
# --------------------------------------------------------------------------- #
@mcp.tool(
    name="garmin_account_info",
    annotations={"title": "Verificar conexión Garmin", "readOnlyHint": True,
                 "destructiveHint": False, "idempotentHint": True, "openWorldHint": True},
)
def garmin_account_info() -> dict:
    """Verifica que la autenticación con Garmin funciona y devuelve el nombre de la cuenta,
    y si la API personal oficial (respaldo de la sesión) está activa: token y cuántas
    lecturas cubrió porque la sesión falló.

    Returns:
        dict: {"full_name": str, "official_api": {...}} o {"error": str, "detail": str}.
    """
    api = {"configured": bool(GARMIN_PERSONAL_API_KEY)}
    if GARMIN_PERSONAL_API_KEY:
        try:
            _papi_bearer()
            api.update(token_ok=True, token_obtained_utc=_papi_token["at"],
                       token_expires_utc=datetime.fromtimestamp(
                           _papi_token["exp"], timezone.utc).isoformat(timespec="minutes"))
        except Exception as e:  # noqa: BLE001
            api.update(token_ok=False, error=_scrub(e)[:160])
        api.update(role="respaldo: la sesión responde primero; la API oficial solo si la "
                        "sesión falla en una lectura que ella cubre",
                   reads_covered_by_official=_papi_stats["official"],
                   official_errors=_papi_stats["official_errors"],
                   last_session_error=_papi_stats["last_session_error"],
                   last_official_error=_papi_stats["last_official_error"])
    else:
        api["note"] = ("Sin GARMIN_PERSONAL_API_KEY: todas las lecturas usan la sesión de "
                       "Garmin Connect.")
    try:
        return {"full_name": _call("get_full_name"), "official_api": api}
    except Exception as e:  # noqa: BLE001
        return {**_err(e), "official_api": api}


# --------------------------------------------------------------------------- #
# Herramientas — actividades / entrenamiento
# --------------------------------------------------------------------------- #
@mcp.tool(
    name="garmin_list_activities",
    annotations={"title": "Listar actividades recientes", "readOnlyHint": True,
                 "destructiveHint": False, "idempotentHint": True, "openWorldHint": True},
)
def garmin_list_activities(limit: int = 5, activity_type: Optional[str] = None) -> dict:
    """Lista las actividades más recientes (resumen compacto con su activity_id).

    Args:
        limit: Número máximo de actividades a devolver (1-50). Por defecto 5.
        activity_type: Filtro opcional por tipo (p.ej. 'running', 'cycling').

    Returns:
        dict: {"count": int, "activities": [ {activity_id, name, type, start_local,
               distance_km, duration_min, avg_pace_min_km, avg_hr, ...}, ... ] }.
    """
    try:
        limit = max(1, min(int(limit), 50))
        data = _call("get_activities", 0, limit, activity_type)
        items = data if isinstance(data, list) else data.get("activityList", [])
        slim = [_slim_activity(a) for a in items]
        return {"count": len(slim), "activities": slim}
    except Exception as e:  # noqa: BLE001
        return _err(e)


@mcp.tool(
    name="garmin_get_last_activity",
    annotations={"title": "Última actividad", "readOnlyHint": True,
                 "destructiveHint": False, "idempotentHint": True, "openWorldHint": True},
)
def garmin_get_last_activity() -> dict:
    """Devuelve el resumen compacto de la actividad más reciente, incluido su activity_id
    (úsalo luego con garmin_get_activity_analysis).

    Returns:
        dict: resumen de la actividad o {"error": ...}.
    """
    try:
        a = _call("get_last_activity")
        if not a:
            return {"error": "No se encontraron actividades."}
        out = _slim_activity(a)
        if "rpe" not in out and out.get("activity_id"):
            try:   # el esfuerzo percibido solo viene en el detalle de la actividad
                out.update(_effort(_call("get_activity", str(out["activity_id"])) or {}))
            except Exception:  # noqa: BLE001
                pass
        return out
    except Exception as e:  # noqa: BLE001
        return _err(e)


def _r1(v: Any, div: float = 1.0, nd: int = 1) -> Optional[float]:
    if not isinstance(v, (int, float)) or isinstance(v, bool):
        return None
    return int(round(v / div)) if nd == 0 else round(v / div, nd)


def _compact_lap(x: dict, i: int) -> dict:
    """Vuelta o bloque en formato legible (km, min, ritmo, FC, potencia, cadencia)."""
    dist, dur = x.get("distance"), x.get("duration")
    return {k: v for k, v in {
        "n": x.get("lapIndex", i + 1),
        "type": x.get("type") or x.get("intensityType"),
        "start_gmt": (x.get("startTimeGMT") or "")[:19] or None,
        "duration_min": _r1(dur, 60.0),
        "distance_km": _r1(dist, 1000.0, 2),
        "pace_min_km": _pace_from(dur, dist) if dist and dist > 50 else None,
        "avg_hr": _r1(x.get("averageHR"), 1, 0),
        "max_hr": _r1(x.get("maxHR"), 1, 0),
        "avg_power_w": _r1(x.get("averagePower"), 1, 0),
        "norm_power_w": _r1(x.get("normalizedPower"), 1, 0),
        "cadence_spm": _r1(x.get("averageRunCadence"), 1, 0),
        "stride_cm": _r1(x.get("strideLength"), 1, 0),
        "gct_ms": _r1(x.get("groundContactTime"), 1, 0),
        "gct_balance": _gct_balance(_num_of(x, _GCT_BAL_KEYS)),
        "vertical_osc_cm": _r1(_num_of(x, ("verticalOscillation", "avgVerticalOscillation")), 1, 1),
        "vertical_ratio_pct": _r1(_num_of(x, ("verticalRatio", "avgVerticalRatio")), 1, 1),
        "max_cadence_spm": _r1(_num_of(x, ("maxRunCadence", "maxRunningCadenceInStepsPerMinute")), 1, 0),
        "max_power_w": _r1(x.get("maxPower"), 1, 0),
        "gap_min_km": _pace(_num_of(x, ("avgGradeAdjustedSpeed",))),
        "avg_respiration_brpm": _r1(_num_of(x, ("avgRespirationRate",)), 1, 0),
        "step_speed_loss_cm_s": _r1(_num_of(x, ("avgStepSpeedLoss",)), 1, 1),
        "step_speed_loss_pct": _r1(_num_of(x, ("avgStepSpeedLossPercent",)), 1, 1),
    }.items() if v is not None}


# Claves con las que Garmin entrega el balance de tiempo de contacto (izquierda, en %).
# Varían entre resumen y vueltas, así que se prueban todas.
_GCT_BAL_KEYS = ("avgGroundContactBalance", "groundContactBalanceLeft",
                 "avgGroundContactBalanceLeft", "groundContactBalance")


def _num_of(src: dict, keys: tuple) -> Any:
    for k in keys:
        v = src.get(k)
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            return v
    return None


def _gct_balance(left: Any) -> Optional[dict]:
    """Balance izq/der del tiempo de contacto, como en Garmin Connect (49,3 % I / 50,7 % D)."""
    if not isinstance(left, (int, float)) or isinstance(left, bool) or left <= 0:
        return None
    if left > 100:          # algunas respuestas vienen en centésimas (4930 = 49,30 %)
        left = left / 100.0
    if not 30 <= left <= 70:
        return None
    return {"left_pct": round(left, 1), "right_pct": round(100 - left, 1)}


def _minutes(v: Any) -> Optional[float]:
    return _r1(v, 60.0, 1)


# Estadísticas de la pestaña "Estadísticas" de Garmin Connect: (sección, nombre, claves, conversión).
_STAT_FIELDS: tuple = (
    ("time", "total_min", ("duration",), _minutes),
    ("time", "moving_min", ("movingDuration",), _minutes),
    ("time", "elapsed_min", ("elapsedDuration",), _minutes),
    ("pace", "avg_min_km", ("averageSpeed",), _pace),
    ("pace", "avg_moving_min_km", ("averageMovingSpeed",), _pace),
    ("pace", "best_min_km", ("maxSpeed",), _pace),
    ("pace", "gap_min_km", ("avgGradeAdjustedSpeed",), _pace),
    ("heart_rate", "avg_bpm", ("averageHR",), lambda v: _r1(v, 1, 0)),
    ("heart_rate", "max_bpm", ("maxHR",), lambda v: _r1(v, 1, 0)),
    ("heart_rate", "min_bpm", ("minHR",), lambda v: _r1(v, 1, 0)),
    ("running_dynamics", "avg_cadence_spm", ("averageRunCadence", "averageRunningCadenceInStepsPerMinute"), lambda v: _r1(v, 1, 0)),
    ("running_dynamics", "max_cadence_spm", ("maxRunCadence", "maxRunningCadenceInStepsPerMinute"), lambda v: _r1(v, 1, 0)),
    ("running_dynamics", "stride_m", ("strideLength", "avgStrideLength"), lambda v: _r1(v, 100.0, 2)),
    ("running_dynamics", "vertical_ratio_pct", ("verticalRatio", "avgVerticalRatio"), lambda v: _r1(v, 1, 1)),
    ("running_dynamics", "vertical_osc_cm", ("verticalOscillation", "avgVerticalOscillation"), lambda v: _r1(v, 1, 1)),
    ("running_dynamics", "gct_balance", _GCT_BAL_KEYS, _gct_balance),
    ("running_dynamics", "gct_ms", ("groundContactTime", "avgGroundContactTime"), lambda v: _r1(v, 1, 0)),
    ("running_dynamics", "step_speed_loss_cm_s", ("avgStepSpeedLoss",), lambda v: _r1(v, 1, 1)),
    ("running_dynamics", "step_speed_loss_pct", ("avgStepSpeedLossPercent",), lambda v: _r1(v, 1, 1)),
    ("power", "avg_w", ("averagePower", "avgPower"), lambda v: _r1(v, 1, 0)),
    ("power", "max_w", ("maxPower",), lambda v: _r1(v, 1, 0)),
    ("power", "normalized_w", ("normalizedPower", "normPower"), lambda v: _r1(v, 1, 0)),
    ("training_effect", "aerobic", ("trainingEffect", "aerobicTrainingEffect"), lambda v: _r1(v, 1, 1)),
    ("training_effect", "anaerobic", ("anaerobicTrainingEffect",), lambda v: _r1(v, 1, 1)),
    ("training_effect", "load", ("activityTrainingLoad",), lambda v: _r1(v, 1, 0)),
    ("training_effect", "primary_benefit", ("trainingEffectLabel",), lambda v: v),
    ("elevation", "gain_m", ("elevationGain",), lambda v: _r1(v, 1, 0)),
    ("elevation", "loss_m", ("elevationLoss",), lambda v: _r1(v, 1, 0)),
    ("elevation", "min_m", ("minElevation",), lambda v: _r1(v, 1, 0)),
    ("elevation", "max_m", ("maxElevation",), lambda v: _r1(v, 1, 0)),
    ("respiration", "avg_brpm", ("avgRespirationRate",), lambda v: _r1(v, 1, 0)),
    ("respiration", "min_brpm", ("minRespirationRate",), lambda v: _r1(v, 1, 0)),
    ("respiration", "max_brpm", ("maxRespirationRate",), lambda v: _r1(v, 1, 0)),
    ("temperature", "avg_c", ("averageTemperature", "avgTemperature"), lambda v: _r1(v, 1, 1)),
    ("temperature", "min_c", ("minTemperature",), lambda v: _r1(v, 1, 1)),
    ("temperature", "max_c", ("maxTemperature",), lambda v: _r1(v, 1, 1)),
    ("nutrition_hydration", "calories", ("calories",), lambda v: _r1(v, 1, 0)),
    ("nutrition_hydration", "bmr_calories", ("bmrCalories",), lambda v: _r1(v, 1, 0)),
    ("nutrition_hydration", "sweat_loss_ml", ("waterEstimated",), lambda v: _r1(v, 1, 0)),
    ("intensity_minutes", "moderate", ("moderateIntensityMinutes",), lambda v: _r1(v, 1, 0)),
    ("intensity_minutes", "vigorous", ("vigorousIntensityMinutes",), lambda v: _r1(v, 1, 0)),
    ("body_battery", "impact", ("differenceBodyBattery",), lambda v: _r1(v, 1, 0)),
    ("stamina", "start_pct", ("beginPotentialStamina",), lambda v: _r1(v, 1, 0)),
    ("stamina", "end_pct", ("endPotentialStamina",), lambda v: _r1(v, 1, 0)),
    ("stamina", "min_available_pct", ("minAvailableStamina",), lambda v: _r1(v, 1, 0)),
    ("steps", "total", ("steps",), lambda v: _r1(v, 1, 0)),
)

# Lo que Garmin agregue y aún no esté en la tabla de arriba no se pierde: si su nombre
# toca alguno de estos temas, sale tal cual en "other_garmin_fields".
_STAT_EXTRA_HINTS = ("balance", "cadence", "stride", "vertical", "groundcontact", "power",
                     "respiration", "stepspeed", "grade", "stamina", "temperature",
                     "performancecondition", "lactate", "economy", "impact", "sweat", "water")


def _activity_stats(full: Any) -> Optional[dict]:
    """Todas las estadísticas de la actividad, agrupadas como en Garmin Connect."""
    if not isinstance(full, dict):
        return None
    src = {**full, **(full.get("summaryDTO") or {})}
    out: dict[str, dict] = {}
    used: set = set()
    for sec, name, keys, conv in _STAT_FIELDS:
        for k in keys:
            v = src.get(k)
            if v is None or isinstance(v, (dict, list)):
                continue
            used.update(keys)
            val = conv(v)
            if val is not None:
                out.setdefault(sec, {})[name] = val
            break
    extra = {k: (round(v, 2) if isinstance(v, float) else v) for k, v in src.items()
             if k not in used and isinstance(v, (int, float)) and not isinstance(v, bool)
             and any(h in k.lower() for h in _STAT_EXTRA_HINTS)}
    if extra:
        out["other_garmin_fields"] = extra
    return out or None


def _compact_zones(z: Any) -> Any:
    if not isinstance(z, list):
        return z
    return [{"zone": r.get("zoneNumber"), "from": r.get("zoneLowBoundary"),
             "min": _r1(r.get("secsInZone"), 60.0)} for r in z if isinstance(r, dict)]


@mcp.tool(
    name="garmin_get_activity_analysis",
    annotations={"title": "Análisis completo de actividad", "readOnlyHint": True,
                 "destructiveHint": False, "idempotentHint": True, "openWorldHint": True},
)
def garmin_get_activity_analysis(activity_id: str, include_weather: bool = False) -> dict:
    """Análisis completo de una actividad en una sola llamada: resumen + splits estándar
    (vuelta a vuelta) + splits tipados (por bloque) + zonas de FC + zonas de potencia.

    Combina los datos que normalmente requieren varias llamadas, para minimizar
    interacciones (ideal desde el celular).

    Args:
        activity_id: ID de la actividad (de garmin_list_activities o get_last_activity).
        include_weather: Si True, incluye el clima de la sesión desde Open-Meteo en el
            punto GPS de inicio, a la hora más cercana al inicio y al final
            (temperatura, humedad relativa, punto de rocío, sensación térmica, viento),
            más la estación que usó Garmin con su distancia; avisa si está a > 15 km.
            Sin GPS (cinta) no hay consulta a Open-Meteo. Por defecto False.

    Returns:
        dict: {"activity_id", "summary", "stats", "laps", "blocks", "hr_zones",
               "power_zones", "weather"(opc.)}. "stats" trae todo lo de la pestaña
               Estadísticas de Garmin Connect, agrupado: tiempo, ritmo (incluido GAP),
               FC, dinámica de carrera (cadencia media y máx., zancada, relación y
               oscilación vertical, balance izq/der del contacto, contacto, pérdida de
               velocidad por paso), potencia, efecto de entrenamiento y carga, desnivel,
               respiración, temperatura, calorías y sudor, minutos de intensidad,
               impacto en Body Battery y stamina; solo lo que Garmin registró.
               Cada vuelta y bloque trae también su balance, oscilación y relación
               vertical. "laps" son las vueltas; "blocks" los bloques del
               entrenamiento (calentamiento, activos, recuperación, vuelta a la calma),
               sin los micro-tramos de correr/caminar/parado que Garmin detecta solo.
               Distancias en km, duraciones en min, zonas en minutos. Cada sub-bloque
               puede ser null si no está disponible, con su error en "_notes".
    """
    aid = str(activity_id)
    out: dict[str, Any] = {"activity_id": aid, "_notes": {}}

    def _sub(key: str, method: str, *args):
        try:
            out[key] = _strip(_call(method, *args))
        except Exception as e:  # noqa: BLE001
            out[key] = None
            out["_notes"][key] = f"{type(e).__name__}: {_scrub(e)}"

    full = None
    try:
        full = _call("get_activity", aid)
        out["summary"] = _slim_activity(full) if isinstance(full, dict) else full
        out["stats"] = _activity_stats(full)
    except Exception as e:  # noqa: BLE001
        out["summary"] = None
        out["_notes"]["summary"] = f"{type(e).__name__}: {_scrub(e)}"

    _sub("splits", "get_activity_splits", aid)
    _sub("typed_splits", "get_activity_typed_splits", aid)
    _sub("hr_zones", "get_activity_hr_in_timezones", aid)
    _sub("power_zones", "get_activity_power_in_timezones", aid)
    ts = (out.get("typed_splits") or {}).get("splits") if isinstance(out.get("typed_splits"), dict) else None
    if include_weather:
        try:
            gw = _call("get_activity_weather", aid)
        except Exception as e:  # noqa: BLE001 — el clima de Garmin es opcional
            gw = None
            out["_notes"]["garmin_weather"] = f"{type(e).__name__}: {_scrub(e)}"
        out["weather"] = _session_weather(full, ts or [], gw)
    if isinstance(out.get("summary"), dict) and summary_is_empty(out["summary"]) and ts:
        out["summary"].update(summary_from_splits(ts))

    # Formato compacto: el crudo de Garmin pesa 40-60 KB por sesión.
    laps_raw = out.pop("splits", None)
    laps = (laps_raw or {}).get("lapDTOs") if isinstance(laps_raw, dict) else None
    out["laps"] = [_compact_lap(x, i) for i, x in enumerate(laps or [])] if laps_raw else None
    out.pop("typed_splits", None)
    if ts is not None:
        blocks = [x for x in ts if str(x.get("type") or "").startswith("INTERVAL_")]
        out["blocks"] = [_compact_lap(x, i) for i, x in enumerate(blocks)]
    else:
        out["blocks"] = None
    for key in ("splits", "typed_splits"):
        if key in out["_notes"]:
            out["_notes"]["laps" if key == "splits" else "blocks"] = out["_notes"].pop(key)
    out["hr_zones"] = _compact_zones(out.get("hr_zones"))
    out["power_zones"] = _compact_zones(out.get("power_zones"))

    if not out["_notes"]:
        out.pop("_notes")
    return out


# --------------------------------------------------------------------------- #
# Herramientas — fisiología / readiness
# --------------------------------------------------------------------------- #
@mcp.tool(
    name="garmin_morning_check",
    annotations={"title": "Chequeo matutino (go/no-go)", "readOnlyHint": True,
                 "destructiveHint": False, "idempotentHint": True, "openWorldHint": True},
)
def garmin_morning_check(date: Optional[str] = None) -> dict:
    """Reúne en una sola llamada las señales de decisión go/no-go de la mañana:
    training readiness, HRV, FC en reposo, resumen de sueño y Body Battery.

    Args:
        date: Fecha ISO 'YYYY-MM-DD'. Por defecto hoy.

    Returns:
        dict: {"date", "training_readiness", "hrv", "resting_hr", "sleep", "body_battery",
               "skin_temp" (solo dispositivos con sensor), "cycle" (solo si registra su ciclo)}.
              Cada bloque puede ser null si Garmin aún no lo calculó.
    """
    cdate = _d(date)
    out: dict[str, Any] = {"date": cdate, "_notes": {}}

    def _readiness():
        r = _call("get_training_readiness", cdate)
        return _strip(r[0]) if isinstance(r, list) and r else _strip(r)

    def _hrv():
        h = _call("get_hrv_data", cdate) or {}
        return _strip(h.get("hrvSummary", h))

    def _rhr():
        r = _call("get_rhr_day", cdate) or {}
        m = (((r.get("allMetrics") or {}).get("metricsMap") or {})
             .get("WELLNESS_RESTING_HEART_RATE") or [])
        return {"resting_hr": m[0].get("value") if m else r.get("restingHeartRate")}

    def _sleep():
        data = _call("get_sleep_data", cdate) or {}
        skin = _skin_from_sleep(data)
        s = data.get("dailySleepDTO", {}) or {}
        skin_out = None if skin["deviation_c"] is None else {
            "deviation_c": skin["deviation_c"], "calibration_days": skin["calibration_days"]}
        return skin_out, {
            "sleep_score": (s.get("sleepScores") or {}).get("overall", {}).get("value"),
            "duration_h": round(s.get("sleepTimeSeconds", 0) / 3600.0, 1)
            if s.get("sleepTimeSeconds") else None,
            "deep_h": round(s.get("deepSleepSeconds", 0) / 3600.0, 1)
            if s.get("deepSleepSeconds") else None,
            "rem_h": round(s.get("remSleepSeconds", 0) / 3600.0, 1)
            if s.get("remSleepSeconds") else None,
        }

    def _bb():
        bb = _call("get_body_battery", cdate, cdate)
        if isinstance(bb, list) and bb:
            levels = bb[0].get("bodyBatteryValuesArray") or []
            vals = [p[1] for p in levels if isinstance(p, list) and len(p) > 1]
            return {"latest": vals[-1] if vals else None,
                    "max": max(vals) if vals else None,
                    "min": min(vals) if vals else None}
        return None

    got = _parallel([("training_readiness", _readiness), ("hrv", _hrv), ("resting_hr", _rhr),
                     ("sleep", _sleep), ("body_battery", _bb),
                     ("cycle", lambda: _cycle_brief(cdate))])
    for key, (val, err) in got.items():
        if err is not None:
            out["_notes"][key] = f"{type(err).__name__}: {_scrub(err)}"
        elif key == "sleep":
            skin, val = val
            if skin:
                out["skin_temp"] = skin
        out[key] = val
    if out.get("cycle") is None and "cycle" not in out["_notes"]:
        out.pop("cycle", None)

    if not out["_notes"]:
        out.pop("_notes")
    return out


@_bg_tool(
    name="garmin_get_readiness_range",
    annotations={"title": "Tendencia de readiness (rango)", "readOnlyHint": True,
                 "destructiveHint": False, "idempotentHint": True, "openWorldHint": True},
)
def garmin_get_readiness_range(start_date: str, end_date: Optional[str] = None) -> dict:
    """Training readiness diario en un rango de fechas (para ver la trayectoria de carga
    de la semana antes de planificar sesiones).

    Args:
        start_date: Fecha inicial ISO 'YYYY-MM-DD'.
        end_date: Fecha final ISO 'YYYY-MM-DD'. Por defecto hoy.
            Hasta 366 días (se piden en tramos de 31 días); por encima de 62 días
            devuelve promedios semanales.

    Returns:
        dict: {"start", "end", "days": [ {date, score, level, ...}, ... ] }.
    """
    try:
        start = _d(start_date)
        end = _d(end_date)
        d0 = datetime.fromisoformat(start).date()
        d1 = datetime.fromisoformat(end).date()
        if d1 < d0:
            return {"error": "end_date no puede ser anterior a start_date."}
        if (d1 - d0).days + 1 > READINESS_MAX_DAYS:
            return {"error": f"Rango demasiado amplio (máx. {READINESS_MAX_DAYS} días)."}

        def _slim(iso, rec):
            return {"date": iso, "score": rec.get("score"), "level": rec.get("level"),
                    "feedback": rec.get("feedbackShort") or rec.get("feedbackLong"),
                    "sleep_score": rec.get("sleepScore"),
                    # Garmin entrega recoveryTime en minutos (máx. 5760 = 96 h).
                    "recovery_time_h": round(rec["recoveryTime"] / 60, 1)
                    if isinstance(rec.get("recoveryTime"), (int, float)) else None,
                    "hrv_factor": rec.get("hrvFactorPercent")}

        def _one_day(_c, iso):
            r = _call("get_training_readiness", iso)
            rec = r[0] if isinstance(r, list) and r else r
            return _slim(iso, rec) if isinstance(rec, dict) and rec.get("score") is not None \
                else None

        by_day: dict[str, dict] = {}
        for c0, c1 in _chunks(d0, d1):
            got: dict[str, dict] = {}
            try:   # 1 llamada por tramo; varias entradas por día -> la más reciente
                raw = _call("get_training_readiness_range", c0.isoformat(), c1.isoformat())
                latest: dict[str, dict] = {}
                for rec in raw if isinstance(raw, list) else []:
                    iso = (rec.get("calendarDate") or "")[:10]
                    if iso and rec.get("score") is not None and (
                            iso not in latest or str(rec.get("timestamp") or "")
                            >= str(latest[iso].get("timestamp") or "")):
                        latest[iso] = rec
                got = {iso: _slim(iso, r) for iso, r in latest.items()}
            except Exception:  # noqa: BLE001 — sin endpoint de rango: día a día
                got = {}
            if not got:
                got = _per_day(_one_day, list(_days(c0, c1)))
            by_day.update(got)
        days = [by_day[d] for d in sorted(by_day)]
        if len(list(_days(d0, d1))) > WEEKLY_AUTO_DAYS:   # 1 año diario pesa ~55 KB
            return {"start": start, "end": end, "count": len(days),
                    "resolution": "weekly", "weeks": _weekly(days)}
        return {"start": start, "end": end, "count": len(days), "days": days}
    except Exception as e:  # noqa: BLE001
        return _err(e)


@mcp.tool(
    name="garmin_get_stress",
    annotations={"title": "Estrés diario y Body Battery", "readOnlyHint": True,
                 "destructiveHint": False, "idempotentHint": True, "openWorldHint": True},
)
def garmin_get_stress(date: Optional[str] = None) -> dict:
    """Estrés diario (promedio y reparto por zonas) y Body Battery del día.

    Args:
        date: Fecha ISO 'YYYY-MM-DD'. Por defecto hoy.

    Returns:
        dict: {"date", "stress", "body_battery"}.
    """
    cdate = _d(date)
    out: dict[str, Any] = {"date": cdate, "_notes": {}}
    try:
        s = _call("get_stress_data", cdate) or {}
        out["stress"] = {
            "avg_stress_level": s.get("avgStressLevel"),
            "max_stress_level": s.get("maxStressLevel"),
            **_stress_pcts(s),
            "pct_note": "% del tiempo medido: reposo 0-25, bajo 26-50, medio 51-75, alto 76-100",
        }
    except Exception as e:  # noqa: BLE001
        out["stress"] = None
        out["_notes"]["stress"] = f"{type(e).__name__}: {_scrub(e)}"

    try:
        bb = _call("get_body_battery", cdate, cdate)
        if isinstance(bb, list) and bb:
            arr = bb[0].get("bodyBatteryValuesArray") or []
            vals = [p[1] for p in arr if isinstance(p, list) and len(p) > 1]
            out["body_battery"] = {
                "start": vals[0] if vals else None,
                "latest": vals[-1] if vals else None,
                "max": max(vals) if vals else None,
                "min": min(vals) if vals else None,
                "charged": bb[0].get("charged"),
                "drained": bb[0].get("drained"),
            }
        else:
            out["body_battery"] = None
    except Exception as e:  # noqa: BLE001
        out["body_battery"] = None
        out["_notes"]["body_battery"] = f"{type(e).__name__}: {_scrub(e)}"

    if not out["_notes"]:
        out.pop("_notes")
    return out



# ------------------------------------------------------------------ horario e hipnograma del sueño
_SLEEP_STAGE = {0: "deep", 1: "light", 2: "rem", 3: "awake"}


def _local_ms_iso(ms: Any) -> Optional[str]:
    """'YYYY-MM-DDTHH:MM' de un instante que Garmin da en milisegundos de hora local
    (sleepStartTimestampLocal, localSleepStartTimeInMillis): se lee como si fuera UTC."""
    if not isinstance(ms, (int, float)) or isinstance(ms, bool) or ms <= 0:
        return None
    try:
        return datetime.fromtimestamp(ms / 1000.0, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M")
    except (OverflowError, OSError, ValueError):
        return None


def _gmt_ms(v: Any) -> Optional[float]:
    """Milisegundos UTC de un instante de Garmin (número o texto ISO sin zona, en GMT)."""
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        return float(v)
    if isinstance(v, str) and len(v) >= 16:
        try:
            return datetime.fromisoformat(v.replace("Z", "")[:19]).replace(
                tzinfo=timezone.utc).timestamp() * 1000.0
        except ValueError:
            return None
    return None


def _sleep_window(dto: dict) -> dict:
    """Hora local de acostarte (inicio del sueño) y de levantarte (fin), tiempo en cama
    y la diferencia local - GMT en ms para pasar las fases a hora local."""
    dto = dto if isinstance(dto, dict) else {}
    s_loc, e_loc = dto.get("sleepStartTimestampLocal"), dto.get("sleepEndTimestampLocal")
    s_gmt, e_gmt = _gmt_ms(dto.get("sleepStartTimestampGMT")), _gmt_ms(dto.get("sleepEndTimestampGMT"))
    off = None
    if isinstance(s_loc, (int, float)) and s_gmt is not None:
        off = float(s_loc) - s_gmt
        if abs(off) > 14 * 3600 * 1000:
            off = None
    in_bed = None
    if s_gmt is not None and e_gmt is not None and e_gmt > s_gmt:
        in_bed = round((e_gmt - s_gmt) / 3600000.0, 2)
    return {"bed_local": _local_ms_iso(s_loc), "wake_local": _local_ms_iso(e_loc),
            "in_bed_h": in_bed, "offset_ms": off}


def _hypnogram(levels: Any, offset_ms: Optional[float]) -> Optional[list]:
    """Fases de la noche en tramos seguidos (sleepLevels de Garmin: 0 profundo,
    1 ligero, 2 REM, 3 despierto), en hora local y con los tramos iguales unidos."""
    if not isinstance(levels, list) or offset_ms is None:
        return None
    segs: list[dict] = []
    for lv in levels:
        if not isinstance(lv, dict):
            continue
        a, b = _gmt_ms(lv.get("startGMT")), _gmt_ms(lv.get("endGMT"))
        lvl = lv.get("activityLevel")
        if a is None or b is None or b <= a or not isinstance(lvl, (int, float)):
            continue
        stage = _SLEEP_STAGE.get(int(round(lvl)), "unmeasured")
        if segs and segs[-1]["stage"] == stage and abs(segs[-1]["_b"] - a) < 90000:
            segs[-1]["_b"] = b
        else:
            segs.append({"stage": stage, "_a": a, "_b": b})
    out = []
    for g in sorted(segs, key=lambda x: x["_a"]):
        out.append({"start": _local_ms_iso(g["_a"] + offset_ms),
                    "end": _local_ms_iso(g["_b"] + offset_ms),
                    "stage": g["stage"], "min": round((g["_b"] - g["_a"]) / 60000.0)})
    return out or None


@mcp.tool(
    name="garmin_get_sleep",
    annotations={"title": "Detalle de sueño", "readOnlyHint": True,
                 "destructiveHint": False, "idempotentHint": True, "openWorldHint": True},
)
def garmin_get_sleep(date: Optional[str] = None) -> dict:
    """Detalle del sueño de una noche (fases, puntuación, HRV nocturno, respiración),
    con la hora local en que te dormiste (bed_local) y despertaste (wake_local), el tiempo
    en cama y el hipnograma: los tramos de profundo, ligero, REM y despierto en hora local.

    Args:
        date: Fecha ISO 'YYYY-MM-DD'. Por defecto hoy.

    Returns:
        dict: resumen de sueño o {"error": ...}.
    """
    cdate = _d(date)
    try:
        data = _call("get_sleep_data", cdate) or {}
        s = data.get("dailySleepDTO", {}) or {}
        scores = s.get("sleepScores", {}) or {}
        win = _sleep_window(s)
        return {
            "date": cdate,
            "sleep_score": (scores.get("overall") or {}).get("value"),
            "qualifier": (scores.get("overall") or {}).get("qualifierKey"),
            "total_h": round(s.get("sleepTimeSeconds", 0) / 3600.0, 1)
            if s.get("sleepTimeSeconds") else None,
            "deep_h": round(s.get("deepSleepSeconds", 0) / 3600.0, 1)
            if s.get("deepSleepSeconds") else None,
            "light_h": round(s.get("lightSleepSeconds", 0) / 3600.0, 1)
            if s.get("lightSleepSeconds") else None,
            "rem_h": round(s.get("remSleepSeconds", 0) / 3600.0, 1)
            if s.get("remSleepSeconds") else None,
            "awake_h": round(s.get("awakeSleepSeconds", 0) / 3600.0, 1)
            if s.get("awakeSleepSeconds") else None,
            "avg_overnight_hrv": data.get("avgOvernightHrv"),
            "resting_hr": data.get("restingHeartRate"),
            "avg_respiration": data.get("avgSleepRespirationValue"),
            "body_battery_change": data.get("bodyBatteryChange"),
            "skin_temp_deviation_c": _skin_from_sleep(data)["deviation_c"],
            "bed_local": win["bed_local"],
            "wake_local": win["wake_local"],
            "in_bed_h": win["in_bed_h"],
            "awake_count": s.get("awakeCount"),
            "hypnogram": _hypnogram(data.get("sleepLevels"), win["offset_ms"]),
        }
    except Exception as e:  # noqa: BLE001
        return _err(e)


@mcp.tool(
    name="garmin_get_training_status",
    annotations={"title": "Estado de entrenamiento y fitness", "readOnlyHint": True,
                 "destructiveHint": False, "idempotentHint": True, "openWorldHint": True},
)
def garmin_get_training_status(date: Optional[str] = None) -> dict:
    """Foto del estado de fitness: training status, carga aguda/crónica, VO2max,
    umbral de lactato (LTHR) y predicciones de carrera.

    Args:
        date: Fecha ISO 'YYYY-MM-DD'. Por defecto hoy.

    Returns:
        dict: {"date", "training_status", "vo2max", "lactate_threshold", "race_predictions"}.
    """
    cdate = _d(date)
    out: dict[str, Any] = {"date": cdate, "_notes": {}}

    def _sub(key: str, fn):
        try:
            out[key] = fn()
        except Exception as e:  # noqa: BLE001
            out[key] = None
            out["_notes"][key] = f"{type(e).__name__}: {_scrub(e)}"

    _sub("training_status", lambda: _slim_training_status(_call("get_training_status", cdate)))

    _sub("vo2max", lambda: _latest_vo2max(cdate))
    _sub("lactate_threshold", _lt_compact)

    _sub("race_predictions", lambda: _fmt_race_predictions(_call("get_race_predictions")))

    if not out["_notes"]:
        out.pop("_notes")
    return out


@mcp.tool(
    name="garmin_get_hrv",
    annotations={"title": "HRV detallado", "readOnlyHint": True,
                 "destructiveHint": False, "idempotentHint": True, "openWorldHint": True},
)
def garmin_get_hrv(date: Optional[str] = None) -> dict:
    """HRV de la noche: promedio, estado vs. baseline y rango de equilibrio.

    Args:
        date: Fecha ISO 'YYYY-MM-DD'. Por defecto hoy.

    Returns:
        dict: resumen de HRV o {"error": ...}.
    """
    cdate = _d(date)
    try:
        h = _call("get_hrv_data", cdate) or {}
        summ = h.get("hrvSummary", {}) or {}
        baseline = summ.get("baseline", {}) or {}
        return {
            "date": cdate,
            "last_night_avg": summ.get("lastNightAvg"),
            "last_night_5min_high": summ.get("lastNight5MinHigh"),
            "status": summ.get("status"),
            "baseline_low_upper": baseline.get("lowUpper"),
            "baseline_balanced_low": baseline.get("balancedLow"),
            "baseline_balanced_upper": baseline.get("balancedUpper"),
        }
    except Exception as e:  # noqa: BLE001
        return _err(e)


@mcp.tool(
    name="garmin_get_hrv_detail",
    annotations={"title": "HRV intradía (lecturas de la noche)", "readOnlyHint": True,
                 "destructiveHint": False, "idempotentHint": True, "openWorldHint": True},
)
def garmin_get_hrv_detail(date: Optional[str] = None) -> dict:
    """Serie de HRV de la noche: lecturas individuales (~cada 5 min durante el sueño) y
    promedios por hora. NOTA: Garmin mide la HRV durante el sueño, no hay registro 24 h
    continuo; lo más fino disponible es esta serie nocturna.

    Args:
        date: Fecha ISO 'YYYY-MM-DD'. Por defecto hoy.

    Returns:
        dict: {"date", "last_night_avg", "status", "num_readings", "hourly_avg",
               "readings": [{"time": "HH:MM", "hrv": ms}, ...]}.
    """
    cdate = _d(date)
    try:
        h = _call("get_hrv_data", cdate) or {}
        summ = h.get("hrvSummary", {}) or {}
        raw = h.get("hrvReadings") or []
        readings, buckets = [], {}
        for r in raw:
            val = r.get("hrvValue", r.get("value"))
            t = (r.get("readingTimeLocal") or r.get("readingTimeGMT")
                 or r.get("readingTimeGmt"))
            if val is None or not t:
                continue
            # 'readingTimeLocal' ya viene en hora local; si solo hay GMT, ajusta el bucket
            is_local = bool(r.get("readingTimeLocal"))
            hhmm = t[11:16] if len(t) >= 16 else str(t)
            try:
                hour = int(t[11:13])
                if not is_local:
                    hour = (hour + TZ_OFFSET) % 24
            except (ValueError, IndexError):
                hour = None
            readings.append({"time": hhmm, "hrv": val})
            if hour is not None:
                buckets.setdefault(hour, []).append(val)
        hourly = [{"hour": hh, "avg": round(sum(v) / len(v))}
                  for hh, v in sorted(buckets.items())]
        return {
            "date": cdate,
            "last_night_avg": summ.get("lastNightAvg"),
            "status": summ.get("status"),
            "num_readings": len(readings),
            "hourly_avg": hourly,
            "readings": readings,
            "note": "Garmin mide HRV durante el sueño; sin registro 24 h continuo.",
        }
    except Exception as e:  # noqa: BLE001
        return _err(e)


@mcp.tool(
    name="garmin_get_daily_summary",
    annotations={"title": "Resumen diario", "readOnlyHint": True,
                 "destructiveHint": False, "idempotentHint": True, "openWorldHint": True},
)
def garmin_get_daily_summary(date: Optional[str] = None) -> dict:
    """Resumen diario de actividad y bienestar: pasos, calorías, minutos de intensidad,
    estrés promedio, FC en reposo y Body Battery.

    Args:
        date: Fecha ISO 'YYYY-MM-DD'. Por defecto hoy.

    Returns:
        dict: resumen diario o {"error": ...}.
    """
    cdate = _d(date)
    try:
        s = _call("get_user_summary", cdate) or {}
        return {
            "date": cdate,
            "total_steps": s.get("totalSteps"),
            "step_goal": s.get("dailyStepGoal"),
            "total_distance_m": s.get("totalDistanceMeters"),
            "active_kcal": s.get("activeKilocalories"),
            "total_kcal": s.get("totalKilocalories"),
            "floors_climbed": round(s["floorsAscended"], 1)
            if isinstance(s.get("floorsAscended"), (int, float)) else None,
            "intensity_min_moderate": s.get("moderateIntensityMinutes"),
            "intensity_min_vigorous": s.get("vigorousIntensityMinutes"),
            "avg_stress": s.get("averageStressLevel"),
            "max_stress": s.get("maxStressLevel"),
            "resting_hr": s.get("restingHeartRate"),
            "min_hr": s.get("minHeartRate"),
            "max_hr": s.get("maxHeartRate"),
            "body_battery_high": s.get("bodyBatteryHighestValue"),
            "body_battery_low": s.get("bodyBatteryLowestValue"),
        }
    except Exception as e:  # noqa: BLE001
        return _err(e)


# --------------------------------------------------------------------------- #
# Herramientas — volumen, comparación y altitud
# --------------------------------------------------------------------------- #
@mcp.tool(
    name="garmin_get_progress_summary",
    annotations={"title": "Volumen por periodo (semana/mes)", "readOnlyHint": True,
                 "destructiveHint": False, "idempotentHint": True, "openWorldHint": True},
)
def garmin_get_progress_summary(start_date: str, end_date: Optional[str] = None,
                                metric: str = "distance") -> dict:
    """Resumen acumulado entre dos fechas (kilometraje, tiempo o desnivel). Útil para el
    volumen mensual/semanal que el Forerunner 965 no muestra en el reloj.

    Args:
        start_date: Fecha inicial ISO 'YYYY-MM-DD'.
        end_date: Fecha final ISO 'YYYY-MM-DD'. Por defecto hoy.
        metric: 'distance' (por defecto), 'duration' o 'elevationGain'.

    Returns:
        dict: {"start", "end", "metric", "summary"} o {"error": ...}.
    """
    try:
        start = _d(start_date)
        end = _d(end_date)
        data = _call("get_progress_summary_between_dates", start, end, metric)
        # Garmin entrega distancia y desnivel en cm y duración en ms.
        conv = {"distance": (100000.0, "km"), "duration": (60000.0, "min"),
                "elevationGain": (100.0, "m")}
        div, unit = conv.get(metric, (1.0, None))
        by_sport: dict[str, dict] = {}
        for blk in data if isinstance(data, list) else [data]:
            if not isinstance(blk, dict):
                continue
            for sport, metrics in (blk.get("stats") or {}).items():
                st = (metrics or {}).get(metric) or {}
                if not st:
                    continue
                agg = by_sport.setdefault(sport, {"activities": 0, "total": 0.0,
                                                  "max": 0.0})
                agg["activities"] += st.get("count") or 0
                agg["total"] += (st.get("sum") or 0) / div
                agg["max"] = max(agg["max"], (st.get("max") or 0) / div)
        for agg in by_sport.values():
            agg["avg"] = round(agg["total"] / agg["activities"], 1) if agg["activities"] else None
            agg["total"] = round(agg["total"], 1)
            agg["max"] = round(agg["max"], 1)
        by_sport = {k: v for k, v in by_sport.items() if v["total"] > 0}
        return {"start": start, "end": end, "metric": metric, "unit": unit,
                "total": round(sum(v["total"] for v in by_sport.values()), 1),
                "by_sport": by_sport}
    except Exception as e:  # noqa: BLE001
        return _err(e)


@mcp.tool(
    name="garmin_get_activities_by_date",
    annotations={"title": "Actividades por rango de fechas", "readOnlyHint": True,
                 "destructiveHint": False, "idempotentHint": True, "openWorldHint": True},
)
def garmin_get_activities_by_date(start_date: str, end_date: Optional[str] = None,
                                  activity_type: Optional[str] = None) -> dict:
    """Lista las actividades dentro de un rango de fechas (p. ej. la semana de
    entrenamiento), con resumen compacto y su activity_id.

    Args:
        start_date: Fecha inicial ISO 'YYYY-MM-DD'.
        end_date: Fecha final ISO 'YYYY-MM-DD'. Por defecto hoy.
        activity_type: Filtro opcional (p. ej. 'running').

    Returns:
        dict: {"start", "end", "count", "activities": [...]} o {"error": ...}.
    """
    try:
        start = _d(start_date)
        end = _d(end_date)
        data = _call("get_activities_by_date", start, end, activity_type)
        items = data if isinstance(data, list) else []
        slim = [_slim_activity(a) for a in items]
        return {"start": start, "end": end, "count": len(slim), "activities": slim}
    except Exception as e:  # noqa: BLE001
        return _err(e)


@mcp.tool(
    name="garmin_compare_activities",
    annotations={"title": "Comparar actividades lado a lado", "readOnlyHint": True,
                 "destructiveHint": False, "idempotentHint": True, "openWorldHint": True},
)
def garmin_compare_activities(activity_ids: list[str]) -> dict:
    """Compara 2-4 actividades lado a lado en métricas clave (ritmo, FC, potencia,
    biomecánica, training effect). Ideal para contrastar una sesión contra tu carrera
    larga de referencia.

    Args:
        activity_ids: Lista de 2 a 4 activity_id a comparar.

    Returns:
        dict: {"count", "activities": [resumen_compacto, ...]} o {"error": ...}.
    """
    try:
        if not isinstance(activity_ids, list) or not (2 <= len(activity_ids) <= 4):
            return {"error": "Proporciona entre 2 y 4 activity_id."}
        rows = []
        for aid in activity_ids:
            try:
                a = _call("get_activity", str(aid))
                rows.append(_slim_activity(a) if isinstance(a, dict) else {"activity_id": aid, "error": "no data"})
            except Exception as e:  # noqa: BLE001
                rows.append({"activity_id": aid, "error": f"{type(e).__name__}: {_scrub(e)}"})
        return {"count": len(rows), "activities": rows}
    except Exception as e:  # noqa: BLE001
        return _err(e)


@mcp.tool(
    name="garmin_get_altitude_vitals",
    annotations={"title": "Vitales de altitud (SpO2 / respiración)", "readOnlyHint": True,
                 "destructiveHint": False, "idempotentHint": True, "openWorldHint": True},
)
def garmin_get_altitude_vitals(date: Optional[str] = None) -> dict:
    """SpO2, frecuencia respiratoria y endurance score del día. Relevante para entrenar
    en altitud (p. ej. por encima de 2.000 m): aclimatación, calidad de sueño y tolerancia aeróbica.

    Args:
        date: Fecha ISO 'YYYY-MM-DD'. Por defecto hoy.

    Returns:
        dict: {"date", "spo2", "respiration", "endurance_score"}.
    """
    cdate = _d(date)
    out: dict[str, Any] = {"date": cdate, "_notes": {}}

    def _sub(key: str, fn):
        try:
            out[key] = fn()
        except Exception as e:  # noqa: BLE001
            out[key] = None
            out["_notes"][key] = f"{type(e).__name__}: {_scrub(e)}"

    def _spo2():
        s = _call("get_spo2_data", cdate) or {}
        return {
            "average_spo2": s.get("averageSpO2"),
            "lowest_spo2": s.get("lowestSpO2"),
            "latest_spo2": s.get("latestSpO2Value") or s.get("latestSpO2"),
            "resting_spo2": s.get("restingSpO2"),
        }

    def _resp():
        r = _call("get_respiration_data", cdate) or {}
        return {
            "avg_waking_brpm": r.get("avgWakingRespirationValue"),
            "lowest_brpm": r.get("lowestRespirationValue"),
            "highest_brpm": r.get("highestRespirationValue"),
            "avg_sleep_brpm": r.get("avgSleepRespirationValue"),
        }

    def _endurance():
        e = _call("get_endurance_score", cdate) or {}
        if not isinstance(e, dict):
            return _strip(e)
        lv = _endurance_level(e)
        return {"overall_score": lv.get("score"), "level": lv.get("level"),
                "next_level_at": lv.get("next_level_at")}

    _sub("spo2", _spo2)
    _sub("respiration", _resp)
    _sub("endurance_score", _endurance)

    if not out["_notes"]:
        out.pop("_notes")
    return out


# --------------------------------------------------------------------------- #
# Herramientas — métricas avanzadas (derivadas)
# --------------------------------------------------------------------------- #
def _extract_series(details: dict):
    """Extrae columnas (FC, velocidad, potencia, tiempo) de get_activity_details.

    Prioriza las claves EXACTAS de Garmin (directHeartRate, directSpeed, directPower,
    directTimestamp, sumElapsedDuration). La búsqueda por subcadena es solo respaldo y
    excluye columnas que contienen la palabra pero no son la señal (p. ej.
    directVerticalSpeed, directGradeAdjustedSpeed, zonas de potencia).

    Returns:
        (hr, speed, power, t_rel_s, t_abs_s, keys) — t_abs_s en epoch UTC si hay
        timestamp; keys = claves usadas (diagnóstico)."""
    descs = details.get("metricDescriptors") or []
    rows = details.get("activityDetailMetrics") or []
    idx: dict[str, int] = {}
    orig: dict[str, str] = {}
    for d in descs:
        key = (d.get("key") or "")
        mi = d.get("metricsIndex")
        if key and mi is not None:
            idx[key.lower()] = mi
            orig[key.lower()] = key

    used: dict[str, Optional[str]] = {}

    def find(label, exact, subs=(), exclude=()):
        for k in exact:
            if k in idx:
                used[label] = orig[k]
                return idx[k]
        for k, v in idx.items():
            if any(s in k for s in subs) and not any(x in k for x in exclude):
                used[label] = orig[k]
                return v
        used[label] = None
        return None

    def col(i):
        if i is None:
            return None
        out = []
        for r in rows:
            m = r.get("metrics") or []
            out.append(m[i] if i < len(m) else None)
        return out

    hr = col(find("hr", ("directheartrate",), ("heartrate",), ("zone",)))
    speed = col(find("speed", ("directspeed", "directenhancedspeed"), ("speed",),
                     ("vertical", "gradeadjusted", "zone", "max")))
    power = col(find("power", ("directpower",), ("power",),
                     ("zone", "air", "max", "avg", "normalized", "threshold")))
    ts = col(find("timestamp", ("directtimestamp",), ("timestamp",)))
    t_abs = [v / 1000.0 if v else None for v in ts] if ts and any(ts) else None
    t = col(find("time", ("sumelapsedduration", "sumduration"), ("duration",), ("moving",)))
    if t is None and t_abs:
        base = next(v for v in t_abs if v)
        t = [(v - base) if v is not None else None for v in t_abs]
    return hr, speed, power, t, t_abs, used


def _performance_condition(details: dict, t: Optional[list]) -> Optional[dict]:
    """Condición de rendimiento de Garmin en la sesión: aprox. % de desviación en tiempo
    real frente a tu VO2max de base (-20 a +20), visible tras los primeros 6-20 min.
    Resume el primer valor (cómo llegaste ese día), el último y el cambio entre ambos
    (cuánto aguantó la forma durante la sesión)."""
    descs = details.get("metricDescriptors") or []
    rows = details.get("activityDetailMetrics") or []
    i = next((d.get("metricsIndex") for d in descs
              if "performancecondition" in (d.get("key") or "").lower()), None)
    if i is None:
        return None
    vals = []
    for k, r in enumerate(rows):
        m = r.get("metrics") or []
        v = m[i] if i < len(m) else None
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            sec = t[k] if t and k < len(t) and t[k] is not None else None
            vals.append((sec, float(v)))
    if not vals:
        return None
    # Algunas respuestas guardan 100 + valor (p. ej. 103 = +3).
    if all(70 <= v <= 130 for _, v in vals):
        vals = [(s, v - 100) for s, v in vals]
    vals = [(s, v) for s, v in vals if -30 <= v <= 30]
    if not vals:
        return None
    first_s, first = vals[0]
    last_s, last = vals[-1]
    nums = [v for _, v in vals]
    return {
        "first": round(first), "first_at_min": round(first_s / 60, 1) if first_s is not None else None,
        "end": round(last), "end_at_min": round(last_s / 60, 1) if last_s is not None else None,
        "change": round(last - first), "min": round(min(nums)), "max": round(max(nums)),
        "note": ("Condición de rendimiento de Garmin: aprox. % frente a tu VO2max de base "
                 "(-20 a +20), desde los primeros 6-20 min. 'first' es cómo llegaste ese día; "
                 "'change' (final menos primero) es cuánto se sostuvo: en un largo, una caída "
                 "grande es fatiga o falta de resistencia. En cinta, con calor o tras cambiar de "
                 "altitud el valor absoluto es menos fiable: compárala con sesiones parecidas."),
    }


def _decoupling(output, hr):
    pairs = [(o, h) for o, h in zip(output or [], hr or []) if o not in (None, 0) and h]
    if len(pairs) < 20:
        return None
    half = len(pairs) // 2

    def ef(seg):
        hs = [h for _, h in seg]
        os = [o for o, _ in seg]
        mh = sum(hs) / len(hs)
        return (sum(os) / len(os)) / mh if mh else None

    ef1, ef2 = ef(pairs[:half]), ef(pairs[half:])
    return round((ef1 - ef2) / ef1 * 100, 1) if ef1 else None


def _drift(hr):
    hs = [h for h in (hr or []) if h]
    if len(hs) < 20:
        return None
    half = len(hs) // 2
    return round(sum(hs[half:]) / len(hs[half:]) - sum(hs[:half]) / len(hs[:half]), 1)


def _hr_recovery(hr, t):
    """Mayor caída de FC sostenida en una ventana de 60 s (proxy de HR recovery)."""
    if not t:
        return None
    pairs = [(tt, h) for tt, h in zip(t, hr or []) if tt is not None and h]
    if len(pairs) < 10:
        return None
    n, best, k = len(pairs), 0, 0
    for i in range(n):
        ti, hi = pairs[i]
        if k < i:
            k = i
        while k < n and pairs[k][0] < ti + 60:
            k += 1
        if k < n:
            best = max(best, hi - pairs[k][1])
    return round(best) if best > 0 else None


def _gmt_s(ts: Optional[str]) -> Optional[float]:
    if not ts:
        return None
    return datetime.fromisoformat(ts.split(".")[0]).replace(tzinfo=timezone.utc).timestamp()


def _hr_recovery_anchored(hr, t, aid: str, splits: Optional[list] = None,
                          t_abs: Optional[list] = None):
    """Caída de FC en los 60 s siguientes al FINAL del último bloque activo del
    entrenamiento (no la mayor caída de toda la sesión). Así un remate rápido o
    una vuelta a la calma trotando no la distorsionan. Devuelve (valor, nota).
    Usa la hora absoluta de cada muestra cuando existe (directTimestamp): el tiempo
    transcurrido se desfasa de las horas de los bloques si hubo pausas."""
    if splits is None:
        try:
            splits = (_call("get_activity_typed_splits", aid) or {}).get("splits") or []
        except Exception:  # noqa: BLE001
            splits = []
    starts = [_gmt_s(s.get("startTimeGMT")) for s in splits if s.get("startTimeGMT")]
    ends = [_gmt_s(s.get("endTimeGMT")) for s in splits
            if s.get("type") == "INTERVAL_ACTIVE" and s.get("endTimeGMT")]
    if ends and (t_abs or (t and starts)):
        if t_abs:
            clock, end = t_abs, max(ends)
        else:
            clock, end = t, max(ends) - min(starts)
        pairs = [(tt, h) for tt, h in zip(clock, hr or []) if tt is not None and h]
        at_end = [h for tt, h in pairs if end - 10 <= tt <= end]
        after = [h for tt, h in pairs if end + 50 <= tt <= end + 70]
        if at_end and after:
            return (round(max(at_end) - sum(after) / len(after)),
                    "medida desde el final del último bloque activo")
        return (None, "no medible: no hay muestras de FC en el minuto siguiente al "
                      "último bloque activo (la actividad terminó o se pausó ahí)")
    legacy = _hr_recovery(hr, t)
    return (legacy, "proxy: mayor caída en 60 s de toda la sesión (sin bloques "
                    "estructurados); un remate rápido la infla" if legacy else None)


@mcp.tool(
    name="garmin_get_activity_dynamics",
    annotations={"title": "Dinámica de actividad (decoupling/deriva)", "readOnlyHint": True,
                 "destructiveHint": False, "idempotentHint": True, "openWorldHint": True},
)
def garmin_get_activity_dynamics(activity_id: str) -> dict:
    """Métricas derivadas de la serie segundo a segundo: desacople aeróbico (Pa:HR y, si
    hay potencia, Pw:HR), deriva cardíaca y un proxy de HR recovery. Calculadas en el
    servidor a partir de get_activity_details.

    Referencia rápida: desacople <5% = buen acople aeróbico; >5-10% = deriva/fatiga.

    Args:
        activity_id: ID de la actividad.

    Returns:
        dict: {"activity_id", "samples_used", "aerobic_decoupling_pa_hr_pct",
               "aerobic_decoupling_pw_hr_pct", "cardiac_drift_bpm",
               "hr_recovery_60s_bpm", "hr_first_half_avg", "hr_second_half_avg",
               "performance_condition": {"first", "end", "change", "min", "max"} de la
               condición de rendimiento de Garmin, o null si el reloj no la registró}.
    """
    aid = str(activity_id)
    try:
        details = _call("get_activity_details", aid, 2000, 0)
        hr, speed, power, t, t_abs, keys = _extract_series(details)
        pc = _performance_condition(details, t)
        if not hr or not any(h for h in hr):
            return {"activity_id": aid,
                    "error": "No se encontró serie de FC en los detalles de la actividad.",
                    "series_keys": keys}
        try:
            splits = (_call("get_activity_typed_splits", aid) or {}).get("splits") or []
        except Exception:  # noqa: BLE001
            splits = []

        # Ventana de análisis: solo bloques INTERVAL_ACTIVE (excluye calentamiento,
        # recuperaciones y vuelta a la calma). Sin bloques, actividad completa.
        active = [(_gmt_s(x.get("startTimeGMT")), _gmt_s(x.get("endTimeGMT")))
                  for x in splits if x.get("type") == "INTERVAL_ACTIVE"
                  and x.get("startTimeGMT") and x.get("endTimeGMT")]
        starts = [_gmt_s(x.get("startTimeGMT")) for x in splits if x.get("startTimeGMT")]
        n = len(hr)
        if active and (t_abs or (t and starts)):
            if t_abs:
                tt = t_abs
            else:
                base = min(starts)
                tt = [(v + base) if v is not None else None for v in t]
            mask = [tt[i] is not None and any(a <= tt[i] <= b for a, b in active)
                    for i in range(n)]
            # Minutos con el reloj corriendo (duration del bloque); sin ella, de inicio a fin.
            durs = [x.get("duration") for x in splits if x.get("type") == "INTERVAL_ACTIVE"
                    and x.get("startTimeGMT") and x.get("endTimeGMT")]
            secs = (sum(durs) if durs and all(isinstance(d, (int, float)) for d in durs)
                    else sum(b - a for a, b in active))
            win_min = round(secs / 60.0, 1)
            window = f"{len(active)} bloque(s) activo(s), {win_min} min"
        else:
            mask = [True] * n
            window = "actividad completa (sin bloques estructurados: incluye calentamiento y vuelta a la calma)"

        def sel(series):
            return [v if m else None for v, m in zip(series, mask)] if series else series

        hr_w, speed_w, power_w = sel(hr), sel(speed), sel(power)
        hs = [h for h in hr_w if h]
        half = len(hs) // 2
        hrr, hrr_note = _hr_recovery_anchored(hr, t, aid, splits, t_abs)
        out = {
            "activity_id": aid,
            "analysis_window": window,
            "samples_used": len(hs),
            "aerobic_decoupling_pa_hr_pct": _decoupling(speed_w, hr_w),
            **sanitize_pw_hr(_decoupling(power_w, hr_w) if power_w else None),
            "cardiac_drift_bpm": _drift(hr_w),
            "hr_recovery_60s_bpm": hrr,
            "hrr_note": hrr_note,
            "hr_first_half_avg": round(sum(hs[:half]) / half) if half else None,
            "hr_second_half_avg": round(sum(hs[half:]) / (len(hs) - half)) if half else None,
            "performance_condition": pc,
            "series_keys": keys,
            "reference": "decoupling <5% buen acople; >5-10% deriva/fatiga",
        }
        if len(active) > 1:
            out["decoupling_note"] = ("Varios bloques activos (intervalos o un progresivo "
                                      "por bloques): el desacople compara la primera mitad "
                                      "de los bloques con la segunda y no mide resistencia "
                                      "aeróbica si cambia el ritmo; solo es interpretable en "
                                      "rodajes continuos a ritmo estable.")
        return out
    except Exception as e:  # noqa: BLE001
        return _err(e)


@mcp.tool(
    name="garmin_get_hr_curve",
    annotations={"title": "Curva de FC intradía", "readOnlyHint": True,
                 "destructiveHint": False, "idempotentHint": True, "openWorldHint": True},
)
def garmin_get_hr_curve(date: Optional[str] = None) -> dict:
    """Patrón de frecuencia cardíaca a lo largo del día (promedios por hora + extremos).
    Útil para ver carga autonómica tras sesiones duras o noches malas.

    Args:
        date: Fecha ISO 'YYYY-MM-DD'. Por defecto hoy.

    Returns:
        dict: {"date", "resting_hr", "min_hr", "max_hr", "hourly_avg": [{hour, avg}]}.
    """
    cdate = _d(date)
    try:
        h = _call("get_heart_rates", cdate) or {}
        values = h.get("heartRateValues") or []
        buckets: dict[int, list[int]] = {}
        for point in values:
            if isinstance(point, list) and len(point) > 1 and point[1]:
                hour = (datetime.fromtimestamp(point[0] / 1000, timezone.utc)
                        + timedelta(hours=TZ_OFFSET)).hour
                buckets.setdefault(hour, []).append(point[1])
        hourly = [{"hour": hr, "avg": round(sum(v) / len(v))}
                  for hr, v in sorted(buckets.items())]
        return {
            "date": cdate,
            "resting_hr": h.get("restingHeartRate"),
            "min_hr": h.get("minHeartRate"),
            "max_hr": h.get("maxHeartRate"),
            "hourly_avg": hourly,
        }
    except Exception as e:  # noqa: BLE001
        return _err(e)


@mcp.tool(
    name="garmin_get_body_composition",
    annotations={"title": "Composición corporal / peso", "readOnlyHint": True,
                 "destructiveHint": False, "idempotentHint": True, "openWorldHint": True},
)
def garmin_get_body_composition(start_date: str, end_date: Optional[str] = None) -> dict:
    """Tendencia de peso y composición corporal (báscula Garmin Index) entre dos fechas.

    Args:
        start_date: Fecha inicial ISO 'YYYY-MM-DD'.
        end_date: Fecha final ISO 'YYYY-MM-DD'. Por defecto hoy.

    Returns:
        dict: promedios y lista de mediciones, o {"error": ...}.
    """
    try:
        start, end = _d(start_date), _d(end_date)
        data = _call("get_body_composition", start, end) or {}
        avg = (data.get("totalAverage") or {})
        measurements = data.get("dateWeightList") or []
        out = {
            "start": start, "end": end,
            "avg_weight_kg": round(avg["weight"] / 1000.0, 1) if avg.get("weight") else None,
            "avg_bmi": avg.get("bmi"),
            "avg_body_fat_pct": avg.get("bodyFat"),
            "avg_body_water_pct": avg.get("bodyWater"),
            "avg_muscle_mass_kg": round(avg["muscleMass"] / 1000.0, 1) if avg.get("muscleMass") else None,
            "measurements": [{
                "date": m.get("calendarDate"),
                "weight_kg": round(m["weight"] / 1000.0, 1) if m.get("weight") else None,
                "bmi": m.get("bmi"), "body_fat_pct": m.get("bodyFat"),
                "body_water_pct": m.get("bodyWater"),
                "muscle_mass_kg": round(m["muscleMass"] / 1000.0, 1)
                if m.get("muscleMass") else None,
                "source": m.get("sourceType")} for m in measurements],
        }
        if not measurements and out["avg_weight_kg"] is None:
            out["note"] = ("Sin mediciones de báscula en el rango (requiere una báscula "
                           "Garmin Index o pesajes registrados manualmente).")
        return out
    except Exception as e:  # noqa: BLE001
        return _err(e)


@mcp.tool(
    name="garmin_get_hydration",
    annotations={"title": "Hidratación", "readOnlyHint": True,
                 "destructiveHint": False, "idempotentHint": True, "openWorldHint": True},
)
def garmin_get_hydration(date: Optional[str] = None) -> dict:
    """Ingesta de líquidos vs. objetivo del día, con pérdida estimada por sudor.

    Args:
        date: Fecha ISO 'YYYY-MM-DD'. Por defecto hoy.

    Returns:
        dict: {"date", "intake_ml", "goal_ml", "sweat_loss_ml", "balance_ml"}.
    """
    cdate = _d(date)
    try:
        h = _call("get_hydration_data", cdate) or {}
        intake = h.get("valueInML")
        goal = h.get("goalInML") or h.get("baseGoalInML")
        sweat = h.get("sweatLossInML")
        return {
            "date": cdate,
            "intake_ml": intake,
            "goal_ml": goal,
            "sweat_loss_ml": sweat,
            "balance_ml": (intake - goal) if (intake is not None and goal is not None) else None,
        }
    except Exception as e:  # noqa: BLE001
        return _err(e)


@mcp.tool(
    name="garmin_get_training_calibration",
    annotations={"title": "Calibración actual (LTHR, zonas, VO2max)", "readOnlyHint": True,
                 "destructiveHint": False, "idempotentHint": True, "openWorldHint": True},
)
def garmin_get_training_calibration(date: Optional[str] = None) -> dict:
    """Instantánea de la calibración fisiológica VIGENTE para prescribir entrenamientos:
    umbral de lactato (FC y ritmo), VO2max, estado de entrenamiento, predicciones de
    carrera y readiness del día. Llamar SIEMPRE antes de crear o agendar un workout, para
    fijar zonas/objetivos con datos actuales y no con cifras asumidas.

    Args:
        date: Fecha ISO 'YYYY-MM-DD'. Por defecto hoy.

    Returns:
        dict: {"date", "lactate_threshold", "vo2max", "training_status",
               "race_predictions", "hr_zones" (las 5 zonas de FC de Garmin),
               "zones_check" (si las zonas configuradas siguen al umbral vigente),
               "readiness_today", "cycle_context" (solo si la
               usuaria registra su ciclo: fase y consideraciones de entrenamiento)}.
    """
    cdate = _d(date)
    out: dict[str, Any] = {"date": cdate, "_notes": {}}

    def _sub(key, fn):
        try:
            out[key] = fn()
        except Exception as e:  # noqa: BLE001
            out[key] = None
            out["_notes"][key] = f"{type(e).__name__}: {_scrub(e)}"


    def _readiness():
        r = _call("get_training_readiness", cdate)
        rec = r[0] if isinstance(r, list) and r else r
        if isinstance(rec, dict):
            return {"score": rec.get("score"), "level": rec.get("level")}
        return None

    _sub("lactate_threshold", _lt_compact)
    _sub("vo2max", lambda: _latest_vo2max(cdate))
    _sub("training_status", lambda: _slim_training_status(_call("get_training_status", cdate)))
    if not (out.get("vo2max") or {}).get("vo2max_running"):
        ts_v = (out.get("training_status") or {}).get("vo2max_running") \
            if isinstance(out.get("training_status"), dict) else None
        if ts_v:
            out["vo2max"] = {"vo2max_running": ts_v, "as_of": "estado de entrenamiento"}
    _sub("race_predictions", lambda: _fmt_race_predictions(_call("get_race_predictions")))
    _sub("hr_zones", _garmin_hr_zones)
    lthr = (out.get("lactate_threshold") or {}).get("threshold_hr_bpm")
    zs = (out.get("hr_zones") or {}).get("zones") or []
    if isinstance(lthr, (int, float)) and zs:
        hit = [z["zone"] for z in zs if z["from_bpm"] <= lthr
               and (z["to_bpm"] is None or lthr <= z["to_bpm"])]
        if hit:
            out["hr_zones"]["threshold_hr_zone"] = hit[0]
    _sub("zones_check", lambda: _zones_check(lthr))
    _sub("readiness_today", _readiness)

    def _cycle_ctx():
        b = _cycle_brief(cdate)
        if not b:
            return None
        return {**b, "training_considerations": _training_notes(
            b.get("phase"), b.get("cycle_type"), False, None, False),
            "more": "garmin_cycle_insights para ventana fértil, temperatura y detalle."}
    _sub("cycle_context", _cycle_ctx)
    if out.get("cycle_context") is None and "cycle_context" not in out["_notes"]:
        out.pop("cycle_context", None)

    if not out["_notes"]:
        out.pop("_notes")
    return out


# --------------------------------------------------------------------------- #
# Herramientas — crear / agendar entrenamientos (ESCRITURA)
# --------------------------------------------------------------------------- #
_STEP_BUILDERS = {
    "warmup": create_warmup_step,
    "interval": create_interval_step,
    "recovery": create_recovery_step,
    "rest": create_recovery_step,
    "cooldown": create_cooldown_step,
}


def _hr_target_dict() -> dict:
    return {"workoutTargetTypeId": 4, "workoutTargetTypeKey": "heart.rate.zone",
            "displayOrder": 1}


def _pace_target_dict() -> dict:
    # Garmin guarda el ritmo como velocidad (m/s) en un objetivo PACE_ZONE (id 6).
    return {"workoutTargetTypeId": 6, "workoutTargetTypeKey": "pace.zone",
            "displayOrder": 6}


def _pace_to_mps(pace_str: str) -> float:
    """'M:SS' por km -> velocidad en m/s."""
    mm, ss = str(pace_str).split(":")
    sec_per_km = int(mm) * 60 + int(ss)
    if sec_per_km <= 0:
        raise ValueError(f"Ritmo inválido: '{pace_str}'.")
    return 1000.0 / sec_per_km


def _make_step(spec: dict, order: int):
    kind = (spec.get("kind") or "interval").lower()
    builder = _STEP_BUILDERS.get(kind)
    if not builder:
        raise ValueError(f"Tipo de paso no soportado: '{kind}'. Usa warmup, interval, "
                         "recovery, rest o cooldown.")

    minutes, km = spec.get("minutes"), spec.get("km")
    if minutes is None and km is None:
        raise ValueError(f"El paso '{kind}' necesita 'minutes' (tiempo) o 'km' (distancia).")
    if minutes is not None and km is not None:
        raise ValueError(f"El paso '{kind}' no puede definir 'minutes' y 'km' a la vez; "
                         "elige tiempo o distancia.")
    secs = float(minutes) * 60.0 if minutes is not None else 60.0  # placeholder si es distancia

    hr_low, hr_high = spec.get("hr_low"), spec.get("hr_high")
    pace_slow, pace_fast = spec.get("pace_slow"), spec.get("pace_fast")
    has_hr = bool(hr_low or hr_high)
    has_pace = bool(pace_slow or pace_fast)
    if has_hr and has_pace:
        raise ValueError(
            f"El paso '{kind}' no puede llevar objetivo de FC y de ritmo a la vez; "
            "Garmin admite un solo objetivo por paso. Elige uno."
        )

    target = _pace_target_dict() if has_pace else (_hr_target_dict() if has_hr else None)
    step = builder(secs, order, target)

    if has_pace:
        speeds = []
        if pace_slow:
            speeds.append(_pace_to_mps(pace_slow))
        if pace_fast:
            speeds.append(_pace_to_mps(pace_fast))
        if len(speeds) == 1:  # un solo ritmo -> ventana automática de ±4 s/km
            sec = 1000.0 / speeds[0]
            speeds = [1000.0 / (sec + 4), 1000.0 / (sec - 4)]
        step.targetValueOne = round(min(speeds), 3)  # velocidad baja (ritmo lento)
        step.targetValueTwo = round(max(speeds), 3)  # velocidad alta (ritmo rápido)
    elif has_hr:
        low = int(hr_low) if hr_low else max(int(hr_high) - 20, 90)
        high = int(hr_high) if hr_high else int(hr_low) + 10
        step.targetValueOne = float(low)
        step.targetValueTwo = float(high)
        step.zoneNumber = None

    # Condición de fin por distancia: sobrescribe la de tiempo del helper.
    if km is not None:
        step.endCondition = {"conditionTypeId": 3, "conditionTypeKey": "distance",
                             "displayOrder": 3, "displayable": True}
        step.endConditionValue = float(km) * 1000.0  # metros
    return step


def _build_steps(specs: list, counter: list):
    out = []
    for spec in specs:
        if spec.get("repeat") and spec.get("steps"):
            order = counter[0]; counter[0] += 1
            sub = _build_steps(spec["steps"], counter)
            out.append(create_repeat_group(int(spec["repeat"]), sub, order))
        else:
            order = counter[0]; counter[0] += 1
            out.append(_make_step(spec, order))
    return out


def _estimate_secs(specs: list) -> float:
    total = 0.0
    for spec in specs:
        if spec.get("repeat") and spec.get("steps"):
            total += int(spec["repeat"]) * _estimate_secs(spec["steps"])
        elif spec.get("minutes") is not None:
            total += float(spec["minutes"]) * 60.0
        elif spec.get("km") is not None:
            # Estimar con el ritmo objetivo del paso; si no hay, asumir 6:00/km.
            paces = []
            for k in ("pace_fast", "pace_slow"):
                if spec.get(k):
                    mm, ss = str(spec[k]).split(":")
                    paces.append(int(mm) * 60 + int(ss))
            sec_per_km = (sum(paces) / len(paces)) if paces else 360.0
            total += float(spec["km"]) * sec_per_km
    return total


@mcp.tool(
    name="garmin_create_running_workout",
    annotations={"title": "Crear y agendar entrenamiento en el reloj", "readOnlyHint": False,
                 "destructiveHint": False, "idempotentHint": False, "openWorldHint": True},
)
def garmin_create_running_workout(name: str, steps: list, schedule_date: Optional[str] = None,
                                  description: Optional[str] = None) -> dict:
    """Crea un entrenamiento de carrera estructurado y lo sube al reloj; opcionalmente lo
    agenda en una fecha. ANTES de llamar, refresca la calibración con
    garmin_get_training_calibration y fija los objetivos de FC con esos valores actuales.

    Estructura de 'steps' (lista ordenada). Cada paso es un dict:
        {"kind": "warmup|interval|recovery|rest|cooldown",
         # Duración: elige tiempo O distancia (uno de los dos):
         "minutes": <número>,   # por tiempo
         "km": <número>,        # por distancia (p. ej. 1.0 = 1 km; 0.4 = 400 m)
         # Objetivo OPCIONAL — elige FC O ritmo (no ambos en el mismo paso):
         "hr_low": <bpm>, "hr_high": <bpm>,  # objetivo de FC (techo = hr_high)
         "pace_slow": "M:SS", "pace_fast": "M:SS"  # objetivo de RITMO por km
        }
    Notas de ritmo: se dan en min/km. 'pace_slow' es el extremo lento (p. ej. "4:40") y
    'pace_fast' el rápido ("4:30"). Si solo das uno, se crea una ventana de ±4 s/km.

    Para repeticiones (p. ej. 3×(10 min + 3 min trote)), usa un bloque:
        {"repeat": 3, "steps": [ {paso de trabajo}, {paso de recuperación} ]}

    Ejemplo con FC (3×10 umbral, techo 160, recuperaciones trotando):
        steps=[
          {"kind":"warmup","minutes":15,"hr_high":140},
          {"repeat":3,"steps":[
              {"kind":"interval","minutes":10,"hr_low":153,"hr_high":160},
              {"kind":"recovery","minutes":3,"hr_high":140}]},
          {"kind":"cooldown","minutes":10,"hr_high":140}
        ]

    Ejemplo por DISTANCIA y ritmo (5×1 km a 4:20-4:30 con 400 m de trote):
        steps=[
          {"kind":"warmup","minutes":15,"hr_high":140},
          {"repeat":5,"steps":[
              {"kind":"interval","km":1.0,"pace_fast":"4:20","pace_slow":"4:30"},
              {"kind":"recovery","km":0.4,"hr_high":140}]},
          {"kind":"cooldown","minutes":10,"hr_high":140}
        ]

    Args:
        name: Nombre del entrenamiento.
        steps: Lista de pasos/bloques como se describe arriba.
        schedule_date: Fecha ISO 'YYYY-MM-DD' para agendarlo (opcional).
        description: Nota libre del entrenamiento (opcional).

    Returns:
        dict: {"workout_id", "name", "num_steps", "estimated_min", "scheduled_for"}.
    """
    try:
        if not isinstance(steps, list) or not steps:
            return {"error": "Proporciona al menos un paso en 'steps'."}
        counter = [1]
        built = _build_steps(steps, counter)
        est = _estimate_secs(steps)
        workout = RunningWorkout(
            workoutName=name,
            estimatedDurationInSecs=int(est) or None,
            description=description,
            workoutSegments=[WorkoutSegment(
                segmentOrder=1,
                sportType={"sportTypeId": 1, "sportTypeKey": "running"},
                workoutSteps=built,
            )],
        )
        result = _call("upload_running_workout", workout) or {}
        wid = result.get("workoutId") or result.get("workoutid")
        scheduled = None
        if schedule_date and wid:
            sd = _d(schedule_date)
            _call("schedule_workout", wid, sd)
            scheduled = sd
        out = {
            "workout_id": wid,
            "name": name,
            "num_steps": counter[0] - 1,
            "estimated_min": round(est / 60.0, 1),
            "scheduled_for": scheduled,
        }
        warn = check_workout_name(name)
        if warn:
            out["aviso"] = warn
        return out
    except Exception as e:  # noqa: BLE001
        return _err(e)


# --------------------------------------------------------------------------- #
# Herramientas — series intradía con ventana horaria (payload pequeño)
# --------------------------------------------------------------------------- #
def _ts_local(ts_ms: float):
    """(str 'HH:MM', minutos del día) en hora local a partir de epoch ms."""
    dt = datetime.fromtimestamp(ts_ms / 1000, timezone.utc) + timedelta(hours=TZ_OFFSET)
    return dt.strftime("%H:%M"), dt.hour * 60 + dt.minute


def _hhmm_min(s: Optional[str]):
    """'HH:MM' -> minutos del día (o None si no aplica/mal formado)."""
    if not s:
        return None
    try:
        hh, mm = str(s).split(":")
        return int(hh) * 60 + int(mm)
    except (ValueError, AttributeError):
        return None


def _in_window(m: int, start_min: Optional[int], end_min: Optional[int]) -> bool:
    if start_min is not None and m < start_min:
        return False
    if end_min is not None and m > end_min:
        return False
    return True


@mcp.tool(
    name="garmin_get_hr_intraday",
    annotations={"title": "FC intradía (ventana)", "readOnlyHint": True,
                 "destructiveHint": False, "idempotentHint": True, "openWorldHint": True},
)
def garmin_get_hr_intraday(date: Optional[str] = None, start_hhmm: Optional[str] = None,
                           end_hhmm: Optional[str] = None) -> dict:
    """Frecuencia cardíaca punto a punto (cadencia ~2 min) en una ventana horaria local.
    Filtrar por ventana mantiene el payload pequeño (p. ej. la hora de una carrera, ~50-75
    puntos, en vez del día entero).

    Args:
        date: Fecha ISO 'YYYY-MM-DD'. Por defecto hoy.
        start_hhmm: Inicio de la ventana en hora local 'HH:MM' (opcional).
        end_hhmm: Fin de la ventana en hora local 'HH:MM' (opcional).

    Returns:
        dict: {"date", "window", "summary": {mean, min, max, n}, "series": [{t, bpm}]}.
    """
    cdate = _d(date)
    try:
        h = _call("get_heart_rates", cdate) or {}
        vals = h.get("heartRateValues") or []
        s_min, e_min = _hhmm_min(start_hhmm), _hhmm_min(end_hhmm)
        series, bpms = [], []
        for p in vals:
            if not isinstance(p, list) or len(p) < 2 or p[1] is None:
                continue
            t, m = _ts_local(p[0])
            if not _in_window(m, s_min, e_min):
                continue
            bpm = int(p[1])
            series.append({"t": t, "bpm": bpm})
            bpms.append(bpm)
        summary = {
            "mean": round(sum(bpms) / len(bpms)) if bpms else None,
            "min": min(bpms) if bpms else None,
            "max": max(bpms) if bpms else None,
            "n": len(bpms),
        }
        return {"date": cdate, "window": {"start": start_hhmm, "end": end_hhmm},
                "summary": summary, "series": series}
    except Exception as e:  # noqa: BLE001
        return _err(e)


@mcp.tool(
    name="garmin_get_stress_intraday",
    annotations={"title": "Estrés intradía (ventana)", "readOnlyHint": True,
                 "destructiveHint": False, "idempotentHint": True, "openWorldHint": True},
)
def garmin_get_stress_intraday(date: Optional[str] = None, start_hhmm: Optional[str] = None,
                               end_hhmm: Optional[str] = None) -> dict:
    """Estrés punto a punto (cadencia ~3 min) y Body Battery en una ventana horaria local.
    Excluye del promedio los valores -1 (movimiento) y -2 (no fiable). Filtrar por ventana
    mantiene el payload pequeño.

    Args:
        date: Fecha ISO 'YYYY-MM-DD'. Por defecto hoy.
        start_hhmm: Inicio de la ventana en hora local 'HH:MM' (opcional).
        end_hhmm: Fin de la ventana en hora local 'HH:MM' (opcional).

    Returns:
        dict: {"date", "window", "summary": {mean_valid, max, n_valid, n_gated},
               "body_battery": {start, end, drained}, "series": [{t, stress}]}.
    """
    cdate = _d(date)
    try:
        data = _call("get_stress_data", cdate) or {}
        sv = data.get("stressValuesArray") or []
        bb = data.get("bodyBatteryValuesArray") or []
        s_min, e_min = _hhmm_min(start_hhmm), _hhmm_min(end_hhmm)

        series, valid, n_gated = [], [], 0
        for p in sv:
            if not isinstance(p, list) or len(p) < 2 or p[1] is None:
                continue
            t, m = _ts_local(p[0])
            if not _in_window(m, s_min, e_min):
                continue
            stress = int(p[1])
            series.append({"t": t, "stress": stress})
            if stress < 0:  # -1 movimiento, -2 no fiable
                n_gated += 1
            else:
                valid.append(stress)

        bb_levels = []
        for p in bb:
            if not isinstance(p, list) or len(p) < 2:
                continue
            t, m = _ts_local(p[0])
            if not _in_window(m, s_min, e_min):
                continue
            level = p[-1]  # el nivel es el último elemento (tolera [ts,lvl] y [ts,estado,lvl])
            if isinstance(level, (int, float)) and 0 <= level <= 100:
                bb_levels.append(int(level))

        body_battery = {
            "start": bb_levels[0] if bb_levels else None,
            "end": bb_levels[-1] if bb_levels else None,
            "drained": (bb_levels[0] - bb_levels[-1]) if len(bb_levels) >= 2 else None,
        }
        summary = {
            "mean_valid": round(sum(valid) / len(valid)) if valid else None,
            "max": max(valid) if valid else None,
            "n_valid": len(valid),
            "n_gated": n_gated,
        }
        return {"date": cdate, "window": {"start": start_hhmm, "end": end_hhmm},
                "summary": summary, "body_battery": body_battery, "series": series}
    except Exception as e:  # noqa: BLE001
        return _err(e)


# --------------------------------------------------------------------------- #
# Herramientas — fuerza (gimnasio) y natación
# --------------------------------------------------------------------------- #
# sportTypeId de fuerza en el workout-service. No está documentado por Garmin y ha
# cambiado entre versiones; se puede sobrescribir sin tocar el código si hiciera falta.
# Verifícalo con garmin_inspect_workout_schema (paso previo obligatorio, ver docstring).
STRENGTH_SPORT_TYPE_ID = int(os.environ.get("STRENGTH_SPORT_TYPE_ID", "5"))

# IDs de estilo de nado y equipamiento. NO VERIFICADOS contra tu cuenta: Garmin no los
# documenta. Cada herramienta acepta también el id numérico directo para saltarse este
# mapa. Confírmalos con garmin_inspect_workout_schema antes de fiarte de ellos.
_STROKE_IDS = {"free": 5, "backstroke": 1, "breaststroke": 2, "butterfly": 4,
               "drill": 3, "im": 6, "mixed": 7, "choice": 0}
_EQUIPMENT_IDS = {"none": 0, "swim_fins": 1, "swim_kickboard": 2, "swim_paddles": 3,
                  "swim_pull_buoy": 4, "swim_snorkel": 5}

_GRAMS_PER_KG = 1000.0


def _kg(grams: Optional[float]) -> Optional[float]:
    """Gramos (unidad nativa de Garmin en series de fuerza) -> kg."""
    if grams is None:
        return None
    return round(float(grams) / _GRAMS_PER_KG, 1)


def _pace_100m(seconds: Optional[float], meters: Optional[float]) -> Optional[str]:
    """Ritmo 'M:SS' por 100 m."""
    if not seconds or not meters:
        return None
    sec = float(seconds) * 100.0 / float(meters)
    return f"{int(sec // 60)}:{int(sec % 60):02d}"


def _top_exercise(exercises: list) -> dict:
    """Elige el ejercicio con mayor probabilidad de reconocimiento del reloj."""
    if not exercises:
        return {"category": None, "name": None, "confidence": None}
    top = max(exercises, key=lambda e: (e or {}).get("probability") or 0)
    return {"category": top.get("category"), "name": top.get("name"),
            "confidence": top.get("probability")}


@mcp.tool(
    name="garmin_get_strength_session",
    annotations={"title": "Leer sesión de fuerza", "readOnlyHint": True,
                 "destructiveHint": False, "idempotentHint": True, "openWorldHint": True},
)
def garmin_get_strength_session(activity_id: str) -> dict:
    """Identifica los ejercicios realizados en una sesión de gimnasio, con series,
    repeticiones, carga y volumen. Usa primero garmin_list_activities o
    garmin_get_last_activity para obtener el activity_id.

    Las series marcadas como REST se excluyen del conteo pero alimentan el descanso medio.
    El campo 'confidence' es la probabilidad del reconocimiento automático del reloj:
    valores bajos o name=null significan que el movimiento no se identificó bien y no
    debe usarse para decidir progresión de carga sin confirmarlo a mano.

    Args:
        activity_id: ID de la actividad de fuerza.

    Returns:
        dict: {"activity_id", "total_sets", "total_volume_kg", "avg_rest_s",
               "exercises": [{category, name, confidence, sets, total_reps,
               max_weight_kg, volume_kg, set_detail: [{reps, weight_kg, duration_s}]}]}.
    """
    try:
        raw = _call("get_activity_exercise_sets", activity_id) or {}
        sets = raw.get("exerciseSets") or []
        if not sets:
            return {"activity_id": activity_id,
                    "error": "Sin series registradas. Puede no ser una actividad de fuerza, "
                             "o el reloj no registró series (modo libre sin detección)."}

        grouped: dict = {}
        rests: list = []
        total_volume = 0.0
        active = 0

        for s in sets:
            if str(s.get("setType") or "").upper() == "REST":
                if s.get("duration"):
                    rests.append(float(s["duration"]))
                continue
            active += 1
            ident = _top_exercise(s.get("exercises") or [])
            key = ident["name"] or ident["category"] or "DESCONOCIDO"
            reps = s.get("repetitionCount") or 0
            w = _kg(s.get("weight"))
            vol = (w or 0) * reps
            total_volume += vol

            e = grouped.setdefault(key, {
                "category": ident["category"], "name": ident["name"],
                "confidence": ident["confidence"], "sets": 0, "total_reps": 0,
                "max_weight_kg": None, "volume_kg": 0.0, "set_detail": [],
            })
            e["sets"] += 1
            e["total_reps"] += reps
            e["volume_kg"] = round(e["volume_kg"] + vol, 1)
            if w is not None:
                e["max_weight_kg"] = w if e["max_weight_kg"] is None else max(e["max_weight_kg"], w)
            e["set_detail"].append({"reps": reps, "weight_kg": w,
                                    "duration_s": round(s["duration"], 1) if s.get("duration") else None})

        return {
            "activity_id": activity_id,
            "total_sets": active,
            "total_volume_kg": round(total_volume, 1),
            "avg_rest_s": round(sum(rests) / len(rests), 1) if rests else None,
            "exercises": list(grouped.values()),
        }
    except Exception as e:  # noqa: BLE001
        return _err(e)


@mcp.tool(
    name="garmin_get_swim_session",
    annotations={"title": "Leer sesión de natación", "readOnlyHint": True,
                 "destructiveHint": False, "idempotentHint": True, "openWorldHint": True},
)
def garmin_get_swim_session(activity_id: str) -> dict:
    """Analiza una sesión de natación: distancia, ritmo por 100 m, SWOLF, brazadas y
    estilo, con el desglose intervalo a intervalo.

    SWOLF = segundos por largo + brazadas por largo. Bajar SWOLF a igual ritmo indica
    mejor eficiencia técnica; útil para seguir el trabajo con pull buoy.

    Args:
        activity_id: ID de la actividad de natación.

    Returns:
        dict: {"activity_id", "pool_length_m", "total_distance_m", "total_time_s",
               "avg_pace_100m", "avg_swolf", "avg_strokes", "avg_hr",
               "intervals": [{index, distance_m, time_s, pace_100m, stroke, swolf,
               strokes, avg_hr}]}.
    """
    try:
        act = _call("get_activity", activity_id) or {}
        summary = act.get("summaryDTO") or act
        splits = _call("get_activity_splits", activity_id) or {}

        dist = summary.get("distance")
        dur = summary.get("duration")

        intervals = []
        for i, lap in enumerate(splits.get("lapDTOs") or [], start=1):
            d, t = lap.get("distance"), lap.get("duration")
            intervals.append({
                "index": i,
                "distance_m": round(d, 1) if d else None,
                "time_s": round(t, 1) if t else None,
                "pace_100m": _pace_100m(t, d),
                "stroke": lap.get("swimStroke"),
                "swolf": lap.get("avgSwolf"),
                "strokes": lap.get("totalNumberOfStrokes"),
                "avg_hr": lap.get("averageHR"),
            })

        return {
            "activity_id": activity_id,
            "pool_length_m": summary.get("poolLength"),
            "total_distance_m": round(dist, 1) if dist else None,
            "total_time_s": round(dur, 1) if dur else None,
            "avg_pace_100m": _pace_100m(dur, dist),
            "avg_swolf": summary.get("avgSwolf"),
            "avg_strokes": summary.get("avgStrokes"),
            "avg_hr": summary.get("averageHR"),
            "intervals": intervals,
        }
    except Exception as e:  # noqa: BLE001
        return _err(e)


@mcp.tool(
    name="garmin_create_strength_workout",
    annotations={"title": "Crear entrenamiento de fuerza", "readOnlyHint": False,
                 "destructiveHint": False, "idempotentHint": False, "openWorldHint": True},
)
def garmin_create_strength_workout(name: str, exercises: list,
                                   schedule_date: Optional[str] = None,
                                   description: Optional[str] = None) -> dict:
    """Crea un entrenamiento de fuerza y lo sube al reloj; opcionalmente lo agenda.

    IMPORTANTE: la primera vez, corre garmin_inspect_workout_schema para confirmar el
    sportTypeId de fuerza. Garmin no lo documenta y aquí se asume 5; si tu cuenta usa
    otro, la subida falla o queda como "otro". Se corrige con la variable de entorno
    STRENGTH_SPORT_TYPE_ID, sin tocar código.

    Estructura de 'exercises' (lista ordenada). Cada ejercicio es un dict:
        {"category": "SQUAT",              # obligatorio, en MAYÚSCULAS
         "exercise": "DUMBBELL_SPLIT_SQUAT",  # opcional; nombre EXACTO del catálogo
                                           # (búscalo con garmin_search_exercises)
         "sets": 4,                        # series (por defecto 1)
         "reps": 8,                        # repeticiones por serie
         "seconds": 45,                    # O duración, para isométricos (excluyente con reps)
         "weight_kg": 20,                  # carga opcional
         "rest_s": 120}                    # descanso tras cada serie (por defecto 90)

    Ejemplo (bloque unilateral pesado tipo Kongsgaard):
        exercises=[
          {"category":"SQUAT","exercise":"DUMBBELL_SPLIT_SQUAT","sets":4,"reps":8,
           "weight_kg":20,"rest_s":150},
          {"category":"DEADLIFT","exercise":"SINGLE_LEG_ROMANIAN_DEADLIFT_WITH_DUMBBELL",
           "sets":3,"reps":8,"weight_kg":16,"rest_s":120},
          {"category":"PLANK","exercise":"SINGLE_LEG_SIDE_PLANK","sets":3,"seconds":30,"rest_s":60}
        ]

    Args:
        name: Nombre del entrenamiento.
        exercises: Lista de ejercicios como se describe arriba.
        schedule_date: Fecha ISO 'YYYY-MM-DD' para agendarlo (opcional).
        description: Nota libre (opcional).

    Returns:
        dict: {"workout_id", "name", "num_steps", "total_sets", "estimated_min",
               "scheduled_for"}.
    """
    try:
        if not isinstance(exercises, list) or not exercises:
            return {"error": "Proporciona al menos un ejercicio en 'exercises'."}
        invalid = validate_strength_payload(name, exercises)
        if invalid:
            return invalid

        steps: list = []
        order = 1
        est = 0.0
        total_sets = 0

        for ex in exercises:
            cat = (ex.get("category") or "").upper().strip()
            if not cat:
                return {"error": f"Cada ejercicio necesita 'category' (p. ej. 'SQUAT'). Recibido: {ex}"}
            reps, secs = ex.get("reps"), ex.get("seconds")
            if reps is not None and secs is not None:
                return {"error": f"El ejercicio '{cat}' no puede llevar 'reps' y 'seconds' a la vez."}
            if reps is None and secs is None:
                return {"error": f"El ejercicio '{cat}' necesita 'reps' o 'seconds'."}

            n_sets = int(ex.get("sets") or 1)
            rest_s = int(ex.get("rest_s") if ex.get("rest_s") is not None else 90)
            total_sets += n_sets

            for _ in range(n_sets):
                if secs is not None:
                    end = {"conditionTypeId": 2, "conditionTypeKey": "time",
                           "displayOrder": 2, "displayable": True}
                    end_val = float(secs)
                    est += float(secs)
                else:
                    # reps = conditionTypeId 10 en el workout-service de Garmin.
                    end = {"conditionTypeId": 10, "conditionTypeKey": "reps",
                           "displayOrder": 10, "displayable": True}
                    end_val = float(reps)
                    est += float(reps) * 3.5  # ~3,5 s por repetición en tempo lento

                step = {
                    "type": "ExecutableStepDTO",
                    "stepOrder": order,
                    "stepType": {"stepTypeId": 3, "stepTypeKey": "interval", "displayOrder": 3},
                    "endCondition": end,
                    "endConditionValue": end_val,
                    "targetType": {"workoutTargetTypeId": 1, "workoutTargetTypeKey": "no.target",
                                   "displayOrder": 1},
                    "category": cat,
                }
                if ex.get("exercise"):
                    step["exerciseName"] = str(ex["exercise"]).upper().strip()
                if ex.get("weight_kg"):
                    step["weightValue"] = float(ex["weight_kg"])
                    step["weightUnit"] = {"unitKey": "kilogram"}
                steps.append(step)
                order += 1

                if rest_s > 0:
                    steps.append({
                        "type": "ExecutableStepDTO",
                        "stepOrder": order,
                        "stepType": {"stepTypeId": 5, "stepTypeKey": "rest", "displayOrder": 5},
                        "endCondition": {"conditionTypeId": 2, "conditionTypeKey": "time",
                                         "displayOrder": 2, "displayable": True},
                        "endConditionValue": float(rest_s),
                        "targetType": {"workoutTargetTypeId": 1,
                                       "workoutTargetTypeKey": "no.target", "displayOrder": 1},
                    })
                    order += 1
                    est += rest_s

        sport = {"sportTypeId": STRENGTH_SPORT_TYPE_ID,
                 "sportTypeKey": "strength_training", "displayOrder": STRENGTH_SPORT_TYPE_ID}
        payload = {
            "workoutName": name,
            "description": description,
            "sportType": sport,
            "estimatedDurationInSecs": int(est) or None,
            "workoutSegments": [{
                "segmentOrder": 1,
                "sportType": sport,
                "workoutSteps": steps,
            }],
        }
        payload = {k: v for k, v in payload.items() if v is not None}

        result = _call("upload_workout", payload) or {}
        wid = result.get("workoutId") or result.get("workoutid")
        scheduled = None
        if schedule_date and wid:
            sd = _d(schedule_date)
            _call("schedule_workout", wid, sd)
            scheduled = sd
        out = {"workout_id": wid, "name": name, "num_steps": len(steps),
               "total_sets": total_sets, "estimated_min": round(est / 60.0, 1),
               "scheduled_for": scheduled}
        warn = check_workout_name(name)
        if warn:
            out["aviso"] = warn
        return out
    except Exception as e:  # noqa: BLE001
        return _err(e)


@mcp.tool(
    name="garmin_create_swim_workout",
    annotations={"title": "Crear entrenamiento de natación", "readOnlyHint": False,
                 "destructiveHint": False, "idempotentHint": False, "openWorldHint": True},
)
def garmin_create_swim_workout(name: str, steps: list, pool_length_m: float = 25.0,
                               schedule_date: Optional[str] = None,
                               description: Optional[str] = None) -> dict:
    """Crea un entrenamiento de natación en piscina y lo sube al reloj; opcionalmente
    lo agenda.

    Estructura de 'steps' (lista ordenada). Cada paso es un dict:
        {"kind": "warmup|interval|recovery|rest|cooldown",
         "meters": 200,          # por distancia (elige metros O segundos)
         "seconds": 60,          # por tiempo (p. ej. descansos)
         "stroke": "free",       # free, backstroke, breaststroke, butterfly, drill, im, mixed, choice
         "stroke_id": 5,         # alternativa: id numérico directo (tiene prioridad)
         "equipment": "swim_pull_buoy",   # none, swim_fins, swim_kickboard, swim_paddles,
                                          # swim_pull_buoy, swim_snorkel
         "rest_s": 20}           # descanso tras el paso (opcional)

    Para repeticiones usa un bloque:  {"repeat": 8, "steps": [ {...}, {...} ]}

    Ejemplo (sesión con pull buoy, sin patada, para descargar la cadera):
        steps=[
          {"kind":"warmup","meters":300,"stroke":"free"},
          {"repeat":8,"steps":[
              {"kind":"interval","meters":100,"stroke":"free",
               "equipment":"swim_pull_buoy","rest_s":20}]},
          {"kind":"cooldown","meters":200,"stroke":"choice"}
        ]

    NOTA: los ids de estilo y equipamiento no están documentados por Garmin. Si el reloj
    muestra un estilo distinto al pedido, confirma los ids con
    garmin_inspect_workout_schema y usa 'stroke_id' directamente.

    Args:
        name: Nombre del entrenamiento.
        steps: Lista de pasos/bloques como se describe arriba.
        pool_length_m: Longitud de la piscina en metros (por defecto 25).
        schedule_date: Fecha ISO 'YYYY-MM-DD' para agendarlo (opcional).
        description: Nota libre (opcional).

    Returns:
        dict: {"workout_id", "name", "num_steps", "total_distance_m", "estimated_min",
               "scheduled_for"}.
    """
    try:
        if not isinstance(steps, list) or not steps:
            return {"error": "Proporciona al menos un paso en 'steps'."}

        counter = [1]
        totals = {"m": 0.0, "s": 0.0}

        def _one(spec: dict):
            kind = (spec.get("kind") or "interval").lower()
            builder = _STEP_BUILDERS.get(kind)
            if not builder:
                raise ValueError(f"Tipo de paso no soportado: '{kind}'. Usa warmup, "
                                 "interval, recovery, rest o cooldown.")
            meters, seconds = spec.get("meters"), spec.get("seconds")
            if meters is None and seconds is None:
                raise ValueError(f"El paso '{kind}' necesita 'meters' o 'seconds'.")
            if meters is not None and seconds is not None:
                raise ValueError(f"El paso '{kind}' no puede definir 'meters' y 'seconds' a la vez.")

            order = counter[0]; counter[0] += 1
            secs = float(seconds) if seconds is not None else 60.0
            step = builder(secs, order, None)

            if meters is not None:
                step.endCondition = {"conditionTypeId": 3, "conditionTypeKey": "distance",
                                     "displayOrder": 3, "displayable": True}
                step.endConditionValue = float(meters)
                totals["m"] += float(meters)
                totals["s"] += float(meters) / 100.0 * 120.0  # estimación a 2:00/100 m
            else:
                totals["s"] += secs

            sid = spec.get("stroke_id")
            if sid is None:
                sid = _STROKE_IDS.get(str(spec.get("stroke") or "free").lower(), 5)
            step.strokeType = {"strokeTypeId": int(sid), "displayOrder": int(sid)}

            eq = spec.get("equipment")
            if eq:
                eid = _EQUIPMENT_IDS.get(str(eq).lower())
                if eid is None:
                    raise ValueError(f"Equipamiento no reconocido: '{eq}'. Opciones: "
                                     + ", ".join(_EQUIPMENT_IDS))
                step.equipmentType = {"equipmentTypeId": eid, "displayOrder": eid}

            out = [step]
            rest_s = spec.get("rest_s")
            if rest_s:
                r_order = counter[0]; counter[0] += 1
                rest = create_recovery_step(float(rest_s), r_order, None)
                out.append(rest)
                totals["s"] += float(rest_s)
            return out

        def _build(specs: list) -> list:
            out = []
            for spec in specs:
                if spec.get("repeat") and spec.get("steps"):
                    order = counter[0]; counter[0] += 1
                    n = int(spec["repeat"])
                    before = dict(totals)
                    sub = _build(spec["steps"])
                    # el bloque se ejecuta n veces: escalar lo acumulado dentro
                    totals["m"] = before["m"] + (totals["m"] - before["m"]) * n
                    totals["s"] = before["s"] + (totals["s"] - before["s"]) * n
                    out.append(create_repeat_group(n, sub, order))
                else:
                    out.extend(_one(spec))
            return out

        built = _build(steps)

        workout = SwimmingWorkout(
            workoutName=name,
            estimatedDurationInSecs=int(totals["s"]) or None,
            description=description,
            poolLength=float(pool_length_m),
            poolLengthUnit={"unitId": 1, "unitKey": "meter", "factor": 100.0},
            workoutSegments=[WorkoutSegment(
                segmentOrder=1,
                sportType={"sportTypeId": 4, "sportTypeKey": "swimming", "displayOrder": 3},
                workoutSteps=built,
            )],
        )
        result = _call("upload_swimming_workout", workout) or {}
        wid = result.get("workoutId") or result.get("workoutid")
        scheduled = None
        if schedule_date and wid:
            sd = _d(schedule_date)
            _call("schedule_workout", wid, sd)
            scheduled = sd
        return {"workout_id": wid, "name": name, "num_steps": counter[0] - 1,
                "total_distance_m": round(totals["m"]), "pool_length_m": pool_length_m,
                "estimated_min": round(totals["s"] / 60.0, 1), "scheduled_for": scheduled}
    except Exception as e:  # noqa: BLE001
        return _err(e)


@mcp.tool(
    name="garmin_inspect_workout_schema",
    annotations={"title": "Inspeccionar esquema de entrenamiento", "readOnlyHint": True,
                 "destructiveHint": False, "idempotentHint": True, "openWorldHint": True},
)
def garmin_inspect_workout_schema(workout_id: Optional[str] = None) -> dict:
    """Descarga un entrenamiento existente para ver el JSON real que usa Garmin.

    Sirve para verificar empíricamente los ids que Garmin no documenta: sportTypeId de
    fuerza, strokeTypeId de cada estilo de nado y equipmentTypeId. Procedimiento:
    crea a mano en la app Garmin Connect un entrenamiento del tipo que quieras verificar,
    llama a esta herramienta sin argumentos para listarlo, y luego con su workout_id
    para leer el JSON completo.

    Args:
        workout_id: ID del entrenamiento. Si se omite, lista los disponibles.

    Returns:
        dict: {"count", "workouts": [{workout_id, name, sport, sport_type_id}]} si no se
              da workout_id; si se da, el JSON completo del entrenamiento.
    """
    try:
        if not workout_id:
            data = _call("get_workouts") or []
            items = data if isinstance(data, list) else data.get("workoutList", [])
            out = []
            for w in items:
                st = w.get("sportType") or {}
                out.append({"workout_id": w.get("workoutId"),
                            "name": w.get("workoutName"),
                            "sport": st.get("sportTypeKey"),
                            "sport_type_id": st.get("sportTypeId")})
            return {"count": len(out), "workouts": out}
        return _strip(_call("get_workout_by_id", workout_id))
    except Exception as e:  # noqa: BLE001
        return _err(e)


# --------------------------------------------------------------------------- #
# Herramientas — gestión de entrenamientos y catálogo de ejercicios
# --------------------------------------------------------------------------- #
def _delete_workouts(workout_ids: list) -> dict:
    ok, fail = [], []
    for wid in workout_ids:
        try:
            _call("delete_workout", str(wid))
            ok.append(str(wid))
        except Exception as exc:  # noqa: BLE001 — se reporta el fallo por id
            fail.append({"workout_id": str(wid), "error": _scrub(exc)[:200]})
    return {"borrados": ok, "fallidos": fail}


def _workout_names(workout_ids: list) -> dict:
    try:
        data = _call("get_workouts") or []
        items = data if isinstance(data, list) else data.get("workoutList", [])
        names = {str(w.get("workoutId")): w.get("workoutName") for w in items}
    except Exception:  # noqa: BLE001
        names = {}
    return {str(w): names.get(str(w)) for w in workout_ids}


async def _confirmed_delete(workout_ids: list, ctx: Context):
    ids = [str(w) for w in workout_ids]
    if not ids:
        return {"borrados": [], "fallidos": [], "error": "No se indicó ningún entrenamiento."}
    names = await anyio.to_thread.run_sync(_workout_names, ids)
    lines = "\n".join(f"- {names.get(w) or 'sin nombre'} (id {w})" for w in ids)
    what = "este entrenamiento" if len(ids) == 1 else f"estos {len(ids)} entrenamientos"
    binding = "delete:" + ",".join(sorted(ids))
    answer = await _confirm(
        ctx, f"¿Borrar de Garmin Connect {what} y su agenda en el reloj? "
             f"No se puede deshacer.\n{lines}", binding)
    if isinstance(answer, mcp_types.InputRequiredResult):
        return answer
    if answer == "no":
        return {"borrados": [], "fallidos": [], "cancelado": True,
                "mensaje": "El usuario no confirmó en el aviso del servidor; no se borró nada."}
    out = await anyio.to_thread.run_sync(_delete_workouts, ids)
    out["confirmacion"] = "usuario" if answer == "si" else "chat"
    return out


@mcp.tool(
    name="garmin_delete_workout",
    annotations={"title": "Borrar un entrenamiento", "readOnlyHint": False,
                 "destructiveHint": True, "idempotentHint": True, "openWorldHint": True},
)
async def garmin_delete_workout(workout_id: str, ctx: Context) -> dict:
    """Borra UN entrenamiento de Garmin Connect (y su agenda en el reloj).
    Obtén el workout_id con garmin_inspect_workout_schema sin argumentos.
    Irreversible: el servidor le pide confirmación al usuario si el cliente lo permite;
    si no, confírmalo tú en el chat antes de llamar."""
    return await _confirmed_delete([workout_id], ctx)


@mcp.tool(
    name="garmin_delete_workouts",
    annotations={"title": "Borrar varios entrenamientos", "readOnlyHint": False,
                 "destructiveHint": True, "idempotentHint": True, "openWorldHint": True},
)
async def garmin_delete_workouts(workout_ids: list[str], ctx: Context) -> dict:
    """Borra VARIOS entrenamientos por id en una sola llamada. Reporta cuáles
    se borraron y cuáles fallaron. Irreversible: el servidor le pide confirmación al
    usuario si el cliente lo permite; si no, confírmalo tú en el chat antes de llamar."""
    return await _confirmed_delete(workout_ids, ctx)


@mcp.tool(
    name="garmin_validate_exercise",
    annotations={"title": "Validar ejercicio de fuerza", "readOnlyHint": True,
                 "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
)
def garmin_validate_exercise(category: str, exercise: Optional[str] = None) -> dict:
    """Verifica si una categoría/ejercicio existe en el catálogo oficial de Garmin
    antes de crear un entrenamiento de fuerza. Devuelve sugerencias si no existe."""
    msg = validate_exercise(category, exercise)
    return {"valido": msg is None, "detalle": msg}


@mcp.tool(
    name="garmin_search_exercises",
    annotations={"title": "Buscar ejercicios de fuerza", "readOnlyHint": True,
                 "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
)
def garmin_search_exercises(texto: str, category: Optional[str] = None, limit: int = 20) -> dict:
    """Busca nombres válidos de ejercicio por texto (p. ej. 'hip thrust', 'stretch calf').
    Úsalo para encontrar el nombre exacto antes de crear un entrenamiento."""
    q = _norm(texto)
    pool = CATALOG.get(_norm(category), set()) if category else set(_ALL_NAMES)
    hits = sorted(n for n in pool if all(tok in n for tok in q.split("_") if tok))
    return {"resultados": [{"exercise": n, "category": _ALL_NAMES[n]} for n in hits[:limit]],
            "total": len(hits)}


# --------------------------------------------------------------------------- #
# Herramientas — dispositivos y ajustes de la cuenta
# --------------------------------------------------------------------------- #
# Garmin no publica una API para esto: se usan las peticiones de la web de Garmin Connect que
# la librería garminconnect envuelve y probó contra una cuenta real (zonas de FC, dispositivo
# de entrenamiento principal, ajustes de usuario) y la del wearable principal que documenta
# (PUT .../device-info/{id}/primary-activity-tracker). Cada cambio sigue el mismo camino: se
# lee el valor actual, se muestra el cambio sin aplicarlo, se aplica solo con apply=True y el
# sí del usuario (el servidor pregunta si el cliente lo permite) y se vuelve a leer para
# comprobarlo. El cambio llega al reloj o a la banda en su próxima sincronización.

_ZONE_KEYS = [f"zone{i}Floor" for i in range(1, 6)]
_ZONE_METHODS = ("LACTATE_THRESHOLD", "HR_MAX", "HR_RESERVE")
_APPLY_NOTE = ("No se aplicó nada. Muéstrale el cambio al usuario y, con su sí, llama de "
               "nuevo con los mismos argumentos y apply=true.")


def _ts(value: Any) -> Optional[datetime]:
    """Marca de tiempo de Garmin (ms epoch o texto ISO, en GMT) a datetime con zona."""
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)) and value > 1e11:
        return datetime.fromtimestamp(value / 1000, timezone.utc)
    if isinstance(value, str) and len(value) >= 16 and value[:4].isdigit():
        try:
            dt = datetime.fromisoformat(value.replace("Z", "+00:00").split(".")[0])
        except ValueError:
            return None
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    return None


def _last_sync(*records: Any) -> Optional[datetime]:
    """La marca más reciente entre los campos de subida o sincronización de los registros."""
    best = None
    for rec in records:
        if not isinstance(rec, dict):
            continue
        for k, v in rec.items():
            if isinstance(k, str) and re.search(r"upload|sync", k, re.I):
                t = _ts(v)
                if t and (best is None or t > best):
                    best = t
    return best


def _primary_ids(*sources: Any) -> dict:
    """Ids del wearable principal y del dispositivo de entrenamiento principal, buscando las
    marcas de Garmin en sus respuestas (primaryWearableDevice, primaryActivityTracker...,
    primaryTrainingDevice o un objeto bajo la clave PrimaryTrainingDevice)."""
    out: dict[str, Any] = {"wearable": None, "training": None}

    def walk(o: Any, parent: str = "") -> None:
        if isinstance(o, dict):
            did = o.get("deviceId")
            if did is not None:
                for k, v in o.items():
                    kl = k.lower()
                    if v is True and "primary" in kl:
                        if "training" in kl and out["training"] is None:
                            out["training"] = did
                        elif ("wearable" in kl or "activitytracker" in kl) and out["wearable"] is None:
                            out["wearable"] = did
                if parent.lower() == "primarytrainingdevice" and out["training"] is None:
                    out["training"] = did
            for k, v in o.items():
                walk(v, k)
        elif isinstance(o, list):
            for x in o:
                walk(x, parent)

    for src in sources:
        walk(src)
    return out


def _dev_name(d: dict) -> Optional[str]:
    return d.get("displayName") or d.get("productDisplayName") or d.get("deviceName")


def _dev_list() -> list[dict]:
    devs = _call("get_devices") or []
    return [d for d in devs if isinstance(d, dict) and d.get("deviceId") is not None]


_WEEKDAYS = ("MONDAY", "TUESDAY", "WEDNESDAY", "THURSDAY", "FRIDAY", "SATURDAY", "SUNDAY")


def _hm(sec: Any) -> Optional[str]:
    if isinstance(sec, (int, float)) and not isinstance(sec, bool):
        sec = int(sec) % 86400
        return f"{sec // 3600:02d}:{sec % 3600 // 60:02d}"
    return None


def _sleep_windows(wins: list) -> Optional[list]:
    """Horarios por día de la semana [{day, bedtime, wake}] de userSleepWindows. Las ventanas
    que no son de un día concreto (p. ej. la diaria) se ignoran. None si el formato no se
    reconoce: entonces no se puede decir si algún día difiere del general."""
    out = []
    for w in wins:
        if not isinstance(w, dict):
            return None
        keys = _window_keys(w)
        if keys is None:
            return None
        day = str(w[keys[0]]).upper()
        if day in _WEEKDAYS:
            out.append({"day": day, "bedtime": _hm(w[keys[1]]), "wake": _hm(w[keys[2]])})
    return out


def _sleep_schedule(profile: Any) -> Optional[dict]:
    us = profile.get("userSleep") if isinstance(profile, dict) else None
    if not isinstance(us, dict):
        return None
    out: dict[str, Any] = {"bedtime": _hm(us.get("sleepTime")), "wake": _hm(us.get("wakeTime"))}
    wins = profile.get("userSleepWindows")
    if isinstance(wins, list) and wins:
        days = _sleep_windows(wins)
        if days is None:
            out["per_day"] = {"windows": len(wins), "differ_from_general": None,
                              "note": "No reconocí el formato de los horarios por día."}
        elif days:
            out["per_day"] = {"days": len(days), "differ_from_general": [
                d for d in days if (d["bedtime"], d["wake"]) != (out["bedtime"], out["wake"])]}
    return out


def _device_status() -> dict:
    out: dict[str, Any] = {"_notes": {}}

    def sub(key: str, fn):
        try:
            return fn()
        except Exception as e:  # noqa: BLE001
            out["_notes"][key] = f"{type(e).__name__}: {_scrub(e)}"
            return None

    devices = sub("devices", _dev_list) or []
    prim = sub("primary", lambda: _call("get_primary_training_device"))
    ids = _primary_ids(prim, devices)
    now = datetime.now(timezone.utc)
    rows = []
    for d in devices:
        did = d["deviceId"]
        reg = sub(f"device_{did}", lambda did=did: _call("get_user_device", did))
        t = _last_sync(d, reg)
        rows.append({
            "device_id": str(did), "name": _dev_name(d), "model": d.get("productDisplayName"),
            "firmware": d.get("softwareVersion") or d.get("currentFirmwareVersion")
            or d.get("firmwareVersion"),
            "primary_wearable": str(did) == str(ids["wearable"]),
            "primary_training": str(did) == str(ids["training"]),
            "last_sync_utc": t.isoformat(timespec="minutes") if t else None,
            "hours_since_sync": round((now - t).total_seconds() / 3600, 1) if t else None,
        })
    rows.sort(key=lambda r: (not r["primary_wearable"], not r["primary_training"], r["name"] or ""))
    lu = sub("last_used", lambda: _call("get_device_last_used"))
    lt = _last_sync(lu) if isinstance(lu, dict) else None
    out.update({
        "primary_wearable": next((r["name"] for r in rows if r["primary_wearable"]), None),
        "primary_training_device": next((r["name"] for r in rows if r["primary_training"]), None),
        "devices": rows,
        "last_synced": {"name": lu.get("lastUsedDeviceName"),
                        "at_utc": lt.isoformat(timespec="minutes") if lt else None,
                        "hours_ago": round((now - lt).total_seconds() / 3600, 1) if lt else None}
        if isinstance(lu, dict) else None,
        "sleep_schedule": _sleep_schedule(sub("sleep_schedule", lambda: _call("get_user_profile"))),
        "note": "El wearable principal da sueño, VFC, FC en reposo, pasos y estrés; el de "
                "entrenamiento, la carga y el estado de entrenamiento. Los cambios hechos aquí "
                "llegan a cada dispositivo en su próxima sincronización.",
    })
    if not out["_notes"]:
        out.pop("_notes")
    return out


@mcp.tool(
    name="garmin_device_status",
    annotations={"title": "Dispositivos y sincronización", "readOnlyHint": True,
                 "destructiveHint": False, "idempotentHint": True, "openWorldHint": True},
)
def garmin_device_status() -> dict:
    """Dispositivos de la cuenta: cuál es el wearable principal (sueño, VFC, FC en reposo,
    pasos, estrés) y cuál el de entrenamiento principal, firmware, última sincronización de
    cada uno (hora UTC y horas transcurridas) y el horario de sueño configurado. Úsalo cuando
    falten los datos de anoche, para decir qué dispositivo no ha sincronizado. Solo lectura.

    Returns:
        dict: {"primary_wearable", "primary_training_device", "devices": [{"device_id",
               "name", "model", "firmware", "primary_wearable", "primary_training",
               "last_sync_utc", "hours_since_sync"}], "last_synced", "sleep_schedule"}.
    """
    try:
        return _device_status()
    except Exception as e:  # noqa: BLE001
        return _err(e)


async def _confirmed_change(ctx: Context, message: str, binding: str, do) -> Any:
    answer = await _confirm(ctx, message, binding, title="Aplicar")
    if isinstance(answer, mcp_types.InputRequiredResult):
        return answer
    if answer == "no":
        return {"applied": False, "cancelado": True,
                "mensaje": "El usuario no confirmó en el aviso del servidor; no se cambió nada."}
    try:
        out = await anyio.to_thread.run_sync(do)
    except Exception as e:  # noqa: BLE001
        return {"applied": False, **_err(e)}
    out["confirmacion"] = "usuario" if answer == "si" else "chat"
    return out


# ---- Zonas de FC ----------------------------------------------------------- #
def _zone_entry(zones: Any, sport: str) -> Optional[dict]:
    for z in zones or []:
        if isinstance(z, dict) and str(z.get("sport", "")).upper() == sport:
            return z
    return None


def _zone_view(z: dict) -> dict:
    return {"method": z.get("trainingMethod"), "max_hr": z.get("maxHeartRateUsed"),
            "resting_hr": z.get("restingHeartRateUsed"),
            "threshold_hr": z.get("lactateThresholdHeartRateUsed"),
            "zone_floors": [z.get(k) for k in _ZONE_KEYS]}


def _num(v: Any) -> Optional[float]:
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) and v > 0 else None


def _zone_proposal(cur: dict, zone_floors: Optional[list], threshold_hr: Optional[int],
                   max_hr: Optional[int], resting_hr: Optional[int]) -> tuple[dict, str]:
    """Zonas nuevas a partir de las actuales. Con zone_floors se usan tal cual. Si no, se
    conservan los porcentajes que el usuario ya tiene y se mueve el ancla de su método: el
    umbral (por defecto el umbral vigente medido por Garmin), la FC máxima o la de reserva."""
    new = dict(cur)
    method = str(cur.get("trainingMethod") or "").upper()
    floors = [_num(cur.get(k)) for k in _ZONE_KEYS]
    if zone_floors is not None:
        basis = "zonas indicadas"
        new_floors = [int(round(float(x))) for x in zone_floors]
        for key, val in (("lactateThresholdHeartRateUsed", threshold_hr),
                         ("maxHeartRateUsed", max_hr), ("restingHeartRateUsed", resting_hr)):
            if val is not None:
                new[key] = int(val)
    elif method == "LACTATE_THRESHOLD":
        old = _num(cur.get("lactateThresholdHeartRateUsed"))
        if threshold_hr is None:
            lt = _lt_compact()
            threshold_hr = lt.get("threshold_hr_bpm")
            basis = f"umbral vigente medido por Garmin ({lt.get('measured_on') or 'sin fecha'})"
        else:
            basis = "umbral indicado"
        if not _num(threshold_hr) or not old or None in floors:
            raise ValueError("No hay umbral de lactato vigente o tus zonas no traen el umbral "
                             "usado: indica zone_floors.")
        new_floors = [int(round(f * float(threshold_hr) / old)) for f in floors]
        new["lactateThresholdHeartRateUsed"] = int(threshold_hr)
    elif method in ("HR_MAX", "HR_RESERVE"):
        old_max, old_rest = _num(cur.get("maxHeartRateUsed")), _num(cur.get("restingHeartRateUsed"))
        mx = _num(max_hr) or old_max
        rest = _num(resting_hr) or old_rest
        if max_hr is None and resting_hr is None:
            raise ValueError(f"Tus zonas van por {method}: indica max_hr"
                             + (" o resting_hr" if method == "HR_RESERVE" else "")
                             + ", o zone_floors.")
        if not old_max or None in floors or (method == "HR_RESERVE" and not (old_rest and rest)):
            raise ValueError("Tus zonas no traen la FC usada para calcularlas: indica zone_floors.")
        if method == "HR_MAX":
            new_floors = [int(round(f * mx / old_max)) for f in floors]
        else:
            new_floors = [int(round(rest + (f - old_rest) / (old_max - old_rest) * (mx - rest)))
                          for f in floors]
            new["restingHeartRateUsed"] = int(rest)
        new["maxHeartRateUsed"] = int(mx)
        basis = "FC indicada, con los mismos porcentajes"
    else:
        raise ValueError(f"Método de zonas no reconocido ({method or 'vacío'}): indica zone_floors.")
    if len(new_floors) != 5 or any(not 40 <= f <= 230 for f in new_floors) \
            or any(b <= a for a, b in zip(new_floors, new_floors[1:])):
        raise ValueError("Las zonas deben ser 5 límites inferiores crecientes entre 40 y 230 lpm.")
    top = _num(new.get("maxHeartRateUsed"))
    if top and new_floors[-1] >= top:
        raise ValueError("El inicio de Z5 tiene que quedar por debajo de la FC máxima.")
    for k, f in zip(_ZONE_KEYS, new_floors):
        new[k] = f
    return new, basis


def _zones_and_entry(sport: str) -> tuple[list, dict]:
    zones = _call("get_heart_rate_zones") or []
    zones = zones if isinstance(zones, list) else [zones]
    cur = _zone_entry(zones, sport)
    if cur is None:
        found = sorted({str(z.get("sport")) for z in zones if isinstance(z, dict)})
        raise ValueError(f"No hay zonas para {sport}. Deportes con zonas: "
                         f"{', '.join(found) or 'ninguno'}.")
    return zones, cur


@mcp.tool(
    name="garmin_set_hr_zones",
    annotations={"title": "Actualizar zonas de FC", "readOnlyHint": False,
                 "destructiveHint": True, "idempotentHint": True, "openWorldHint": True},
)
async def garmin_set_hr_zones(ctx: Context, sport: str = "RUNNING",
                              zone_floors: Optional[list[int]] = None,
                              threshold_hr: Optional[int] = None,
                              max_hr: Optional[int] = None,
                              resting_hr: Optional[int] = None,
                              apply: bool = False) -> Any:
    """Actualiza las 5 zonas de FC de un deporte en Garmin Connect (las del reloj).

    Por defecto Garmin ajusta las zonas solo cuando detecta un umbral nuevo: usa esta
    herramienta solo si el usuario pide cambiarlas o garmin_threshold_trend muestra que
    Garmin no las movió y el usuario quiere igualarlas.

    Sin argumentos: si las zonas van por umbral de lactato, las mueve al umbral VIGENTE que
    midió Garmin conservando los porcentajes del usuario (dice si ya están al día). Con
    threshold_hr, max_hr o resting_hr mueve el ancla del método actual; con zone_floors (5
    límites inferiores en lpm, Z1 a Z5) usa esos valores tal cual.

    apply=false (por defecto) solo muestra el cambio. Enséñaselo al usuario y, con su sí,
    llama de nuevo con los mismos argumentos y apply=true: el servidor le pide confirmación
    si el cliente lo permite, escribe y vuelve a leer para comprobarlo.

    Args:
        sport: RUNNING (por defecto), DEFAULT, CYCLING u otro deporte con zonas propias.
    """
    sport = (sport or "RUNNING").strip().upper()
    try:
        zones, cur = await anyio.to_thread.run_sync(_zones_and_entry, sport)
        new, basis = await anyio.to_thread.run_sync(
            _zone_proposal, cur, zone_floors, threshold_hr, max_hr, resting_hr)
    except Exception as e:  # noqa: BLE001
        return _err(e)
    before, after = _zone_view(cur), _zone_view(new)
    preview = {"sport": sport, "basis": basis, "current": before, "proposed": after}
    if before == after:
        return {**preview, "applied": False, "up_to_date": True,
                "mensaje": "Tus zonas ya coinciden con lo propuesto: no hay nada que cambiar."}
    if not apply:
        return {**preview, "applied": False, "mensaje": _APPLY_NOTE}
    fl = after["zone_floors"]
    msg = (f"¿Cambiar tus zonas de FC de {sport} en Garmin Connect?\n"
           f"Ahora: {', '.join(f'Z{i + 1} desde {f}' for i, f in enumerate(before['zone_floors']))}\n"
           f"Nuevas: {', '.join(f'Z{i + 1} desde {f}' for i, f in enumerate(fl))}")
    binding = "zones:" + sport + ":" + ",".join(map(str, fl)) + f":{after['threshold_hr']}:" \
              f"{after['max_hr']}:{after['resting_hr']}"

    def do() -> dict:
        _call("update_heart_rate_zones", [new])
        _, back = _zones_and_entry(sport)
        ok = [back.get(k) for k in _ZONE_KEYS] == fl
        return {**preview, "applied": ok, "read_back": _zone_view(back),
                "mensaje": "Zonas actualizadas; llegan al reloj en la próxima sincronización."
                if ok else "Garmin respondió pero al volver a leer las zonas no cambiaron."}

    return await _confirmed_change(ctx, msg, binding, do)


# ---- Umbral y zonas: tendencia y chequeo ------------------------------------ #
def _zones_check(threshold_hr: Any) -> dict:
    """¿Las zonas de carrera configuradas en Garmin siguen al umbral vigente? Por defecto
    Garmin las mueve solo cuando detecta un umbral nuevo; esto solo avisa si no lo hizo."""
    zones = _call("get_heart_rate_zones") or []
    zones = zones if isinstance(zones, list) else [zones]
    z = _zone_entry(zones, "RUNNING") or _zone_entry(zones, "DEFAULT")
    if z is None:
        return {"in_sync": None, "note": "Garmin no devolvió zonas de carrera."}
    method = str(z.get("trainingMethod") or "").upper()
    used = z.get("lactateThresholdHeartRateUsed")
    out = {"sport": z.get("sport"), "method": method, "threshold_hr_used": used,
           "current_threshold_hr": threshold_hr,
           "zone_floors": [z.get(k) for k in _ZONE_KEYS]}
    if method != "LACTATE_THRESHOLD":
        out.update(in_sync=None, note=f"Tus zonas van por {method or 'otro método'}: Garmin no las "
                                      "mueve con el umbral.")
    elif not isinstance(threshold_hr, (int, float)) or not isinstance(used, (int, float)):
        out.update(in_sync=None, note="Falta el umbral vigente o el usado por las zonas.")
    else:
        out["in_sync"] = abs(float(used) - float(threshold_hr)) < 1
        out["note"] = ("Las zonas ya usan tu umbral vigente." if out["in_sync"] else
                       f"Tus zonas usan {used} lpm y tu umbral vigente es {threshold_hr} lpm: "
                       "Garmin no las movió (¿detección automática del umbral apagada?). "
                       "garmin_set_hr_zones puede igualarlas si el usuario lo pide.")
    return out


def _stat_series(rows: Any) -> list[tuple[str, float]]:
    """[(fecha, valor)] de una respuesta de biometric-service/stats, sin nulos ni repetidos."""
    out: dict[str, float] = {}
    for r in rows if isinstance(rows, list) else []:
        if not isinstance(r, dict):
            continue
        d = str(r.get("from") or r.get("calendarDate") or r.get("date") or "")[:10]
        v = r.get("value")
        if len(d) == 10 and isinstance(v, (int, float)) and not isinstance(v, bool) and v > 0:
            out[d] = float(v)
    return sorted(out.items())


_LT_LOOKBACK_WEEKS = 12   # semanas extra que se piden para tener la medición previa al periodo
_LT_REFILL_DAYS = 8       # mismo valor a ≤ 8 días del punto anterior = relleno semanal, no medición


def _measurements(series: list, measured_on: Optional[str] = None,
                  current: Any = None) -> list:
    """Mediciones reales del umbral [(fecha, valor)].

    Garmin devuelve un punto por semana en la que hubo medición; algunas cuentas además
    repiten el último valor en las semanas siguientes. Un punto con el mismo valor que el
    anterior y a ≤ 8 días de él es relleno; con el mismo valor pero más separado es una
    medición nueva (Garmin volvió a detectar el mismo umbral). La fecha del umbral vigente
    (measured_on) siempre cuenta como medición."""
    out: list = []
    prev = None
    for d, v in series:
        if prev is not None and round(v) == round(prev[1]) and \
                (_date.fromisoformat(d) - _date.fromisoformat(prev[0])).days <= _LT_REFILL_DAYS:
            prev = (d, v)
            continue
        out.append((d, v))
        prev = (d, v)
    if measured_on and isinstance(current, (int, float)) and not isinstance(current, bool) \
            and (not out or measured_on > out[-1][0]):
        out.append((measured_on, float(current)))
    return out


def _in_force(points: list, day: str) -> Optional[float]:
    """Valor vigente en una fecha: el último punto en o antes de ella."""
    v = None
    for d, x in points:
        if d > day:
            break
        v = x
    return v


def _change(ms: list, days: int, end: _date) -> tuple[Optional[float], dict]:
    """Cambio del umbral en el periodo: última medición menos la vigente al empezar el periodo
    (la última antes del corte o, si no hay, la primera dentro). Sin mediciones nuevas dentro
    del periodo no hay cambio que medir: None, no 0."""
    cut = (end - timedelta(days=days)).isoformat()
    inside = [(d, v) for d, v in ms if d > cut]
    if not inside:
        return None, {"new_measurements": 0,
                      "last_measured": ms[-1][0] if ms else None,
                      "note": "Sin mediciones nuevas del umbral en el periodo."}
    before = [(d, v) for d, v in ms if d <= cut]
    base = before[-1] if before else inside[0]
    last = ms[-1]
    if base == last:
        return None, {"new_measurements": len(inside), "last_measured": last[0],
                      "note": "Una sola medición en el periodo: no hay con qué comparar."}
    return round(last[1] - base[1], 1), {
        "from": base[0], "from_value": round(base[1]),
        "from_is": "vigente al empezar el periodo" if before else "primera medición del periodo",
        "to": last[0], "to_value": round(last[1]),
        "new_measurements": len(inside) - (0 if before else 1)}


def _weekly_table(ms: list, speed: list, start: _date, end: _date) -> list:
    """Una fila por semana (lunes a domingo) desde la que contiene el inicio del periodo hasta
    la actual: umbral vigente al cierre de la semana y fecha de medición si la hubo."""
    rows = []
    monday = start - timedelta(days=start.weekday())
    while monday <= end:
        close = min(monday + timedelta(days=6), end).isoformat()
        hr = _in_force(ms, close)
        sp = _in_force(speed, close)
        measured = [d for d, _ in ms if monday.isoformat() <= d <= close]
        rows.append({"week_of": monday.isoformat(),
                     "threshold_hr": int(round(hr)) if hr is not None else None,
                     "threshold_pace_min_km": _lthr_pace(sp) if sp is not None else None,
                     "measured_on": measured[-1] if measured else None})
        monday += timedelta(days=7)
    return rows


@mcp.tool(
    name="garmin_threshold_trend",
    annotations={"title": "Tendencia del umbral y chequeo de zonas", "readOnlyHint": True,
                 "destructiveHint": False, "idempotentHint": True, "openWorldHint": True},
)
def garmin_threshold_trend(weeks: int = 12) -> dict:
    """Tendencia semanal del umbral de lactato de carrera (FC y ritmo) y chequeo de si las
    zonas de FC de Garmin siguen al umbral vigente. Para la revisión semanal y antes de
    agendar entrenamientos: los objetivos se fijan con el umbral y las zonas vigentes.
    Garmin ajusta las zonas solo; este chequeo solo avisa si no lo hizo.

    Args:
        weeks: semanas hacia atrás (4 a 52, por defecto 12).
    """
    try:
        weeks = max(4, min(52, int(weeks)))
        end = _date.fromisoformat(_d(None))
        start = end - timedelta(weeks=weeks)
        lt_now = _lt_compact()
        # Se piden semanas extra para conocer el umbral vigente al empezar el periodo.
        fetch_from = end - timedelta(weeks=min(weeks + _LT_LOOKBACK_WEEKS, 64))
        raw = _call("get_lactate_threshold", latest=False, start_date=fetch_from.isoformat(),
                    end_date=end.isoformat(), aggregation="weekly") or {}
        hr = _stat_series(raw.get("heart_rate"))
        sp = _stat_series(raw.get("speed"))
        ms = _measurements(hr, lt_now.get("measured_on"), lt_now.get("threshold_hr_bpm"))
        out = {
            "current": lt_now,
            "weekly": _weekly_table(ms, sp, start, end),
            "weekly_note": "Una fila por semana (lunes a domingo): umbral vigente al cierre de "
                           "la semana; measured_on es la fecha en que Garmin lo midió esa "
                           "semana (vacío si no hubo medición). La semana actual va en curso.",
            "change_hr_bpm": {}, "change_detail": {},
            "zones_check": None,
            "note": "Una subida de la FC de umbral o un ritmo de umbral más rápido indican mejor "
                    "forma; los objetivos de los entrenamientos se fijan con los valores "
                    "vigentes. Por defecto Garmin ajusta las zonas solo.",
        }
        for label, days in (("4_weeks", 28), ("12_weeks", 84)):
            out["change_hr_bpm"][label], out["change_detail"][label] = _change(ms, days, end)
        try:
            out["zones_check"] = _zones_check(lt_now.get("threshold_hr_bpm"))
        except Exception as e:  # noqa: BLE001
            out["_notes"] = {"zones_check": f"{type(e).__name__}: {_scrub(e)}"}
        return out
    except Exception as e:  # noqa: BLE001
        return _err(e)


# ---- Dispositivo principal -------------------------------------------------- #
def _set_primary(role: str, device_id: int) -> None:
    if role == "training":
        _call("set_primary_training_device", device_id)
    else:
        _call("client.put", "connectapi",
              f"/device-service/deviceservice/device-info/{device_id}/primary-activity-tracker")


@mcp.tool(
    name="garmin_set_primary_device",
    annotations={"title": "Cambiar dispositivo principal", "readOnlyHint": False,
                 "destructiveHint": False, "idempotentHint": True, "openWorldHint": True},
)
async def garmin_set_primary_device(device_id: str, ctx: Context, role: str = "wearable",
                                    apply: bool = False) -> Any:
    """Elige el dispositivo principal de la cuenta.

    role="wearable": wearable principal, la fuente de sueño, VFC, FC en reposo, pasos y
    estrés. role="training": dispositivo de entrenamiento principal (carga y estado de
    entrenamiento). Obtén device_id con garmin_device_status.

    apply=false (por defecto) solo muestra el cambio; con el sí del usuario, llama de nuevo
    con apply=true. Cambiar el wearable cambia de qué sensor salen la VFC y la FC en reposo:
    eso puede mover los valores frente al rango propio (ver device_change en
    garmin_hrv_analysis).
    """
    role = (role or "").strip().lower()
    if role not in ("wearable", "training"):
        return {"error": "role debe ser 'wearable' o 'training'."}
    try:
        devices = await anyio.to_thread.run_sync(_dev_list)
        prim = await anyio.to_thread.run_sync(_call, "get_primary_training_device")
    except Exception as e:  # noqa: BLE001
        return _err(e)
    target = next((d for d in devices if str(d["deviceId"]) == str(device_id).strip()), None)
    if target is None:
        return {"error": "Ese device_id no está en tu cuenta.",
                "devices": [{"device_id": str(d["deviceId"]), "name": _dev_name(d)}
                            for d in devices]}
    did = int(target["deviceId"])
    cur_id = _primary_ids(prim, devices)[role]
    cur = next((d for d in devices if str(d["deviceId"]) == str(cur_id)), {})
    label = "wearable principal" if role == "wearable" else "dispositivo de entrenamiento principal"
    preview = {"role": role, "current": _dev_name(cur) if cur else None,
               "proposed": _dev_name(target), "device_id": str(did)}
    if str(cur_id) == str(did):
        return {**preview, "applied": False, "up_to_date": True,
                "mensaje": f"{_dev_name(target)} ya es tu {label}."}
    if not apply:
        return {**preview, "applied": False, "mensaje": _APPLY_NOTE}

    def do() -> dict:
        _set_primary(role, did)
        back = _primary_ids(_call("get_primary_training_device"), _dev_list())[role]
        ok = str(back) == str(did)
        return {**preview, "applied": ok,
                "mensaje": f"{_dev_name(target)} es ahora tu {label}." if ok else
                "Garmin respondió pero al volver a leer el principal no cambió."}

    return await _confirmed_change(
        ctx, f"¿Poner {_dev_name(target)} como {label} (ahora: {preview['current'] or '—'})?",
        f"primary:{role}:{did}", do)


# ---- Horario de sueño ------------------------------------------------------- #
def _hhmm(value: str) -> int:
    m = re.fullmatch(r"\s*([01]?\d|2[0-3]):([0-5]\d)\s*", value or "")
    if not m:
        raise ValueError(f"Hora no válida: {value!r}. Usa HH:MM (24 h).")
    return int(m.group(1)) * 3600 + int(m.group(2)) * 60


_DIA = dict(zip(_WEEKDAYS, ("lunes", "martes", "miércoles", "jueves", "viernes", "sábado",
                            "domingo")))
_DAY_ALIASES = {
    **{d.lower(): (d,) for d in _WEEKDAYS}, **{v: (k,) for k, v in _DIA.items()},
    "miercoles": ("WEDNESDAY",), "sabado": ("SATURDAY",),
    "all": _WEEKDAYS, "todos": _WEEKDAYS, "todos los días": _WEEKDAYS,
    "weekdays": _WEEKDAYS[:5], "entre semana": _WEEKDAYS[:5],
    "weekend": _WEEKDAYS[5:], "fin de semana": _WEEKDAYS[5:],
}


def _parse_days(days: Optional[list]) -> tuple:
    """Días pedidos (nombres en inglés o español, 'entre semana', 'fin de semana', 'todos')
    en el orden de la semana. None o vacío = todos."""
    if not days:
        return _WEEKDAYS
    chosen: set = set()
    for d in days:
        key = str(d).strip().lower()
        if key not in _DAY_ALIASES:
            raise ValueError(f"Día no reconocido: {d!r}. Usa lunes…domingo, 'entre semana', "
                             "'fin de semana' o 'todos'.")
        chosen.update(_DAY_ALIASES[key])
    return tuple(d for d in _WEEKDAYS if d in chosen)


def _window_keys(w: dict) -> Optional[tuple]:
    """(clave del día, clave de inicio, clave de fin) de una ventana de userSleepWindows."""
    day = next((k for k, v in w.items() if isinstance(v, str)
                and ("frequency" in k.lower() or "day" in k.lower())), None)
    start = next((k for k, v in w.items() if "start" in k.lower() and _hm(v)), None)
    end = next((k for k, v in w.items() if "end" in k.lower() and _hm(v)), None)
    return (day, start, end) if day and start and end else None


def _new_windows(wins: Any, days: tuple, s: int, w: int, all_days: bool) -> Optional[list]:
    """Copia de userSleepWindows con la hora cambiada en los días pedidos (y en la ventana
    diaria si se cambian todos); las demás claves de cada ventana se conservan. None si el
    formato no se reconoce."""
    if not isinstance(wins, list) or not wins:
        return []
    out = []
    for win in wins:
        keys = _window_keys(win) if isinstance(win, dict) else None
        if keys is None:
            return None
        dk, sk, ek = keys
        day = str(win[dk]).upper()
        if day in days or (all_days and day not in _WEEKDAYS):
            win = {**win, sk: s, ek: w}
        out.append(win)
    return out


def _fmt_days(rows: list) -> str:
    return ", ".join(f"{_DIA.get(d['day'], d['day'])} {d['bedtime']}–{d['wake']}" for d in rows)


@mcp.tool(
    name="garmin_set_sleep_schedule",
    annotations={"title": "Cambiar horario de sueño", "readOnlyHint": False,
                 "destructiveHint": False, "idempotentHint": True, "openWorldHint": True},
)
async def garmin_set_sleep_schedule(bedtime: str, wake: str, ctx: Context,
                                    days: Optional[list[str]] = None,
                                    apply: bool = False) -> Any:
    """Cambia el horario de sueño de la cuenta (hora de acostarse y de despertar, HH:MM en
    24 h). Garmin lo usa para el modo sueño y como ventana para detectar el sueño.

    Si la cuenta tiene horario por día (el que se aplica cada noche), cambia los días pedidos
    en days (lunes…domingo, 'entre semana', 'fin de semana' o 'todos'; por defecto todos). El
    horario general solo cambia cuando se cambian los 7 días.

    apply=false (por defecto) solo muestra el cambio, día por día; con el sí del usuario,
    llama de nuevo con los mismos argumentos y apply=true: escribe y vuelve a leer para
    comprobar que Garmin lo guardó.
    """
    try:
        s, w = _hhmm(bedtime), _hhmm(wake)
        sel = _parse_days(days)
        profile = await anyio.to_thread.run_sync(_call, "get_user_profile")
    except Exception as e:  # noqa: BLE001
        return _err(e)
    us = profile.get("userSleep") if isinstance(profile, dict) else None
    if not isinstance(us, dict) or not all(isinstance(us.get(k), (int, float))
                                           for k in ("sleepTime", "wakeTime")):
        return {"error": "No reconocí el horario de sueño en tus ajustes de Garmin: cámbialo "
                         "en la app (Configuración > Usuario > Horario de sueño)."}
    all_days = len(sel) == len(_WEEKDAYS)
    wins = profile.get("userSleepWindows")
    current = _sleep_schedule(profile) or {}
    cur_days = _sleep_windows(wins) if isinstance(wins, list) and wins else []
    if cur_days is None:
        if not all_days:
            return {"current": current, "error": "No reconocí el formato de tus horarios por "
                    "día, así que no puedo cambiar días sueltos: hazlo en la app."}
        new_wins = None
    else:
        new_wins = _new_windows(wins, sel, s, w, all_days)

    new_us = dict(us)
    if all_days:
        new_us.update(sleepTime=s, wakeTime=w)
        for k in ("defaultSleepTime", "defaultWakeTime"):
            if k in new_us:
                new_us[k] = False
    target = {"bedtime": _hm(s), "wake": _hm(w)}
    changes = [{"day": d["day"], "from": f"{d['bedtime']}–{d['wake']}",
                "to": f"{target['bedtime']}–{target['wake']}"}
               for d in (cur_days or []) if d["day"] in sel
               and (d["bedtime"], d["wake"]) != (target["bedtime"], target["wake"])]
    general_changes = all_days and (current.get("bedtime"), current.get("wake")) != \
        (target["bedtime"], target["wake"])
    preview: dict[str, Any] = {
        "current": current,
        "proposed": {**target, "days": [d.lower() for d in sel] if cur_days else None,
                     "general": general_changes},
        "day_changes": changes,
    }
    if cur_days is None:
        preview["aviso"] = ("No pude leer tus horarios por día: esto cambia solo el general. "
                            "Revisa en la app que los días lo sigan.")
    elif not cur_days and not all_days:
        preview["aviso"] = ("Tu cuenta no tiene horario por día: se cambia el general, que vale "
                            "para todos los días.")
        new_us.update(sleepTime=s, wakeTime=w)
        general_changes = (current.get("bedtime"), current.get("wake")) != \
            (target["bedtime"], target["wake"])
        preview["proposed"]["general"] = general_changes
    if not changes and not general_changes:
        return {**preview, "applied": False, "up_to_date": True,
                "mensaje": "Ese ya es tu horario de sueño para esos días."}
    if not apply:
        return {**preview, "applied": False, "mensaje": _APPLY_NOTE}

    def do() -> dict:
        payload: dict[str, Any] = {"userSleep": new_us}
        if new_wins:
            payload["userSleepWindows"] = new_wins
        _call("update_user_settings", payload)
        back_profile = _call("get_user_profile")
        back = _sleep_schedule(back_profile) or {}
        back_days = _sleep_windows(back_profile.get("userSleepWindows") or []) \
            if isinstance(back_profile, dict) else None
        missed = [d for d in (back_days or []) if d["day"] in {c["day"] for c in changes}
                  and (d["bedtime"], d["wake"]) != (target["bedtime"], target["wake"])]
        gen_ok = not general_changes or \
            (back.get("bedtime"), back.get("wake")) == (target["bedtime"], target["wake"])
        ok = gen_ok and not missed and (back_days is not None or not changes)
        if ok:
            msg = "Horario de sueño actualizado y comprobado al volver a leerlo."
        elif missed:
            msg = ("Garmin respondió pero estos días no cambiaron al volver a leerlos: "
                   + _fmt_days(missed) + ". Cámbialos en la app.")
        else:
            msg = "Garmin respondió pero al volver a leer el horario no cambió."
        return {**preview, "applied": ok, "read_back": back, "mensaje": msg}

    what = ("todos los días" if all_days else ", ".join(_DIA[d] for d in sel))
    return await _confirmed_change(
        ctx, f"¿Cambiar tu horario de sueño en Garmin a {target['bedtime']}–{target['wake']} "
             f"({what})?",
        f"sleep:{s}:{w}:{','.join(sel)}", do)


# --------------------------------------------------------------------------- #
# Herramientas — equipo, récords, tendencias y Body Battery
# --------------------------------------------------------------------------- #

# Récords de carrera: typeId -> etiqueta (documentado en garminconnect.get_personal_record)
_RUN_PR = {1: "1 km", 2: "1 milla", 3: "5 km", 4: "10 km", 5: "Media maratón",
           6: "Maratón", 7: "Carrera más larga"}


# --------------------------------------------------------------------------- #
# Utilidades de fechas y formato para tendencias y récords
# --------------------------------------------------------------------------- #
def _iso(value: str) -> _date:
    return datetime.fromisoformat(value).date()


def _pace_from(seconds: Optional[float], meters: float) -> Optional[str]:
    if not seconds or not meters:
        return None
    p = seconds / (meters / 1000.0)
    return f"{int(p // 60)}:{int(round(p % 60)):02d}/km"


def _h(sec: Optional[float]) -> Optional[float]:
    return round(sec / 3600.0, 1) if sec else None


def _range(start_date: str, end_date: Optional[str], today: str, max_days: int):
    d0 = _iso(start_date)
    d1 = _iso(end_date) if end_date else _iso(today)
    if d1 < d0:
        raise ValueError("end_date no puede ser anterior a start_date.")
    if (d1 - d0).days + 1 > max_days:
        raise ValueError(f"Rango demasiado amplio para esta métrica (máx. {max_days} días).")
    return d0, d1


def _days(d0: _date, d1: _date):
    cur = d0
    while cur <= d1:
        yield cur.isoformat()
        cur += timedelta(days=1)


# --------------------------------------------------------------------------- #
# Extractores por día (mismos campos que ya usa el servidor)
# --------------------------------------------------------------------------- #
def _day_hrv(call, iso):
    h = call("get_hrv_data", iso) or {}
    s = h.get("hrvSummary") or {}
    b = s.get("baseline") or {}
    return {"last_night_avg": s.get("lastNightAvg"), "weekly_avg": s.get("weeklyAvg"),
            "status": s.get("status"),
            "balanced_low": b.get("balancedLow"), "balanced_upper": b.get("balancedUpper")}


def _day_sleep(call, iso):
    data = call("get_sleep_data", iso) or {}
    s = data.get("dailySleepDTO") or {}
    overall = (s.get("sleepScores") or {}).get("overall") or {}
    return {"score": overall.get("value"), "total_h": _h(s.get("sleepTimeSeconds")),
            "deep_h": _h(s.get("deepSleepSeconds")), "rem_h": _h(s.get("remSleepSeconds")),
            "awake_h": _h(s.get("awakeSleepSeconds")),
            "avg_overnight_hrv": data.get("avgOvernightHrv"),
            "resting_hr": data.get("restingHeartRate"),
            "bed_local": _local_ms_iso(s.get("sleepStartTimestampLocal")),
            "wake_local": _local_ms_iso(s.get("sleepEndTimestampLocal"))}


def _day_rhr(call, iso):
    r = call("get_rhr_day", iso) or {}
    m = (((r.get("allMetrics") or {}).get("metricsMap") or {})
         .get("WELLNESS_RESTING_HEART_RATE") or [])
    return {"resting_hr": m[0].get("value") if m else r.get("restingHeartRate")}


def _day_stress(call, iso):
    s = call("get_stress_data", iso) or {}
    p = _stress_pcts(s)
    return {"avg": s.get("avgStressLevel"), "max": s.get("maxStressLevel"),
            "rest_pct": p["rest_pct"], "high_pct": p["high_pct"]}


def _day_vo2(call, iso):
    m = call("get_max_metrics", iso)
    rec = m[0] if isinstance(m, list) and m else m
    g = (rec or {}).get("generic") or {} if isinstance(rec, dict) else {}
    return {"vo2max_running": g.get("vo2MaxPreciseValue") or g.get("vo2MaxValue")}


def _day_spo2(call, iso):
    s = call("get_spo2_data", iso) or {}
    return {"avg": s.get("averageSpO2"), "lowest": s.get("lowestSpO2")}


def _day_resp(call, iso):
    r = call("get_respiration_data", iso) or {}
    return {"avg_waking": r.get("avgWakingRespirationValue"),
            "avg_sleep": r.get("avgSleepRespirationValue")}


# ---------------------------------------------------------------- rangos largos
# Garmin limita muchas consultas por rango (~28-31 días). Los rangos largos se parten en
# tramos de 31 días y se unen. Si la métrica tiene endpoint de rango se usa (1 llamada por
# tramo); si no, o si el tramo vuelve vacío o ilegible, se pide día a día con 4 hilos.
CHUNK_DAYS = 31
TREND_MAX_DAYS = 1096       # métricas con endpoint de rango (3 años)
READINESS_MAX_DAYS = 366
MONTHLY_AUTO_DAYS = 400     # resolución 'auto': mensual por encima de esto
TREND_PER_DAY_MAX = 186     # métricas sin endpoint de rango (1 llamada por día)
WEEKLY_AUTO_DAYS = 62       # resolución 'auto': semanal por encima de esto


def _chunks(d0: _date, d1: _date, size: int = CHUNK_DAYS):
    cur = d0
    while cur <= d1:
        end = min(cur + timedelta(days=size - 1), d1)
        yield cur, end
        cur = end + timedelta(days=1)


def _chunks_back(d0: _date, d1: _date, size: int):
    """Tramos contados hacia atrás desde d1 (para métricas que Garmin agrupa en semanas
    ancladas a la fecha final: con tramos múltiplos de 7 las semanas no se solapan)."""
    out = []
    end = d1
    while end >= d0:
        start = max(d0, end - timedelta(days=size - 1))
        out.append((start, end))
        end = start - timedelta(days=1)
    return list(reversed(out))


def _rows_by_date(obj: Any, skip_parents: tuple = ("cycling",)) -> dict[str, dict]:
    """Filas con calendarDate en cualquier anidación (fusiona las del mismo día)."""
    rows: dict[str, dict] = {}

    def visit(o, parent=None, depth=0):
        if depth > 6:
            return
        if isinstance(o, dict):
            cd = o.get("calendarDate")
            if parent not in skip_parents and isinstance(cd, str) and len(cd) >= 10:
                rows.setdefault(cd[:10], {}).update(o)
            for k, v in o.items():
                if parent in skip_parents:
                    continue
                visit(v, k, depth + 1)
        elif isinstance(o, list):
            for v in o:
                visit(v, parent, depth + 1)

    visit(obj)
    return rows


def _rfirst(row: dict, *keys: str) -> Any:
    """Primer valor no nulo entre varias claves posibles (también anidadas)."""
    want = {k.lower() for k in keys}
    stack = [row]
    while stack:
        o = stack.pop(0)
        if isinstance(o, dict):
            for k, v in o.items():
                if k.lower() in want and v is not None:
                    return v
            stack.extend(v for v in o.values() if isinstance(v, (dict, list)))
        elif isinstance(o, list):
            stack.extend(o)
    return None


def _secs_h(v: Any) -> Optional[float]:
    return _h(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else None


def _r_hrv(row):
    b = row.get("baseline") or {}
    return {"last_night_avg": row.get("lastNightAvg"), "weekly_avg": row.get("weeklyAvg"),
            "status": row.get("status"),
            "balanced_low": b.get("balancedLow"), "balanced_upper": b.get("balancedUpper")}


def _r_rhr(row):
    return {"resting_hr": _rfirst(row, "value", "restingHeartRate", "restingHR")}


def _r_sleep(row):
    score = _rfirst(row, "overallSleepScore", "sleepScore", "sleepScoreValue")
    if isinstance(score, dict):
        score = score.get("value")
    return {"score": score,
            "total_h": _secs_h(_rfirst(row, "totalSleepTimeInSeconds", "sleepTimeSeconds",
                                       "totalSleepSeconds", "sleepTimeInSeconds")),
            "deep_h": _secs_h(_rfirst(row, "deepSleepSeconds", "deepTime",
                                      "deepSleepTimeInSeconds")),
            "rem_h": _secs_h(_rfirst(row, "remSleepSeconds", "remTime",
                                     "remSleepTimeInSeconds")),
            "awake_h": _secs_h(_rfirst(row, "awakeSleepSeconds", "awakeTime",
                                       "awakeTimeInSeconds")),
            "avg_overnight_hrv": _rfirst(row, "avgOvernightHrv", "overnightHrv"),
            "resting_hr": _rfirst(row, "restingHeartRate", "restingHR"),
            "bed_local": _local_ms_iso(_rfirst(row, "localSleepStartTimeInMillis",
                                               "sleepStartTimestampLocal")),
            "wake_local": _local_ms_iso(_rfirst(row, "localSleepEndTimeInMillis",
                                                "sleepEndTimestampLocal"))}


def _r_stress(row):
    return {"avg": _rfirst(row, "overallStressLevel", "avgStressLevel",
                           "averageStressLevel"),
            "max": _rfirst(row, "maxStressLevel"),
            "rest_pct": _rfirst(row, "restStressPercentage"),
            "high_pct": _rfirst(row, "highStressPercentage")}


def _r_resp(row):
    return {"avg_waking": _rfirst(row, "avgWakingRespirationValue", "wakingAvgRespiration",
                                  "avgWakingRespiration", "avgWaking"),
            "avg_sleep": _rfirst(row, "avgSleepRespirationValue", "sleepAvgRespiration",
                                 "avgSleepRespiration", "avgSleep")}


def _r_vo2(row):
    return {"vo2max_running": _rfirst(row, "vo2MaxPreciseValue", "vo2MaxValue")}


def _plausible(metric: str, recs: dict[str, dict]) -> bool:
    """Descarta un tramo leído por rango si los valores no tienen sentido (claves
    distintas a las esperadas): entonces se repite día a día."""
    vals = [r for r in recs.values() if not _all_null(r)]
    if not vals:
        return False
    if metric == "sleep":
        tot = [r["total_h"] for r in vals if isinstance(r.get("total_h"), (int, float))]
        return bool(tot) and all(0.5 <= t <= 16 for t in tot)
    key = _SUMMARY_KEY.get(metric)
    nums = [r.get(key) for r in vals if isinstance(r.get(key), (int, float))]
    return bool(nums)


_RANGE_SRC = {"hrv": ("get_hrv_data_range", _r_hrv),
              "resting_hr": ("get_rhr_daily", _r_rhr),
              "sleep": ("get_sleep_daily", _r_sleep),
              "stress": ("get_daily_stress_stats", _r_stress),
              "respiration": ("get_daily_respiration_stats", _r_resp),
              "vo2max": ("get_max_metrics_range", _r_vo2)}


def _per_day(fn, isos: list[str]) -> dict[str, dict]:
    from concurrent.futures import ThreadPoolExecutor

    def one(iso):
        try:
            return iso, fn(_call, iso)
        except Exception:  # noqa: BLE001 — día sin dato
            return iso, None

    with ThreadPoolExecutor(max_workers=4) as pool:
        # Con el contexto de la llamada, para que el registro cuente también estas consultas.
        futs = [pool.submit(contextvars.copy_context().run, one, iso) for iso in isos]
        return {iso: rec for iso, rec in (f.result() for f in futs)
                if rec and not _all_null(rec)}


def _daily_series(metric: str, d0: _date, d1: _date, force_per_day: bool = False):
    """{fecha: registro} de una métrica diaria en tramos de 31 días + fuentes usadas."""
    recs: dict[str, dict] = {}
    used: dict[str, int] = {"range": 0, "per_day": 0}
    for c0, c1 in _chunks(d0, d1):
        isos = list(_days(c0, c1))
        got: dict[str, dict] = {}
        src = None if force_per_day else _RANGE_SRC.get(metric)
        if src:
            method, extract = src
            try:
                raw = _call(method, c0.isoformat(), c1.isoformat())
                rows = _rows_by_date(raw)
                got = {d: extract(r) for d, r in rows.items() if d in isos}
                got = {d: r for d, r in got.items() if not _all_null(r)}
                if not _plausible(metric, got):
                    got = {}
            except Exception:  # noqa: BLE001 — método ausente o error: día a día
                got = {}
        if got:
            used["range"] += 1
            if metric == "sleep":
                _fill_sleep_times(got)
        else:
            got = _per_day(_DAILY[metric], isos)
            used["per_day"] += 1
        recs.update(got)
    return recs, used


def _fill_sleep_times(got: dict[str, dict]) -> None:
    """Si el resumen por rango no trae la hora de dormir y despertar, la toma noche a
    noche del detalle de sueño (solo esas dos horas; el resto queda como vino)."""
    need = [d for d, r in got.items() if r.get("total_h") and not r.get("bed_local")]
    if not need or len(need) < len(got) / 2:
        return
    extra = _per_day(_day_sleep, need)
    for d, r in extra.items():
        got[d]["bed_local"] = r.get("bed_local")
        got[d]["wake_local"] = r.get("wake_local")


def _res_mode(resolution: Optional[str], n_days: int) -> str:
    res = (resolution or "auto").strip().lower()
    if res in ("daily", "weekly", "monthly"):
        return res
    return ("daily" if n_days <= WEEKLY_AUTO_DAYS else
            "weekly" if n_days <= MONTHLY_AUTO_DAYS else "monthly")


def _weekly(days: list[dict], monthly: bool = False) -> list[dict]:
    """Promedio por semana (lunes a domingo) o por mes de los campos numéricos."""
    weeks: dict[str, list[dict]] = {}
    for d in days:
        dt = _iso(d["date"])
        key = dt.isoformat()[:7] if monthly else \
            (dt - timedelta(days=dt.weekday())).isoformat()
        weeks.setdefault(key, []).append(d)
    out = []
    for wk in sorted(weeks):
        rows = weeks[wk]
        rec: dict[str, Any] = {"month" if monthly else "week_start": wk,
                               "n_days": len(rows)}
        keys = {k for r in rows for k in r if k != "date"}
        for k in sorted(keys):
            nums = [r[k] for r in rows if isinstance(r.get(k), (int, float))
                    and not isinstance(r.get(k), bool)]
            if nums:
                rec[k] = round(sum(nums) / len(nums), 2)
            else:
                txt = [r[k] for r in rows if isinstance(r.get(k), str)]
                if txt:
                    rec[k] = txt[-1]            # p. ej. estado de HRV al final de la semana
        out.append(rec)
    return out


def _day_skin(call, iso):
    s = _skin_from_sleep(call("get_sleep_data", iso))
    return {"deviation_c": s["deviation_c"], "calibration_days": s["calibration_days"]}


_DAILY = {"hrv": _day_hrv, "sleep": _day_sleep, "resting_hr": _day_rhr,
          "stress": _day_stress, "vo2max": _day_vo2, "spo2": _day_spo2,
          "respiration": _day_resp, "skin_temp": _day_skin}
_RANGED = ("body_battery", "intensity_minutes", "hill_score", "endurance_score")
METRICS = tuple(_DAILY) + _RANGED


def _all_null(d: dict) -> bool:
    return all(v is None for v in d.values())


def _summary(days: list[dict], key: str) -> Optional[dict]:
    vals = [d[key] for d in days if isinstance(d.get(key), (int, float))]
    if not vals:
        return None
    return {"field": key, "n": len(vals), "mean": round(sum(vals) / len(vals), 1),
            "min": min(vals), "max": max(vals), "first": vals[0], "last": vals[-1]}


_SUMMARY_KEY = {"hrv": "last_night_avg", "sleep": "score", "resting_hr": "resting_hr",
                "stress": "avg", "vo2max": "vo2max_running", "spo2": "avg",
                "respiration": "avg_sleep", "body_battery": "max",
                "skin_temp": "deviation_c"}


_PK_CACHE: dict[str, Any] = {}


def _profile_pk() -> str:
    """userProfilePk (número de perfil) que exigen los endpoints de equipo."""
    if "pk" not in _PK_CACHE:
        pk = getattr(_get_client(), "profile_id", None)
        if not pk:
            pk = (_call("get_device_last_used") or {}).get("userProfileNumber")
        if not pk:
            raise RuntimeError("No se pudo obtener el número de perfil de Garmin.")
        _PK_CACHE["pk"] = str(pk)
    return _PK_CACHE["pk"]

_RO = {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True,
      "openWorldHint": True}

# ------------------------------------------------------------------ equipo
@mcp.tool(name="garmin_get_gear", annotations={"title": "Equipo y kilometraje", **_RO})
def garmin_get_gear(include_retired: bool = False, activity_id: Optional[str] = None) -> dict:
    """Equipo registrado en Garmin Connect (zapatillas, etc.) con kilómetros acumulados,
    número de actividades, límite de retiro configurado y % consumido.

    Args:
        include_retired: Incluir equipo retirado. Por defecto solo el activo.
        activity_id: Si se da, devuelve solo el equipo asociado a esa actividad.

    Returns:
        dict: {"count", "gear": [{gear_uuid, name, type, status, km, activities,
               max_km, pct_used, default_for}]} o {"activity_id", "gear": [...]}.
    """
    try:
        if activity_id:
            g = _call("get_activity_gear", activity_id) or []
            items = g if isinstance(g, list) else [g]
            return {"activity_id": str(activity_id),
                    "gear": [{"gear_uuid": x.get("uuid"),
                              "name": x.get("displayName") or x.get("customMakeModel"),
                              "type": x.get("gearTypeName")} for x in items if x]}
        pk = _profile_pk()
        raw = _call("get_gear", pk) or []
        items = raw if isinstance(raw, list) else raw.get("gearList", [])
        defaults: dict[str, list] = {}
        try:
            dl = _call("get_gear_defaults", pk) or []
            for d in dl if isinstance(dl, list) else []:
                if d.get("defaultGear") and d.get("uuid"):
                    defaults.setdefault(d["uuid"], []).append(
                        d.get("activityTypePk") or d.get("activityTypeName"))
        except Exception:  # noqa: BLE001 — los defaults son opcionales
            pass
        out = []
        for x in items:
            status = (x.get("gearStatusName") or "").lower()
            if status == "retired" and not include_retired:
                continue
            uuid = x.get("uuid")
            stats = {}
            try:
                stats = _call("get_gear_stats", uuid) or {}
            except Exception:  # noqa: BLE001
                pass
            km = round((stats.get("totalDistance") or 0) / 1000.0, 1)
            max_km = round(x["maximumMeters"] / 1000.0) if x.get("maximumMeters") else None
            out.append({
                "gear_uuid": uuid,
                "name": x.get("displayName") or x.get("customMakeModel")
                        or f"{x.get('gearMakeName', '')} {x.get('gearModelName', '')}".strip(),
                "type": x.get("gearTypeName"),
                "status": x.get("gearStatusName"),
                "since": x.get("dateBegin"),
                "km": km,
                "activities": stats.get("totalActivities"),
                "max_km": max_km,
                "pct_used": round(100 * km / max_km) if max_km else None,
                "default_for": defaults.get(uuid),
            })
        out.sort(key=lambda g: g["km"] or 0, reverse=True)
        return {"count": len(out), "gear": out}
    except Exception as e:  # noqa: BLE001
        return _err(e)

@mcp.tool(name="garmin_set_activity_gear",
          annotations={"title": "Asociar/quitar equipo de una actividad", "readOnlyHint": False,
                       "destructiveHint": False, "idempotentHint": True, "openWorldHint": True})
def garmin_set_activity_gear(activity_id: str, gear_uuid: str, action: str = "add") -> dict:
    """Asocia (action='add') o quita (action='remove') un equipo de una actividad, p. ej.
    para corregir qué zapatilla se usó y que el kilometraje quede bien.
    Obtén gear_uuid con garmin_get_gear. Confirma con el usuario antes de llamar.

    Args:
        activity_id: ID de la actividad.
        gear_uuid: UUID del equipo.
        action: 'add' o 'remove'.
    """
    try:
        act = action.strip().lower()
        if act not in ("add", "remove"):
            return {"error": "action debe ser 'add' o 'remove'."}
        method = "add_gear_to_activity" if act == "add" else "remove_gear_from_activity"
        _call(method, gear_uuid, activity_id)
        return {"ok": True, "action": act, "activity_id": str(activity_id),
                "gear_uuid": gear_uuid}
    except Exception as e:  # noqa: BLE001
        return _err(e)

# ------------------------------------------------------------------ récords
@mcp.tool(name="garmin_get_personal_records",
          annotations={"title": "Récords personales", **_RO})
def garmin_get_personal_records(activity_type: str = "running") -> dict:
    """Récords personales. Para carrera: 1 km, milla, 5 km, 10 km, media maratón,
    maratón (tiempo y ritmo) y carrera más larga (distancia), con fecha y activity_id.

    Args:
        activity_type: 'running' (por defecto), 'cycling', 'swimming' o 'all'.
    """
    try:
        raw = _call("get_personal_record") or []
        items = raw if isinstance(raw, list) else raw.get("personalRecords", [])
        want = activity_type.strip().lower()
        out = []
        for r in items:
            atype = (r.get("activityType") or "").lower()
            if want != "all" and want not in atype:
                continue
            tid = r.get("typeId")
            val = r.get("value")
            when = (r.get("actStartDateTimeInGMTFormatted")
                    or r.get("prStartTimeGmtFormatted") or "")[:10] or None
            rec = {"activity_type": atype, "type_id": tid, "date": when,
                   "activity_id": r.get("activityId"), "activity_name": r.get("activityName")}
            if "running" in atype and tid in _RUN_PR:
                rec["record"] = _RUN_PR[tid]
                if tid == 7:
                    rec["distance_km"] = round(val / 1000.0, 2) if val else None
                else:
                    meters = {1: 1000, 2: 1609.344, 3: 5000, 4: 10000,
                              5: 21097.5, 6: 42195}[tid]
                    rec["time"] = _hms(val)
                    rec["pace"] = _pace_from(val, meters)
            else:
                rec["value"] = val  # tipos no documentados: valor crudo de Garmin
            out.append(rec)
        out.sort(key=lambda x: (x["activity_type"], x["type_id"] or 0))
        return {"count": len(out), "records": out}
    except Exception as e:  # noqa: BLE001
        return _err(e)

# ------------------------------------------------------------------ tendencias
@_bg_tool(name="garmin_get_trend", annotations={"title": "Tendencia de una métrica", **_RO})
def garmin_get_trend(metric: str, start_date: str, end_date: Optional[str] = None,
                     resolution: str = "auto") -> dict:
    """Serie de UNA métrica en un rango, con resumen (media, mín, máx, primero,
    último). Sirve para ver trayectorias: HRV de semanas o meses, FC en reposo, sueño,
    estrés, VO2max, aclimatación (SpO2/respiración), temperatura de la piel, etc.
    Los rangos largos se parten solos en tramos de 31 días y se unen.

    Args:
        metric: hrv | sleep | resting_hr | stress | vo2max | spo2 | respiration |
                skin_temp | body_battery | intensity_minutes | hill_score |
                endurance_score.
        start_date: Fecha inicial ISO 'YYYY-MM-DD'.
        end_date: Fecha final ISO 'YYYY-MM-DD'. Por defecto hoy.
        resolution: 'auto' (diaria hasta 62 días, semanal hasta 400, mensual por
            encima), 'daily', 'weekly' (promedio lunes-domingo) o 'monthly'.
            intensity_minutes y endurance_score siempre son semanales.

    Límites: hasta 3 años (1096 días), en tramos (Body Battery de 28 días, Garmin
    rechaza más). spo2 y skin_temp no tienen consulta por rango en Garmin (1 llamada
    por día) → hasta 186 días. Añadir ':per_day' a la métrica fuerza la consulta día a
    día (diagnóstico).
    """
    m = (metric or "").strip().lower()
    force_per_day = m.endswith(":per_day")
    m = m.split(":")[0]
    if m not in METRICS:
        return {"error": f"Métrica '{metric}' no soportada. Opciones: {', '.join(METRICS)}."}
    try:
        if m in _DAILY:
            per_day_only = force_per_day or m not in _RANGE_SRC
            d0, d1 = _range(start_date, end_date, _today(),
                            TREND_PER_DAY_MAX if per_day_only else TREND_MAX_DAYS)
            recs, used = _daily_series(m, d0, d1, force_per_day)
            all_days = list(_days(d0, d1))
            days = [{"date": d, **recs[d]} for d in all_days if d in recs]
            missing = [d for d in all_days if d not in recs]
            mode = _res_mode(resolution, len(all_days))
            out = {"metric": m, "start": d0.isoformat(), "end": d1.isoformat(),
                   "count": len(days), "resolution": mode,
                   "chunks": used["range"] + used["per_day"],
                   "source": ("rango" if not used["per_day"] else
                              "día a día" if not used["range"] else "mixta")}
            if mode == "daily":
                out["days"] = days
            else:
                out["weeks" if mode == "weekly" else "months"] = _weekly(
                    days, monthly=mode == "monthly")
            if missing:
                out["missing_days_count"] = len(missing)
                if len(missing) <= 31:
                    out["missing_days"] = missing
            s = _summary(days, _SUMMARY_KEY[m])
            if s:
                out["summary"] = s
            return out

        d0, d1 = _range(start_date, end_date, _today(), TREND_MAX_DAYS)
        a, b = d0.isoformat(), d1.isoformat()
        mode = _res_mode(resolution, (d1 - d0).days + 1)
        n_chunks = 0

        def _pack(days: list[dict], key: str, extra: Optional[dict] = None) -> dict:
            out = {"metric": m, "start": a, "end": b, "count": len(days),
                   "resolution": mode, "chunks": n_chunks}
            if mode == "daily":
                out["days"] = days
            else:
                out["weeks" if mode == "weekly" else "months"] = _weekly(
                    days, monthly=mode == "monthly")
            s = _summary(days, key)
            if s:
                out["summary"] = s
            if extra:
                out.update(extra)
            return out

        if m == "body_battery":            # Garmin: "requested date range is too big"
            by_day: dict[str, dict] = {}
            for c0, c1 in _chunks(d0, d1, 28):
                n_chunks += 1
                raw = _call("get_body_battery", c0.isoformat(), c1.isoformat()) or []
                for d in raw if isinstance(raw, list) else []:
                    iso = (d.get("date") or d.get("calendarDate") or "")[:10]
                    arr = d.get("bodyBatteryValuesArray") or []
                    vals = [p[1] for p in arr if isinstance(p, list) and len(p) > 1
                            and p[1] is not None]
                    if iso and (vals or d.get("charged") is not None):
                        by_day[iso] = {"charged": d.get("charged"),
                                       "drained": d.get("drained"),
                                       "max": max(vals) if vals else None,
                                       "min": min(vals) if vals else None}
            return _pack([{"date": k, **by_day[k]} for k in sorted(by_day)], "max")

        if m == "intensity_minutes":       # semanal por naturaleza
            by_week: dict[str, dict] = {}
            for c0, c1 in _chunks(d0, d1, 84):
                n_chunks += 1
                for w in _call("get_weekly_intensity_minutes", c0.isoformat(),
                               c1.isoformat()) or []:
                    wk = (w.get("calendarDate") or "")[:10]
                    if wk:
                        mod, vig = w.get("moderateValue") or 0, w.get("vigorousValue") or 0
                        by_week[wk] = {"week_start": wk, "moderate": mod, "vigorous": vig,
                                       "total_equiv": mod + 2 * vig,
                                       "goal": w.get("weeklyGoal")}
            weeks = [by_week[k] for k in sorted(by_week)]
            out = {"metric": m, "start": a, "end": b, "count": len(weeks),
                   "resolution": "weekly", "chunks": n_chunks, "weeks": weeks,
                   "note": "total_equiv = moderados + 2×vigorosos (criterio de Garmin)"}
            s = _summary(weeks, "total_equiv")
            if s:
                out["summary"] = s
            return out

        if m == "hill_score":
            by_day = {}
            for c0, c1 in _chunks(d0, d1, 91):
                n_chunks += 1
                raw = _call("get_hill_score", c0.isoformat(), c1.isoformat())
                rows = (raw.get("hillScoreDTOList") if isinstance(raw, dict) else None) or []
                for r in rows:
                    iso = (r.get("calendarDate") or "")[:10]
                    if iso and r.get("overallScore") is not None:
                        by_day[iso] = {"overall": r.get("overallScore"),
                                       "strength": r.get("strengthScore"),
                                       "endurance": r.get("enduranceScore")}
            return _pack([{"date": k, **by_day[k]} for k in sorted(by_day)], "overall")

        # endurance_score: Garmin lo agrupa por semanas; se une por tramos de 91 días.
        by_week = {}
        current = None
        for c0, c1 in _chunks_back(d0, d1, 91):
            n_chunks += 1
            raw = _call("get_endurance_score", c0.isoformat(), c1.isoformat()) or {}
            if not isinstance(raw, dict):
                continue
            for wk, g in (raw.get("groupMap") or {}).items():
                if isinstance(g, dict) and g.get("groupAverage") is not None:
                    by_week[wk[:10]] = {"week_start": wk[:10], "avg": g.get("groupAverage"),
                                        "max": g.get("groupMax")}
            current = raw.get("enduranceScoreDTO") or current
        weeks = [by_week[k] for k in sorted(by_week)]
        out = {"metric": m, "start": a, "end": b, "count": len(weeks),
               "resolution": "weekly", "chunks": n_chunks, "weeks": weeks}
        s = _summary(weeks, "avg")
        if s:
            out["summary"] = s
        if isinstance(current, dict) and current.get("overallScore") is not None:
            out["current"] = _endurance_level(current)
        return out
    except Exception as e:  # noqa: BLE001
        return _err(e)

# ------------------------------------------------------------------ Body Battery
@mcp.tool(name="garmin_get_body_battery_events",
          annotations={"title": "Eventos de Body Battery", **_RO})
def garmin_get_body_battery_events(date: Optional[str] = None) -> dict:
    """Qué cargó y qué drenó el Body Battery en un día: sueño, actividades, siestas y
    periodos detectados, con el impacto de cada uno y la hora de inicio.

    Args:
        date: Fecha ISO 'YYYY-MM-DD'. Por defecto hoy.
    """
    try:
        cdate = _iso(date).isoformat() if date else _today()
        raw = _call("get_body_battery_events", cdate) or []
        events = []
        for item in raw if isinstance(raw, list) else []:
            ev = item.get("event") or item
            dur = ev.get("durationInMilliseconds")
            events.append({
                "type": ev.get("eventType"),
                "start_gmt": ev.get("eventStartTimeGmt"),
                "tz_offset_ms": ev.get("timezoneOffset"),
                "duration_min": round(dur / 60000) if dur else None,
                "impact": ev.get("bodyBatteryImpact"),
                "feedback": ev.get("shortFeedback") or ev.get("feedbackType"),
            })
        return {"date": cdate, "count": len(events), "events": events}
    except Exception as e:  # noqa: BLE001
        return _err(e)


# --------------------------------------------------------------------------- #
# Herramientas — calendario (ver, agendar, desagendar)
# --------------------------------------------------------------------------- #
MAX_CAL_DAYS = 62


def _months(d0: _date, d1: _date):
    y, m = d0.year, d0.month
    while (y, m) <= (d1.year, d1.month):
        yield y, m
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)


@mcp.tool(name="garmin_get_calendar",
          annotations={"title": "Calendario de entrenamientos", "readOnlyHint": True,
                       "destructiveHint": False, "idempotentHint": True,
                       "openWorldHint": True})
def garmin_get_calendar(start_date: Optional[str] = None, end_date: Optional[str] = None,
                        include_activities: bool = True) -> dict:
    """Entrenamientos agendados en el calendario de Garmin (lo que el reloj propondrá
    cada día) y, opcionalmente, las actividades realizadas, para comparar plan vs.
    hecho. Cada entrenamiento trae workout_id (la plantilla) y scheduled_id (la cita
    en el calendario, necesaria para garmin_unschedule_workout).

    Args:
        start_date: Fecha inicial ISO. Por defecto hoy.
        end_date: Fecha final ISO. Por defecto start_date + 13 días. Máx. 62 días.
        include_activities: Incluir actividades realizadas en el rango.
    """
    try:
        d0 = _iso(start_date) if start_date else _iso(_today())
        d1 = _iso(end_date) if end_date else d0 + timedelta(days=13)
        if d1 < d0:
            return {"error": "end_date no puede ser anterior a start_date."}
        if (d1 - d0).days + 1 > MAX_CAL_DAYS:
            return {"error": f"Rango demasiado amplio (máx. {MAX_CAL_DAYS} días)."}
        a, b = d0.isoformat(), d1.isoformat()
        planned, done = [], []
        for y, m in _months(d0, d1):
            data = _call("get_scheduled_workouts", y, m) or {}
            for it in data.get("calendarItems") or []:
                dt = (it.get("date") or "")[:10]
                if not (a <= dt <= b):
                    continue
                kind = it.get("itemType")
                if kind == "workout":
                    planned.append({"date": dt, "title": it.get("title"),
                                    "workout_id": it.get("workoutId"),
                                    "scheduled_id": it.get("id"),
                                    "sport": it.get("sportTypeKey")})
                elif kind == "activity" and include_activities:
                    dur = it.get("duration")
                    dist = it.get("distance")
                    # calendar-service usa ms y cm (verificado 24-sep-2026 con una
                    # actividad real: 3.005.280 ms = 50,1 min; 723.620 cm = 7,24 km).
                    done.append({"date": dt, "title": it.get("title"),
                                 "activity_id": it.get("id"),
                                 "duration_min": round(dur / 60000.0, 1) if dur else None,
                                 "distance_km": round(dist / 100000.0, 2) if dist else None})
        # La vista mensual de Garmin incluye días de los meses vecinos: deduplicar.
        planned = list({(x["scheduled_id"], x["date"]): x for x in planned}.values())
        done = list({(x["activity_id"], x["date"]): x for x in done}.values())
        planned.sort(key=lambda x: x["date"])
        done.sort(key=lambda x: x["date"])
        out = {"start": a, "end": b, "scheduled": planned}
        if include_activities:
            out["activities"] = done
        return out
    except Exception as e:  # noqa: BLE001
        return _err(e)

@mcp.tool(name="garmin_schedule_workout",
          annotations={"title": "Agendar entrenamiento existente", "readOnlyHint": False,
                       "destructiveHint": False, "idempotentHint": False,
                       "openWorldHint": True})
def garmin_schedule_workout(workout_id: str, date: str) -> dict:
    """Agenda en el calendario (y en el reloj) un entrenamiento que YA existe, sin
    recrearlo. Para MOVER una sesión ya agendada usa garmin_reschedule_workout. Obtén workout_id con garmin_get_calendar o
    garmin_inspect_workout_schema.

    Args:
        workout_id: ID de la plantilla del entrenamiento.
        date: Fecha ISO 'YYYY-MM-DD'.
    """
    try:
        d = _iso(date).isoformat()
        r = _call("schedule_workout", workout_id, d)
        try:
            r = r.json() if hasattr(r, "json") else r
        except Exception:  # noqa: BLE001
            r = None
        sid = (r or {}).get("workoutScheduleId") or (r or {}).get("id") \
            if isinstance(r, dict) else None
        return {"ok": True, "workout_id": str(workout_id), "date": d, "scheduled_id": sid}
    except Exception as e:  # noqa: BLE001
        return _err(e)

@mcp.tool(name="garmin_unschedule_workout",
          annotations={"title": "Quitar entrenamiento del calendario", "readOnlyHint": False,
                       "destructiveHint": True, "idempotentHint": True,
                       "openWorldHint": True})
def garmin_unschedule_workout(scheduled_id: str) -> dict:
    """Quita una cita del calendario (y del reloj) SIN borrar la plantilla del
    entrenamiento. scheduled_id sale de garmin_get_calendar (no es el workout_id).
    Confirma con el usuario antes de llamar.

    Args:
        scheduled_id: ID de la cita en el calendario.
    """
    try:
        _call("unschedule_workout", scheduled_id)
        return {"ok": True, "scheduled_id": str(scheduled_id)}
    except Exception as e:  # noqa: BLE001
        return _err(e)


@mcp.tool(name="garmin_reschedule_workout",
          annotations={"title": "Mover entrenamiento de fecha", "readOnlyHint": False,
                       "destructiveHint": False, "idempotentHint": True,
                       "openWorldHint": True})
async def garmin_reschedule_workout(scheduled_id: str, new_date: str, ctx: Context,
                                    apply: bool = False) -> Any:
    """Mueve una sesión agendada a otra fecha en un solo paso (la misma plantilla, sin
    duplicados). scheduled_id sale de garmin_get_calendar. apply=false (por defecto) solo
    muestra el cambio; con el sí del usuario, llama de nuevo con apply=true: escribe y
    vuelve a leer la cita para comprobarlo.
    """
    try:
        new_date = _d(new_date)
        cur = await anyio.to_thread.run_sync(_call, "get_scheduled_workout_by_id", scheduled_id)
    except Exception as e:  # noqa: BLE001
        return _err(e)
    if not isinstance(cur, dict) or not cur:
        return {"error": f"No encontré la cita {scheduled_id} en tu calendario."}
    w = cur.get("workout") or {}
    preview = {"scheduled_id": str(scheduled_id), "workout": w.get("workoutName"),
               "from": cur.get("calendarDate"), "to": new_date}
    if cur.get("calendarDate") == new_date:
        return {**preview, "applied": False, "up_to_date": True,
                "mensaje": "La sesión ya está en esa fecha."}
    if not apply:
        return {**preview, "applied": False, "mensaje": _APPLY_NOTE}

    def do() -> dict:
        _call("reschedule_workout", scheduled_id, new_date)
        back = _call("get_scheduled_workout_by_id", scheduled_id) or {}
        ok = back.get("calendarDate") == new_date
        return {**preview, "applied": ok, "mensaje": "Sesión movida y comprobada." if ok else
                "Garmin respondió pero la cita sigue en la fecha anterior."}

    return await _confirmed_change(
        ctx, f"¿Mover '{preview['workout']}' del {preview['from']} al {new_date}?",
        f"resched:{scheduled_id}:{new_date}", do)


# ---- Editar actividades -------------------------------------------------------- #
# Campos que la web de Garmin Connect deja editar. Nombre y descripción con la librería;
# tipo de evento (carrera, entrenamiento...) en eventTypeDTO; esfuerzo percibido y "cómo
# te sentiste" en summaryDTO, enviando solo esos campos (un summaryDTO completo trae las
# coordenadas de inicio y Garmin lo rechaza con 400). Adaptado de Taxuspt/garmin_mcp (MIT).
_FEEL = {"muy mal": 0, "mal": 25, "normal": 50, "bien": 75, "muy bien": 100}
_FEEL_NAME = {v: k for k, v in _FEEL.items()}


def _activity_edit_view(a: dict) -> dict:
    s = a.get("summaryDTO") or {}
    rpe = s.get("directWorkoutRpe")
    return {"name": a.get("activityName"), "description": a.get("description"),
            "event_type": (a.get("eventTypeDTO") or {}).get("typeKey"),
            "rpe": rpe / 10 if isinstance(rpe, (int, float)) else None,
            "feel": _FEEL_NAME.get(s.get("directWorkoutFeel"))}


@mcp.tool(name="garmin_update_activity",
          annotations={"title": "Editar actividad", "readOnlyHint": False,
                       "destructiveHint": False, "idempotentHint": True,
                       "openWorldHint": True})
async def garmin_update_activity(activity_id: str, ctx: Context,
                                 name: Optional[str] = None,
                                 description: Optional[str] = None,
                                 event_type: Optional[str] = None,
                                 rpe: Optional[float] = None,
                                 feel: Optional[str] = None,
                                 apply: bool = False) -> Any:
    """Edita una actividad: nombre, descripción, tipo de evento (race = carrera,
    training = entrenamiento, recreation...), esfuerzo percibido (rpe 1-10, 0 lo borra) y
    cómo te sentiste (feel: muy mal, mal, normal, bien, muy bien). Solo cambia lo que
    pases. apply=false (por defecto) muestra antes y después; con el sí del usuario, llama
    de nuevo con apply=true: escribe y vuelve a leer la actividad para comprobarlo.
    """
    try:
        aid = str(int(str(activity_id).strip()))
        cur = await anyio.to_thread.run_sync(_call, "get_activity", aid)
    except Exception as e:  # noqa: BLE001
        return _err(e)
    if not isinstance(cur, dict) or not cur:
        return {"error": f"No encontré la actividad {activity_id}."}
    before = _activity_edit_view(cur)
    want: dict[str, Any] = {}
    if name is not None:
        if not name.strip() or len(name) > 128:
            return {"error": "El nombre debe tener entre 1 y 128 caracteres."}
        want["name"] = name.strip()
    if description is not None:
        if len(description) > 2000:
            return {"error": "La descripción admite hasta 2000 caracteres."}
        want["description"] = description
    ev = None
    if event_type is not None:
        try:
            types = await anyio.to_thread.run_sync(_call, "get_activity_event_types") or []
        except Exception as e:  # noqa: BLE001
            return _err(e)
        ev = next((t for t in types if str(t.get("typeKey", "")).lower()
                   == event_type.strip().lower()), None)
        if ev is None:
            return {"error": f"Tipo de evento no válido: {event_type!r}.",
                    "valid": [t.get("typeKey") for t in types if t.get("typeKey")]}
        want["event_type"] = ev["typeKey"]
    if rpe is not None:
        if not 0 <= float(rpe) <= 10:
            return {"error": "El esfuerzo percibido va de 1 a 10 (0 lo borra)."}
        want["rpe"] = float(rpe) or None
    if feel is not None:
        f = feel.strip().lower()
        if f not in _FEEL:
            return {"error": f"feel no válido: {feel!r}.", "valid": list(_FEEL)}
        want["feel"] = f
    if not want:
        return {"error": "No pasaste ningún campo para cambiar."}
    after = {**before, **want}
    changes = {k: {"from": before.get(k), "to": v} for k, v in want.items() if before.get(k) != v}
    preview = {"activity_id": aid, "changes": changes}
    if not changes:
        return {**preview, "applied": False, "up_to_date": True,
                "mensaje": "La actividad ya tiene esos valores."}
    if not apply:
        return {**preview, "applied": False, "mensaje": _APPLY_NOTE}

    def do() -> dict:
        url = f"/activity-service/activity/{aid}"
        if "name" in changes:
            _call("set_activity_name", aid, want["name"])
        if "description" in changes:
            _call("set_activity_description", aid, want["description"])
        if "event_type" in changes:
            _call("client.put", "connectapi", url, api=True, json={
                "activityId": int(aid), "eventTypeDTO": {
                    "typeId": ev["typeId"], "typeKey": ev["typeKey"],
                    "sortOrder": ev.get("sortOrder")}})
        summary = {}
        if "rpe" in changes:
            summary["directWorkoutRpe"] = int(round(want["rpe"] * 10)) if want["rpe"] else None
        if "feel" in changes:
            summary["directWorkoutFeel"] = _FEEL[want["feel"]]
        if summary:
            _call("client.put", "connectapi", url, api=True,
                  json={"activityId": int(aid), "summaryDTO": summary})
        back = _activity_edit_view(_call("get_activity", aid) or {})
        missed = [k for k in changes if back.get(k) != after.get(k)]
        return {**preview, "applied": not missed, "read_back": back,
                "mensaje": "Actividad actualizada y comprobada." if not missed else
                "Garmin respondió pero estos campos no cambiaron: " + ", ".join(missed)}

    return await _confirmed_change(
        ctx, f"¿Editar la actividad {aid} ({', '.join(changes)})?",
        f"act:{aid}:{json.dumps(want, sort_keys=True)}", do)


# ---- Rutas (courses) ------------------------------------------------------------ #
# Una ruta guardada en Garmin Connect se envía al reloj desde la app y se sigue con
# navegación. Se crea desde una actividad pasada (la misma ruta otra vez) o desde un GPX.
# El GPX lo interpreta Garmin (/course-service/course/import, no guarda) y la ruta se
# guarda privada. Constructor de la ruta adaptado de Taxuspt/garmin_mcp (MIT).
_COURSE_TYPES = {"running": 1, "trail_running": 6, "cycling": 2, "hiking": 3, "walking": 9}
_EARTH_R = 6371008.8


def _hav(p1: dict, p2: dict) -> float:
    la1, lo1, la2, lo2 = map(math.radians, (p1["latitude"], p1["longitude"],
                                            p2["latitude"], p2["longitude"]))
    a = math.sin((la2 - la1) / 2) ** 2 + math.cos(la1) * math.cos(la2) * math.sin((lo2 - lo1) / 2) ** 2
    return 2 * _EARTH_R * math.asin(math.sqrt(a))


def _bearing(p1: dict, p2: dict) -> float:
    la1, la2 = math.radians(p1["latitude"]), math.radians(p2["latitude"])
    dlo = math.radians(p2["longitude"] - p1["longitude"])
    x = math.sin(dlo) * math.cos(la2)
    y = math.cos(la1) * math.sin(la2) - math.sin(la1) * math.cos(la2) * math.cos(dlo)
    return (math.degrees(math.atan2(x, y)) + 360) % 360


def _course_from_points(pts: list, name: str, type_id: int,
                        description: Optional[str]) -> dict:
    if len(pts) < 2:
        raise ValueError("La ruta necesita al menos 2 puntos.")
    for p in pts:
        if p.get("elevation") is None:
            p["elevation"] = 0.0
    dist = sum(_hav(pts[i - 1], pts[i]) for i in range(1, len(pts)))
    gain = sum(max(0.0, pts[i]["elevation"] - pts[i - 1]["elevation"]) for i in range(1, len(pts)))
    loss = sum(max(0.0, pts[i - 1]["elevation"] - pts[i]["elevation"]) for i in range(1, len(pts)))
    lats = [p["latitude"] for p in pts]
    lons = [p["longitude"] for p in pts]
    return {
        "courseName": name, "description": description, "openStreetMap": False,
        "matchedToSegments": False, "rulePK": 2, "sourceTypeId": 3,
        "distanceMeter": dist, "elevationGainMeter": gain, "elevationLossMeter": loss,
        "startPoint": {"latitude": pts[0]["latitude"], "longitude": pts[0]["longitude"],
                       "elevation": pts[0]["elevation"], "distance": None, "timestamp": None},
        "coursePoints": [], "hasShareableEvent": False, "hasTurnDetectionDisabled": False,
        "activityTypePk": type_id, "includeLaps": False, "startBearing": _bearing(pts[0], pts[-1]),
        "boundingBox": {
            "center": {"latitude": (min(lats) + max(lats)) / 2,
                       "longitude": (min(lons) + max(lons)) / 2},
            "lowerLeft": {"latitude": min(lats), "longitude": min(lons)},
            "upperRight": {"latitude": max(lats), "longitude": max(lons)},
            "lowerLeftLatIsSet": True, "lowerLeftLongIsSet": True,
            "upperRightLatIsSet": True, "upperRightLongIsSet": True},
        "geoPoints": pts,
    }


def _course_view(c: dict) -> dict:
    """Vista corta de una ruta. Garmin usa dos formas: la ruta completa (get_course y la
    que se construye aquí: distanceMeter, elevationGainMeter, activityTypePk, geoPoints) y
    la fila de la lista (get_courses → coursesForUser: distanceInMeters,
    elevationGainInMeters, activityType.typeId, sin puntos). Se leen las dos."""
    def r(v, k=1):
        return round(v / k, 2) if isinstance(v, (int, float)) else None

    def first(*keys):
        return next((c[k] for k in keys if c.get(k) is not None), None)

    # El tipo puede venir como número o como objeto {typeId, typeKey, ...}, según el campo.
    at = next((v for v in (c.get("activityType"), c.get("activityTypeId"),
                           c.get("activityTypePk")) if isinstance(v, dict)), None)
    type_id = next((v for v in (c.get("activityTypePk"), c.get("activityTypeId"))
                    if isinstance(v, int) and not isinstance(v, bool)), None)
    if type_id is None and at:
        type_id = at.get("typeId")
    view = {"course_id": c.get("courseId"), "name": c.get("courseName"),
            "distance_km": r(first("distanceMeter", "distanceInMeters"), 1000),
            "elevation_gain_m": r(first("elevationGainMeter", "elevationGainInMeters")),
            "activity_type_id": type_id}
    if isinstance(at, dict) and at.get("typeKey"):
        view["activity_type"] = at["typeKey"]
    # La lista no trae los puntos: solo se informan cuando existen (no como null).
    if c.get("geoPoints"):
        view["points"] = len(c["geoPoints"])
    return view


@mcp.tool(name="garmin_list_courses",
          annotations={"title": "Listar rutas", "readOnlyHint": True,
                       "destructiveHint": False, "idempotentHint": True,
                       "openWorldHint": True})
def garmin_list_courses() -> dict:
    """Rutas (courses) guardadas en Garmin Connect: id, nombre, distancia y desnivel. Solo
    lectura."""
    try:
        data = _call("get_courses") or []
        items = data.get("coursesForUser", data) if isinstance(data, dict) else data
        return {"count": len(items), "courses": [_course_view(c) for c in items
                                                 if isinstance(c, dict)]}
    except Exception as e:  # noqa: BLE001
        return _err(e)


@mcp.tool(name="garmin_create_course",
          annotations={"title": "Crear ruta", "readOnlyHint": False,
                       "destructiveHint": False, "idempotentHint": False,
                       "openWorldHint": True})
async def garmin_create_course(name: str, ctx: Context, activity_id: Optional[str] = None,
                               gpx: Optional[str] = None, activity_type: str = "running",
                               description: Optional[str] = None,
                               apply: bool = False) -> Any:
    """Crea una ruta privada en Garmin Connect para seguirla con el reloj: desde una
    actividad pasada (activity_id: la misma ruta otra vez) o desde el texto de un GPX
    (gpx). activity_type: running, trail_running, cycling, hiking o walking. apply=false
    (por defecto) muestra distancia, desnivel y puntos sin guardar; con el sí del usuario,
    llama de nuevo con apply=true. Para llevarla al reloj se envía desde la app de Garmin
    Connect.
    """
    name = (name or "").strip()
    if not name or len(name) > 128:
        return {"error": "El nombre de la ruta debe tener entre 1 y 128 caracteres."}
    if description and len(description) > 512:
        return {"error": "La descripción de una ruta admite hasta 512 caracteres."}
    if bool(activity_id) == bool(gpx):
        return {"error": "Pasa activity_id (ruta de una actividad) o gpx (texto GPX), uno solo."}
    type_id = _COURSE_TYPES.get(activity_type.strip().lower())
    if type_id is None:
        return {"error": f"activity_type no válido: {activity_type!r}.",
                "valid": list(_COURSE_TYPES)}

    def build() -> dict:
        if activity_id:
            course = _call("convert_activity_to_course", str(int(str(activity_id).strip())))
            if not isinstance(course, dict) or not course.get("geoPoints"):
                raise ValueError("Esa actividad no tiene recorrido GPS para hacer una ruta.")
            course.update(courseName=name, description=description, rulePK=2,
                          activityTypePk=type_id)
            return course
        if len(gpx) > 5_000_000 or "<gpx" not in gpx[:2000].lower():
            raise ValueError("El texto no parece un GPX (o pasa de 5 MB).")
        parsed = _call("client.post", "connectapi", "/course-service/course/import",
                       files={"file": ("ruta.gpx", gpx.encode(), "application/gpx+xml")},
                       api=True, timeout=60)
        pts = (parsed or {}).get("geoPoints") or []
        return _course_from_points(pts, name, type_id, description)

    try:
        course = await anyio.to_thread.run_sync(build)
    except Exception as e:  # noqa: BLE001
        return _err(e)
    preview = {"proposed": {**_course_view(course), "course_id": None,
                            "source": f"actividad {activity_id}" if activity_id else "GPX",
                            "private": True}}
    if not apply:
        return {**preview, "applied": False, "mensaje": _APPLY_NOTE}

    def do() -> dict:
        saved = _call("create_course", course) or {}
        cid = saved.get("courseId")
        back = _course_view(_call("get_course", cid)) if cid else {}
        ok = bool(cid) and back.get("name") == name
        return {**preview, "applied": ok, "course": back or _course_view(saved),
                "mensaje": ("Ruta guardada. Envíala al reloj desde la app de Garmin Connect "
                            "y síguela con navegación.") if ok else
                "Garmin respondió pero no pude comprobar la ruta guardada."}

    return await _confirmed_change(
        ctx, f"¿Guardar la ruta '{name}' ({preview['proposed']['distance_km']} km) en Garmin?",
        f"course:{name}:{activity_id or len(gpx)}", do)


# ---- Sueño → rendimiento ------------------------------------------------------- #
# ¿Rindo mejor después de dormir bien? Compara los rodajes tras tu mejor tercio de noches
# con los del peor tercio A LA MISMA FC: el ritmo de cada carrera se ajusta a la FC con
# una regresión sobre todas tus carreras (velocidad ~ FC) y se comparan los residuos.
# Idea de colincooperio/garmin-mcp (analyze_recovery_impact, MIT); código propio.
SLEEP_PERF_METRICS = {"sleep_score": "score", "hrv": "avg_overnight_hrv",
                      "sleep_hours": "total_h"}


def _sleep_perf(runs: list, nights: dict, metric_key: str) -> dict:
    """runs: [{date, speed_mpm, avg_hr}]; nights: {date: valor}. Puro (para pruebas)."""
    pts = [(r, nights[r["date"]]) for r in runs if nights.get(r["date"]) is not None]
    if len(pts) < 12:
        return {"enough_data": False, "runs_with_night": len(pts),
                "note": "Hacen falta al menos 12 carreras con dato de la noche anterior."}
    hr = [r["avg_hr"] for r, _ in pts]
    sp = [r["speed_mpm"] for r, _ in pts]
    mh, ms = sum(hr) / len(hr), sum(sp) / len(sp)
    var = sum((h - mh) ** 2 for h in hr)
    slope = sum((h - mh) * (s - ms) for h, s in zip(hr, sp)) / var if var else 0.0
    resid = [(s - (ms + slope * (h - mh)), v) for (h, s, v) in
             zip(hr, sp, [v for _, v in pts])]
    resid.sort(key=lambda x: x[1])
    k = len(resid) // 3
    worst, best = resid[:k], resid[-k:]
    mw = sum(x for x, _ in worst) / k
    mb = sum(x for x, _ in best) / k
    diff = mb - mw                                   # m/min a igual FC

    def pace(mpm: float) -> float:
        return 1000.0 / mpm * 60 if mpm > 0 else float("nan")
    ref = ms
    sec_km = pace(ref - diff / 2) - pace(ref + diff / 2)
    # Dispersión de los residuos: si la diferencia no supera ~1 error típico, es ruido.
    sd = math.sqrt(sum(x * x for x, _ in resid) / max(1, len(resid) - 2))
    se = sd * math.sqrt(2 / k)
    return {
        "enough_data": True, "runs_with_night": len(pts), "per_group": k,
        "metric": metric_key,
        "worst_third_up_to": round(worst[-1][1], 1), "best_third_from": round(best[0][1], 1),
        "speed_diff_pct_same_hr": round(100 * diff / ms, 1),
        "pace_diff_s_per_km_same_hr": round(sec_km, 1),
        "signal": "clara" if abs(diff) > 2 * se else ("posible" if abs(diff) > se else
                                                      "no distinguible del ruido"),
        "hr_speed_slope_mpm_per_bpm": round(slope, 2),
    }


@mcp.tool(name="garmin_sleep_performance",
          annotations={"title": "Sueño y rendimiento", "readOnlyHint": True,
                       "destructiveHint": False, "idempotentHint": True,
                       "openWorldHint": True})
def garmin_sleep_performance(days: int = 120, metric: str = "sleep_score") -> dict:
    """¿Rindes mejor después de dormir bien? Compara tus carreras tras el mejor tercio de
    noches con las del peor tercio, a la misma FC (ritmo ajustado por FC). metric:
    sleep_score (por defecto), hrv (VFC nocturna) o sleep_hours. days: 60 a 365.

    Cuenta carreras de 20 min o más con FC media; la noche es la que termina el día de la
    carrera. Positivo = más rápido a igual FC tras las mejores noches. El terreno, el
    calor y el tipo de sesión también mueven el ritmo: es una asociación, no una causa.
    Solo lectura.
    """
    try:
        if metric not in SLEEP_PERF_METRICS:
            return {"error": f"metric no válido: {metric!r}.", "valid": list(SLEEP_PERF_METRICS)}
        days = max(60, min(int(days), 365))
        end = _date.fromisoformat(_d(None))
        start = end - timedelta(days=days)
        acts = _call("get_activities_by_date", start.isoformat(), end.isoformat(), "running") or []
        runs = []
        for a in acts:
            s = _slim_activity_raw(a)
            dist, dur, hr = a.get("distance"), a.get("duration"), s.get("avg_hr")
            if not (dist and dur and hr) or dur < 20 * 60 or dist < 3000:
                continue
            runs.append({"date": str(s.get("start_local") or "")[:10],
                         "speed_mpm": dist / (dur / 60), "avg_hr": float(hr)})
        trend = garmin_get_trend("sleep", start.isoformat(), end.isoformat(), "daily")
        if "error" in trend:
            return trend
        key = SLEEP_PERF_METRICS[metric]
        nights = {d["date"]: d.get(key) for d in trend.get("days", [])
                  if isinstance(d.get(key), (int, float))}
        out = _sleep_perf(runs, nights, metric)
        return {"period": {"start": start.isoformat(), "end": end.isoformat()},
                "runs_counted": len(runs), **out,
                "note": ("Asociación, no causa: el terreno, el calor, el tipo de sesión y la "
                         "fatiga también cambian el ritmo a igual FC. Indicador de "
                         "entrenamiento, no un dispositivo médico.")}
    except Exception as e:  # noqa: BLE001
        return _err(e)


# --------------------------------------------------------------------------- #
# Herramientas — curva de potencia de carrera (LECTURA)
# --------------------------------------------------------------------------- #
# Mejor potencia media de cada duración en las carreras del periodo, calculada en el
# servidor con la serie de cada actividad (get_activity_details). Garmin no tiene un
# reporte de curva de potencia de carrera que se pueda leer, así que se recorre cada
# carrera con potencia y se guarda el resultado en memoria por actividad (una actividad
# ya registrada no cambia). Potencia crítica: modelo de 2 parámetros (Monod y Scherrer
# 1965), P = W'/t + CP, ajustado con las mejores marcas de 3 a 20 min.
POWER_DURATIONS = (60, 180, 300, 600, 1200, 1800, 3600)
POWER_CP_RANGE = (180, 1200)
POWER_GAP_S = 15          # hueco mayor = pausa (semáforo, auto-pausa)
POWER_BRIDGE_S = 180      # pausa de hasta 3 min: cuenta como 0 W; más larga, corta la serie
POWER_MAX_W = 2000
POWER_RECENT_DAYS = 42
POWER_RUN_TYPES = ("running", "trail_running", "track_running", "street_running",
                   "ultra_run", "virtual_run")
_power_cache: dict[str, dict] = {}


def _dur_label(s: int) -> str:
    return f"{s // 60} min" if s % 60 == 0 else f"{s} s"


def _power_bests(t: list, p: list, durations=POWER_DURATIONS) -> dict:
    """Mejor potencia media (W) por duración en una serie. t en segundos, p en vatios.

    Cada muestra vale hasta la siguiente, como máximo POWER_GAP_S (o 3 veces el paso
    típico de la serie, si es mayor: Garmin reduce la serie a ~2000 puntos). Un hueco más
    largo es una pausa: hasta POWER_BRIDGE_S cuenta como 0 W (un semáforo baja la media
    de la ventana, nunca la sube); una pausa más larga corta la serie."""
    pts = sorted((float(a), float(b)) for a, b in zip(t, p)
                 if isinstance(a, (int, float)) and isinstance(b, (int, float))
                 and not isinstance(b, bool) and 0 <= b <= POWER_MAX_W)
    uniq: list[tuple[float, float]] = []
    for a, b in pts:
        if not uniq or a > uniq[-1][0]:
            uniq.append((a, b))
    steps = sorted(uniq[k][0] - uniq[k - 1][0] for k in range(1, len(uniq)))
    step = steps[len(steps) // 2] if steps else 1.0
    hold = max(POWER_GAP_S, 3 * step)
    segs: list[list[tuple[float, float]]] = []
    cur: list[tuple[float, float]] = []
    for a, b in uniq:
        if cur:
            gap = a - cur[-1][0]
            if gap > hold + POWER_BRIDGE_S:
                segs.append(cur)
                cur = []
            elif gap > hold:
                cur.append((cur[-1][0] + step, 0.0))    # la pausa cuenta como 0 W
        cur.append((a, b))
    if cur:
        segs.append(cur)
    best: dict[int, float] = {}
    for seg in segs:
        if len(seg) < 2:
            continue
        ts = [a for a, _ in seg]
        energy = [0.0]
        for k in range(1, len(seg)):
            energy.append(energy[-1] + seg[k - 1][1] * (ts[k] - ts[k - 1]))
        for d in durations:
            if ts[-1] - ts[0] < d:
                continue
            j, top = 0, None
            for i in range(len(ts)):
                while j < len(ts) and ts[j] - ts[i] < d:
                    j += 1
                if j >= len(ts):
                    break
                avg = (energy[j] - energy[i]) / (ts[j] - ts[i])
                top = avg if top is None or avg > top else top
            if top is not None and top > best.get(d, -1):
                best[d] = top
    return {d: round(v) for d, v in best.items()}


def _critical_power(bests: dict) -> Optional[dict]:
    """CP y W' por regresión lineal de P frente a 1/t con las mejores marcas de 3-20 min."""
    pts = [(1.0 / d, w) for d, w in bests.items()
           if POWER_CP_RANGE[0] <= d <= POWER_CP_RANGE[1] and w]
    if len(pts) < 3:
        return None
    n = len(pts)
    mx, my = sum(x for x, _ in pts) / n, sum(y for _, y in pts) / n
    sxx = sum((x - mx) ** 2 for x, _ in pts)
    if sxx <= 0:
        return None
    slope = sum((x - mx) * (y - my) for x, y in pts) / sxx
    cp = my - slope * mx
    ss_tot = sum((y - my) ** 2 for _, y in pts)
    ss_res = sum((y - (cp + slope * x)) ** 2 for x, y in pts)
    if cp <= 0 or slope <= 0:
        return None
    return {"cp_w": round(cp), "w_prime_kj": round(slope / 1000, 1),
            "r2": round(1 - ss_res / ss_tot, 3) if ss_tot > 0 else None,
            "from_durations": [_dur_label(d) for d in sorted(bests)
                               if POWER_CP_RANGE[0] <= d <= POWER_CP_RANGE[1]]}


def _activity_power_bests(aid: str) -> dict:
    if aid in _power_cache:
        return _power_cache[aid]
    details = _call("get_activity_details", aid, 2000, 0) or {}
    _, _, power, t, t_abs, _ = _extract_series(details)
    tt = t_abs or t
    bests = _power_bests(tt or [], power or []) if power and tt else {}
    if len(_power_cache) > 500:
        _power_cache.pop(next(iter(_power_cache)))
    _power_cache[aid] = bests
    return bests


@mcp.tool(name="garmin_power_curve",
          annotations={"title": "Curva de potencia de carrera", "readOnlyHint": True,
                       "destructiveHint": False, "idempotentHint": True,
                       "openWorldHint": True})
def garmin_power_curve(days: int = 90, include_treadmill: bool = False,
                       max_activities: int = 30) -> dict:
    """Curva de potencia de carrera: tu mejor potencia media de 1, 3, 5, 10, 20, 30 y 60
    min en las carreras del periodo (days: 14 a 365), con fecha y actividad de cada marca,
    las últimas 6 semanas frente al resto del periodo y la potencia crítica (CP y W')
    estimada con las marcas de 3 a 20 min. Solo carreras con potencia; la cinta queda
    fuera salvo include_treadmill=true (su potencia sale del acelerómetro). Analiza hasta
    max_activities carreras (las más recientes, 5 a 60). Solo lectura.

    Las marcas salen de tus entrenamientos, no de pruebas máximas: una duración que no
    corriste a tope queda baja, y la CP con ella. Compara solo potencia del mismo sensor.
    Una parada de hasta 3 min (semáforo) cuenta como 0 W dentro de la ventana; una más larga
    corta el tramo.
    """
    try:
        days = max(14, min(int(days), 365))
        max_activities = max(5, min(int(max_activities), 60))
        end = _date.fromisoformat(_d(None))
        start = end - timedelta(days=days)
        recent_from = (end - timedelta(days=POWER_RECENT_DAYS)).isoformat()
        acts = _call("get_activities_by_date", start.isoformat(), end.isoformat(),
                     "running") or []
        types = POWER_RUN_TYPES + (("treadmill_running", "indoor_running")
                                   if include_treadmill else ())
        runs, skipped = [], {"sin_potencia": 0, "cinta": 0}
        for a in acts:
            s = _slim_activity_raw(a)
            if s.get("type") not in types:
                skipped["cinta"] += s.get("type") in ("treadmill_running", "indoor_running")
                continue
            if not s.get("avg_power_w"):
                skipped["sin_potencia"] += 1
                continue
            runs.append(s)
        runs.sort(key=lambda s: str(s.get("start_local") or ""), reverse=True)
        considered = len(runs)
        runs = runs[:max_activities]
        best_all: dict[int, dict] = {}
        best_recent: dict[int, int] = {}
        best_prev: dict[int, int] = {}
        errors = 0
        for s in runs:
            aid = str(s.get("activity_id"))
            try:
                bests = _activity_power_bests(aid)
            except Exception:  # noqa: BLE001
                errors += 1
                continue
            day = str(s.get("start_local") or "")[:10]
            for d, w in bests.items():
                if w > best_all.get(d, {}).get("best_w", -1):
                    best_all[d] = {"best_w": w, "date": day, "activity_id": aid,
                                   "name": s.get("name")}
                bucket = best_recent if day >= recent_from else best_prev
                bucket[d] = max(bucket.get(d, 0), w)
        curve = [{"duration": _dur_label(d), "seconds": d, **best_all[d]}
                 for d in POWER_DURATIONS if d in best_all]
        trend = []
        for d in POWER_DURATIONS:
            r, p = best_recent.get(d), best_prev.get(d)
            if r or p:
                trend.append({"duration": _dur_label(d), "last_6_weeks_w": r,
                              "before_w": p,
                              "change_pct": round((r - p) / p * 100, 1) if r and p else None})
        out = {"period": {"start": start.isoformat(), "end": end.isoformat()},
               "runs_with_power": considered, "runs_analyzed": len(runs) - errors,
               "skipped": skipped, "curve": curve, "last_6_weeks_vs_before": trend,
               "critical_power": _critical_power({d: v["best_w"] for d, v in best_all.items()}),
               "note": ("Marcas de entrenamiento, no pruebas máximas: una duración que no "
                        "corriste a tope queda baja, y la CP con ella. Compara solo potencia "
                        "del mismo sensor; viento, cuestas y la altitud la cambian. CP con el "
                        "modelo de 2 parámetros (Monod y Scherrer 1965; Poole 2016). "
                        "Indicador de entrenamiento, no un dispositivo médico.")}
        if considered > len(runs):
            out["limit_note"] = (f"Se analizaron las {len(runs)} carreras más recientes de "
                                 f"{considered}; sube max_activities para incluir más.")
        if errors:
            out["errors"] = errors
        return out
    except Exception as e:  # noqa: BLE001
        return _err(e)


# --------------------------------------------------------------------------- #
# Herramientas — mejores segmentos de carrera (LECTURA)
# --------------------------------------------------------------------------- #
# Tu tiempo más rápido en cada distancia (400 m a maratón) dentro de CUALQUIER tramo de tus
# carreras, no solo en carreras completas de esa distancia. Se calcula en el servidor con la
# serie distancia-tiempo de cada actividad (get_activity_details): para cada punto de partida
# se busca dónde se completa la distancia y se interpola el tiempo entre las dos muestras
# vecinas. Tiempo real transcurrido (sumElapsedDuration o la marca de tiempo): una parada o
# una auto-pausa dentro del tramo cuenta, como en los récords de Garmin. Con el tiempo del
# cronómetro, un tramo de 3-5 km de unas series uniría repeticiones saltándose las pausas y
# saldría más rápido de lo corrido. Un salto del GPS (más de 12 m/s entre dos muestras)
# invalida las ventanas que lo contienen.
EFFORT_DISTANCES = ((400, "400 m"), (1000, "1 km"), (1609.344, "1 milla"),
                    (3000, "3 km"), (5000, "5 km"), (10000, "10 km"), (15000, "15 km"),
                    (21097.5, "Media maratón"), (30000, "30 km"), (42195, "Maratón"))
EFFORT_MAX_STEP_MPS = 12.0      # más rápido entre dos muestras = salto del GPS
EFFORT_MAX_AVG_MPS = 10.0       # más rápido en todo el tramo = imposible (récord 400 m ≈ 9,3)
EFFORT_RECENT_DAYS = 42
_effort_cache: dict[str, dict] = {}


def _clock(seconds: Optional[float]) -> Optional[str]:
    """Tiempo de carrera legible: m:ss o h:mm:ss."""
    if seconds is None:
        return None
    s = int(round(seconds))
    h, rem = divmod(s, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def _dist_time_series(details: dict) -> tuple[list, list]:
    """(distancia acumulada en m, tiempo en s) de get_activity_details.

    Tiempo: transcurrido (sumElapsedDuration; si no está, la marca de tiempo; el cronómetro
    sumDuration solo como último recurso). Solo pares numéricos, con tiempo y distancia que no
    retroceden."""
    descs = details.get("metricDescriptors") or []
    rows = details.get("activityDetailMetrics") or []
    idx = {(d.get("key") or "").lower(): d.get("metricsIndex") for d in descs
           if d.get("key") and d.get("metricsIndex") is not None}
    di = idx.get("sumdistance")
    ti, scale = idx.get("sumelapsedduration"), 1.0
    if ti is None and "directtimestamp" in idx:
        ti, scale = idx["directtimestamp"], 1000.0
    if ti is None:
        ti = idx.get("sumduration")
    if di is None or ti is None:
        return [], []
    dist, tim = [], []
    for r in rows:
        m = r.get("metrics") or []
        dv = m[di] if di < len(m) else None
        tv = m[ti] if ti < len(m) else None
        if not isinstance(dv, (int, float)) or not isinstance(tv, (int, float)):
            continue
        if isinstance(dv, bool) or isinstance(tv, bool):
            continue
        tv = tv / scale
        if dist and (dv < dist[-1] or tv <= tim[-1]):
            continue
        dist.append(float(dv))
        tim.append(float(tv))
    return dist, tim


def _best_efforts(dist: list, tim: list, distances=EFFORT_DISTANCES) -> dict:
    """Mejor tiempo (s) por distancia en una serie. dist en m (acumulada), tim en s.

    Ventana deslizante: para cada inicio i se avanza j hasta cubrir la distancia y se
    interpola el instante exacto en que se completa. Las ventanas con un salto del GPS o con
    velocidad media imposible no cuentan."""
    n = len(dist)
    if n < 2:
        return {}
    bad = [0] * n          # bad[k] = 1 si el paso k-1 -> k es un salto del GPS
    for k in range(1, n):
        dt = tim[k] - tim[k - 1]
        if dt <= 0 or (dist[k] - dist[k - 1]) / dt > EFFORT_MAX_STEP_MPS:
            bad[k] = 1
    pref = [0] * n
    for k in range(1, n):
        pref[k] = pref[k - 1] + bad[k]
    best: dict[float, float] = {}
    for meters, _label in distances:
        if dist[-1] - dist[0] < meters:
            continue
        j, top = 1, None
        for i in range(n - 1):
            target = dist[i] + meters
            if j <= i:
                j = i + 1
            while j < n and dist[j] < target:
                j += 1
            if j >= n:
                break
            if pref[j] - pref[i] > 0:
                continue
            d0, d1 = dist[j - 1], dist[j]
            t0, t1 = tim[j - 1], tim[j]
            frac = (target - d0) / (d1 - d0) if d1 > d0 else 1.0
            secs = (t0 + frac * (t1 - t0)) - tim[i]
            if secs <= 0 or meters / secs > EFFORT_MAX_AVG_MPS:
                continue
            if top is None or secs < top:
                top = secs
        if top is not None:
            best[meters] = round(top, 1)
    return best


def _activity_best_efforts(aid: str) -> dict:
    if aid in _effort_cache:
        return _effort_cache[aid]
    details = _call("get_activity_details", aid, 2000, 0) or {}
    dist, tim = _dist_time_series(details)
    bests = _best_efforts(dist, tim)
    if len(_effort_cache) > 500:
        _effort_cache.pop(next(iter(_effort_cache)))
    _effort_cache[aid] = bests
    return bests


def _effort_row(meters: float, label: str, secs: float) -> dict:
    return {"distance": label, "meters": meters, "time": _clock(secs),
            "seconds": secs, "pace_min_km": _pace(meters / secs) if secs else None}


def _is_race(a: dict) -> bool:
    return ((a.get("eventType") or a.get("eventTypeDTO") or {}).get("typeKey") == "race")


def _hard_label(a: dict) -> bool:
    label = str(a.get("trainingEffectLabel") or "").upper()
    ana = a.get("anaerobicTrainingEffect")
    return (label in QUALITY_LABELS_HARD or label in QUALITY_LABELS_THRESHOLD
            or label == "TEMPO" or (isinstance(ana, (int, float)) and ana >= 2.0))


def _pick_effort_runs(acts: list, limit: int) -> list:
    """Elige qué carreras leer cuando hay más que el límite: primero las competencias, luego
    las sesiones duras (donde salen los mejores 400 m y 1 km), luego las de ritmo medio más
    rápido y las más largas (medias y maratones), y al final las más recientes."""
    chosen: list = []
    seen: set = set()

    def add(seq):
        for a in seq:
            aid = a.get("activityId")
            if len(chosen) >= limit:
                return
            if aid not in seen:
                seen.add(aid)
                chosen.append(a)

    add([a for a in acts if _is_race(a)])
    add([a for a in acts if _hard_label(a)])
    rest = [a for a in acts if a.get("activityId") not in seen]
    add(sorted(rest, key=lambda a: -(a.get("averageSpeed") or 0))[: max(1, limit // 3)])
    add(sorted(rest, key=lambda a: -(a.get("distance") or 0))[: max(1, limit // 6)])
    add(sorted(acts, key=lambda a: str(a.get("startTimeLocal") or ""), reverse=True))
    return chosen


@_bg_tool(name="garmin_best_efforts",
          annotations={"title": "Mejores segmentos de carrera", **_RO})
def garmin_best_efforts(days: int = 180, activity_id: Optional[str] = None,
                        include_treadmill: bool = False, max_activities: int = 40) -> dict:
    """Mejores segmentos: tu tiempo más rápido en 400 m, 1 km, 1 milla, 3 km, 5 km, 10 km,
    15 km, media maratón, 30 km y maratón dentro de cualquier tramo de tus carreras del
    periodo (days: 14 a 730), con fecha y actividad, el top 3 por distancia (una marca por
    actividad) y las últimas 6 semanas frente al resto. Con activity_id da los mejores
    segmentos de esa sola carrera. La cinta queda fuera salvo include_treadmill=true (su
    distancia sale del acelerómetro). Lee hasta max_activities carreras (5 a 80): primero
    competencias y sesiones duras, luego las más rápidas y las más largas. Solo lectura.

    Tiempo real transcurrido: una parada o una auto-pausa dentro del tramo cuenta, como en los
    récords de Garmin (nunca sale más rápido de lo corrido). Distancia del GPS del reloj: en pista o con edificios altos puede variar ±1-2 %. Garmin reduce la
    serie a unos 2000 puntos, así que en 400 m el error típico es de 1-2 s.
    """
    try:
        if activity_id:
            aid = str(activity_id).strip()
            if not aid.isdigit():
                return {"error": "activity_id debe ser el número de la actividad."}
            bests = _activity_best_efforts(aid)
            rows = [_effort_row(m, lbl, bests[m]) for m, lbl in EFFORT_DISTANCES if m in bests]
            return {"activity_id": aid, "best_efforts": rows,
                    "note": (None if rows else
                             "Sin serie de distancia y tiempo (¿cinta sin sensor o actividad "
                             "sin GPS?) o la carrera fue más corta que 400 m.")}
        days = max(14, min(int(days), 730))
        max_activities = max(5, min(int(max_activities), 80))
        end = _date.fromisoformat(_d(None))
        start = end - timedelta(days=days)
        recent_from = (end - timedelta(days=EFFORT_RECENT_DAYS)).isoformat()
        acts = _call("get_activities_by_date", start.isoformat(), end.isoformat(),
                     "running") or []
        types = POWER_RUN_TYPES + (("treadmill_running", "indoor_running")
                                   if include_treadmill else ())
        runs = [a for a in acts
                if ((a.get("activityType") or {}).get("typeKey")) in types
                and (a.get("distance") or 0) >= 400]
        considered = len(runs)
        chosen = _pick_effort_runs(runs, max_activities)
        per_dist: dict[float, list] = {}
        best_recent: dict[float, float] = {}
        best_prev: dict[float, float] = {}
        errors = 0
        for a in chosen:
            aid = str(a.get("activityId"))
            try:
                bests = _activity_best_efforts(aid)
            except Exception:  # noqa: BLE001
                errors += 1
                continue
            day = str(a.get("startTimeLocal") or "")[:10]
            for m, secs in bests.items():
                per_dist.setdefault(m, []).append(
                    {"seconds": secs, "date": day, "activity_id": aid,
                     "name": a.get("activityName"), "race": _is_race(a)})
                bucket = best_recent if day >= recent_from else best_prev
                bucket[m] = min(bucket.get(m, secs), secs)
        table = []
        for m, lbl in EFFORT_DISTANCES:
            rows = sorted(per_dist.get(m, []), key=lambda r: r["seconds"])
            if not rows:
                continue
            top = [{**_effort_row(m, lbl, r["seconds"]),
                    **{k: r[k] for k in ("date", "activity_id", "name", "race")}}
                   for r in rows[:3]]
            r, p = best_recent.get(m), best_prev.get(m)
            table.append({**top[0], "top_3": top[1:],
                          "last_6_weeks": _clock(r), "before": _clock(p),
                          "change_s": round(r - p, 1) if r and p else None})
        out = {"period": {"start": start.isoformat(), "end": end.isoformat()},
               "runs_in_period": considered, "runs_analyzed": len(chosen) - errors,
               "best_efforts": table,
               "note": ("Tramos más rápidos dentro de tus carreras, no tiempos oficiales. "
                        "change_s negativo = más rápido en las últimas 6 semanas. Cuestas, "
                        "viento, calor y altitud cambian el tiempo; compara en terreno parecido. "
                        "Garmin guarda sus propios récords en garmin_get_personal_records.")}
        if considered > len(chosen):
            out["limit_note"] = (f"Se leyeron {len(chosen)} de {considered} carreras "
                                 "(competencias, sesiones duras, las más rápidas y las más "
                                 "largas primero); sube max_activities para incluir más.")
        if errors:
            out["errors"] = errors
        return out
    except Exception as e:  # noqa: BLE001
        return _err(e)


# --------------------------------------------------------------------------- #
# Herramientas — sesiones de calidad y distribución de la intensidad (LECTURA)
# --------------------------------------------------------------------------- #
# Clasifica cada carrera del periodo con lo que Garmin ya calcula en la lista de actividades
# (sin leer series): beneficio principal del Training Effect, efecto anaeróbico, tiempo en
# tus 5 zonas de FC de Garmin, duración, distancia y si la marcaste como competencia. Orden de
# prioridad: competencia > intervalos > umbral > tempo > suave; "larga" va aparte (una larga
# con tramos a ritmo cuenta también como calidad). Distribución de la intensidad en 3
# bandas: suave = Z1-Z2, moderada = Z3, dura = Z4-Z5 (aproximación del modelo de 3 zonas de
# Seiler, 2010; Stöggl y Sperlich, 2014). Referencia: 1-2 sesiones duras por semana en
# corredores recreativos y 2-3 en entrenados, con ~80 % del tiempo en suave.
QUALITY_LABELS_HARD = ("VO2MAX", "ANAEROBIC_CAPACITY", "ANAEROBIC", "SPRINT")
QUALITY_LABELS_THRESHOLD = ("LACTATE_THRESHOLD", "THRESHOLD")
QUALITY_Z5_MIN = 5.0          # min en Z5 que bastan para "intervalos"
QUALITY_Z4_MIN = 15.0         # min en Z4-Z5 que bastan para "umbral"
QUALITY_Z3_MIN = 25.0         # min en Z3-Z5 que bastan para "tempo"
LONG_RUN_MIN = 90.0           # una carrera de 90 min o más es "larga"
LONG_RUN_REL_MIN = 70.0       # o de 70 min y 1,4 veces tu distancia mediana del periodo
LONG_RUN_REL = 1.4
QUALITY_KINDS = ("competencia", "intervalos", "umbral", "tempo")


def _zone_minutes(a: dict) -> Optional[list]:
    """Minutos en Z1..Z5 (zonas de FC de Garmin) o None si la actividad no los trae."""
    vals = [a.get(f"hrTimeInZone_{k}") for k in range(1, 6)]
    if not any(isinstance(v, (int, float)) and v > 0 for v in vals):
        return None
    return [round((v or 0) / 60.0, 1) if isinstance(v, (int, float)) else 0.0 for v in vals]


def _classify_run(a: dict, median_km: Optional[float]) -> dict:
    """Tipo de sesión de una carrera de la lista de actividades, con el motivo."""
    label = str(a.get("trainingEffectLabel") or "").upper()
    ana = a.get("anaerobicTrainingEffect")
    ana = ana if isinstance(ana, (int, float)) and not isinstance(ana, bool) else None
    z = _zone_minutes(a)
    mins = (a.get("duration") or 0) / 60.0
    km = (a.get("distance") or 0) / 1000.0
    z5 = z[4] if z else 0.0
    z45 = (z[3] + z[4]) if z else 0.0
    z345 = (z[2] + z[3] + z[4]) if z else 0.0
    if _is_race(a):
        kind, why = "competencia", "marcada como competencia"
    elif label in QUALITY_LABELS_HARD or (ana is not None and ana >= 2.0) or z5 >= QUALITY_Z5_MIN:
        kind = "intervalos"
        why = (f"beneficio {label}" if label in QUALITY_LABELS_HARD
               else f"efecto anaeróbico {ana}" if ana is not None and ana >= 2.0
               else f"{z5:.0f} min en Z5")
    elif label in QUALITY_LABELS_THRESHOLD or z45 >= QUALITY_Z4_MIN:
        kind = "umbral"
        why = (f"beneficio {label}" if label in QUALITY_LABELS_THRESHOLD
               else f"{z45:.0f} min en Z4-Z5")
    elif label == "TEMPO" or z345 >= QUALITY_Z3_MIN:
        kind = "tempo"
        why = "beneficio TEMPO" if label == "TEMPO" else f"{z345:.0f} min en Z3-Z5"
    else:
        kind = "suave"
        why = f"beneficio {label}" if label else "sin tiempo relevante en Z3-Z5"
    long_run = mins >= LONG_RUN_MIN or (
        median_km is not None and mins >= LONG_RUN_REL_MIN and km >= LONG_RUN_REL * median_km)
    return {"kind": kind, "long_run": long_run, "why": why, "zones_min": z,
            "quality": kind in QUALITY_KINDS}


def _quality_runs(acts: list) -> list[dict]:
    kms = sorted((a.get("distance") or 0) / 1000.0 for a in acts if a.get("distance"))
    median_km = kms[len(kms) // 2] if kms else None
    out = []
    for a in acts:
        c = _classify_run(a, median_km)
        out.append({"date": str(a.get("startTimeLocal") or "")[:10],
                    "activity_id": a.get("activityId"), "name": a.get("activityName"),
                    "distance_km": round((a.get("distance") or 0) / 1000.0, 2),
                    "duration_min": round((a.get("duration") or 0) / 60.0, 1),
                    "avg_pace_min_km": _pace(a.get("averageSpeed")),
                    "avg_hr": a.get("averageHR"),
                    "training_load": a.get("activityTrainingLoad"), **c})
    out.sort(key=lambda r: r["date"])
    return out


def _intensity_split(rows: list) -> Optional[dict]:
    easy = mod = hard = 0.0
    for r in rows:
        z = r.get("zones_min")
        if z:
            easy += z[0] + z[1]
            mod += z[2]
            hard += z[3] + z[4]
    total = easy + mod + hard
    if total <= 0:
        return None
    return {"easy_pct": round(easy / total * 100), "moderate_pct": round(mod / total * 100),
            "hard_pct": round(hard / total * 100), "minutes_with_hr": round(total)}


def _quality_weeks(rows: list) -> list[dict]:
    weeks: dict[str, list] = {}
    for r in rows:
        try:
            d = _date.fromisoformat(r["date"])
        except ValueError:
            continue
        monday = (d - timedelta(days=d.weekday())).isoformat()
        weeks.setdefault(monday, []).append(r)
    out = []
    for monday in sorted(weeks):
        rs = weeks[monday]
        kinds: dict[str, int] = {}
        for r in rs:
            if r["quality"]:
                kinds[r["kind"]] = kinds.get(r["kind"], 0) + 1
        out.append({"week_of": monday, "runs": len(rs),
                    "km": round(sum(r["distance_km"] for r in rs), 1),
                    "quality_sessions": sum(r["quality"] for r in rs),
                    "by_kind": kinds, "long_runs": sum(r["long_run"] for r in rs),
                    "intensity": _intensity_split(rs)})
    return out


def _hard_days(rows: list) -> list[str]:
    """Fechas con una sesión de calidad o una larga (varias carreras el mismo día = un día)."""
    return sorted({r["date"] for r in rows if r["quality"] or r["long_run"]})


def _back_to_back(days: list[str]) -> list[list[str]]:
    out = []
    for a, b in zip(days, days[1:]):
        try:
            if (_date.fromisoformat(b) - _date.fromisoformat(a)).days == 1:
                out.append([a, b])
        except ValueError:
            continue
    return out


@mcp.tool(name="garmin_quality_sessions",
          annotations={"title": "Sesiones de calidad", **_RO})
def garmin_quality_sessions(weeks: int = 8, include_easy: bool = False) -> dict:
    """Sesiones de calidad: clasifica tus carreras de las últimas weeks semanas (2 a 26) en
    competencia, intervalos, umbral, tempo o suave, y marca las largas, con el motivo de cada
    una (beneficio del Training Effect, efecto anaeróbico o minutos en tus zonas de FC de
    Garmin). Resume por semana: carreras, km, sesiones de calidad por tipo, largas y
    distribución de la intensidad (suave Z1-Z2, moderada Z3, dura Z4-Z5); y avisa de días
    duros seguidos y de cuántos días van desde la última sesión de calidad. La lista detallada
    trae solo calidad y largas salvo include_easy=true. Solo lectura.

    Referencia (no regla): 1-2 sesiones duras por semana en corredores recreativos y 2-3 en
    entrenados, con ~80 % del tiempo en suave (Seiler 2010; Stöggl y Sperlich 2014). Las 5
    zonas de Garmin llevadas a 3 bandas son una aproximación.
    """
    try:
        weeks = max(2, min(int(weeks), 26))
        end = _date.fromisoformat(_d(None))
        start = end - timedelta(days=end.weekday()) - timedelta(weeks=weeks - 1)
        acts = _call("get_activities_by_date", start.isoformat(), end.isoformat(),
                     "running") or []
        acts = [a for a in acts if (a.get("distance") or 0) > 0 or (a.get("duration") or 0) > 0]
        rows = _quality_runs(acts)
        hard = _hard_days(rows)
        last_q = max((r["date"] for r in rows if r["quality"]), default=None)
        n_weeks = (weeks - 1) + (end.weekday() + 1) / 7.0   # la semana en curso cuenta por días
        out = {"period": {"start": start.isoformat(), "end": end.isoformat(), "weeks": weeks},
               "runs": len(rows),
               "quality_sessions": sum(r["quality"] for r in rows),
               "quality_per_week": round(sum(r["quality"] for r in rows) / n_weeks, 1),
               "long_runs": sum(r["long_run"] for r in rows),
               "intensity": _intensity_split(rows),
               "weeks": _quality_weeks(rows),
               "back_to_back_hard_days": _back_to_back(hard),
               "last_quality_session": last_q,
               "days_since_quality": ((end - _date.fromisoformat(last_q)).days
                                      if last_q else None),
               "sessions": [{k: v for k, v in r.items() if k != "quality"}
                            for r in rows if include_easy or r["quality"] or r["long_run"]],
               "note": ("Clasificación automática con datos de Garmin, no con el plan: una "
                        "sesión con cuestas o calor puede subir de tipo. Referencia: 1-2 "
                        "sesiones duras por semana (recreativo) o 2-3 (entrenado) y ~80 % del "
                        "tiempo en suave (Seiler 2010; "
                        "Stöggl y Sperlich 2014). Las zonas de 5 a 3 bandas son una "
                        "aproximación. Indicador de entrenamiento, no un dispositivo médico.")}
        if not any(r.get("zones_min") for r in rows):
            out["zones_note"] = ("Garmin no trajo tiempo en zonas en la lista de actividades; "
                                 "la clasificación usa solo el Training Effect.")
        return out
    except Exception as e:  # noqa: BLE001
        return _err(e)


# --------------------------------------------------------------------------- #
# Herramientas — VO2max efectivo y predicción de carreras (LECTURA)
# --------------------------------------------------------------------------- #
# VO2max efectivo de cada carrera con su ritmo y su FC media, como Runalyze:
#   VO2 del ritmo (ml/kg/min) = -4,60 + 0,182258·v + 0,000104·v²   (v en m/min;
#       Daniels y Gilbert 1979)
#   % del VO2max = (%FCmáx - 37,182) / 0,6463                       (Swain 1994)
#   VO2max efectivo = VO2 del ritmo / % del VO2max
# Ritmo ajustado por pendiente (GAP de Garmin) cuando lo hay. FC máxima: la que usan tus zonas
# de Garmin. Forma actual: media de los últimos 30 días ponderada por duración. Con
# competencias marcadas en Garmin se calibra con un factor (VDOT de la mejor competencia /
# su VO2max efectivo), como el factor de corrección de Runalyze; sin ellas el factor es 1.
# Predicción: el tiempo t en que VO2 del ritmo = VDOT · %sostenible(t), con
#   %sostenible(t) = 0,8 + 0,1894393·e^(-0,012778·t) + 0,2989558·e^(-0,1932605·t)  (t en min).
# Forma de maratón (como Runalyze, BasicEndurance.php y Prognosis/VO2max.php): km por semana de
# los últimos 182 días frente a VO2^1,135, y tiradas largas de más de 13 km de los últimos 70
# días (puntos = (2 - 2·días/70)·((km - 13) / (12·ln(VO2/4) - 13))²), ponderados 0,67 y 0,33.
# Cada distancia pide distancia_km^1,23 % (maratón 100 %, media 42,5 %); si falta, la
# predicción usa VO2 · min(1; 0,6 + 0,4·max(0; 1 - (pedida - forma)/100)).
VO2_MIN_MIN = 20.0          # carreras de 20 min o más
VO2_MIN_HR_PCT = 65.0       # con FC media de al menos el 65 % de la máxima (por debajo Swain
                            # exagera el VO2max)
VO2_SHAPE_DAYS = 30
VO2_RANGE = (20.0, 90.0)    # fuera de esto es un error de datos
RACE_DISTANCES = ((5000, "5 km"), (10000, "10 km"), (21097.5, "Media maratón"),
                  (42195, "Maratón"))


SHAPE_WEEK_DAYS = 182
SHAPE_LONG_DAYS = 70
SHAPE_LONG_MIN_KM = 13.0
SHAPE_W_WEEK, SHAPE_W_LONG = 0.67, 0.33


def _marathon_shape(acts: list, vo2: float, end: _date) -> dict:
    """Forma de maratón de Runalyze (%) con las carreras de `acts` (cinta incluida)."""
    v = max(float(vo2), 25.0)
    target_week = v ** 1.135
    target_long = math.log(v / 4) * 12                 # km de la tirada larga de referencia
    tl = target_long - SHAPE_LONG_MIN_KM
    km, pts, longs = 0.0, 0.0, 0
    for a in acts:
        kind = (a.get("activityType") or {}).get("typeKey") or ""
        if "run" not in kind:
            continue
        try:
            day = _date.fromisoformat(str(a.get("startTimeLocal") or "")[:10])
        except ValueError:
            continue
        ago = (end - day).days
        dist = (a.get("distance") or 0) / 1000.0
        if ago < 0:
            continue
        if ago < SHAPE_WEEK_DAYS:
            km += dist
        if ago < SHAPE_LONG_DAYS and dist > SHAPE_LONG_MIN_KM:
            longs += 1
            pts += (2 - 2 / SHAPE_LONG_DAYS * ago) * (dist - SHAPE_LONG_MIN_KM) ** 2 / tl ** 2
    week_pct = km * 7 / SHAPE_WEEK_DAYS / target_week
    long_pct = pts * 7 / SHAPE_LONG_DAYS
    return {"percent": round(100 * (SHAPE_W_WEEK * week_pct + SHAPE_W_LONG * long_pct)),
            "week_km_avg": round(km * 7 / SHAPE_WEEK_DAYS, 1),
            "target_week_km": round(target_week), "long_runs_70d": longs,
            "target_long_run_km": round(target_long),
            "week_part_pct": round(100 * week_pct), "long_part_pct": round(100 * long_pct)}


def _shape_factor(distance_km: float, shape_pct: float) -> float:
    required = distance_km ** 1.23
    return min(1.0, 0.6 + 0.4 * max(0.0, 1 - (required - shape_pct) / 100.0))


def _vo2_of_speed(v_m_min: float) -> float:
    return -4.60 + 0.182258 * v_m_min + 0.000104 * v_m_min ** 2


def _sustainable(t_min: float) -> float:
    return (0.8 + 0.1894393 * math.exp(-0.012778 * t_min)
            + 0.2989558 * math.exp(-0.1932605 * t_min))


def _vdot_from_race(meters: float, seconds: float) -> Optional[float]:
    if not meters or not seconds or seconds <= 0:
        return None
    t = seconds / 60.0
    return _vo2_of_speed(meters / t) / _sustainable(t)


def _race_time(vdot: float, meters: float) -> Optional[float]:
    """Segundos para correr `meters` con ese VDOT (bisección; la función es monótona)."""
    if not vdot or vdot <= 0:
        return None
    lo, hi = 1.0, 2000.0                      # minutos
    f = lambda t: _vo2_of_speed(meters / t) - vdot * _sustainable(t)  # noqa: E731
    if f(lo) < 0 or f(hi) > 0:
        return None
    for _ in range(60):
        mid = (lo + hi) / 2
        if f(mid) > 0:
            lo = mid
        else:
            hi = mid
    return round(hi * 60, 1)


def _effective_vo2(speed_mps: Optional[float], avg_hr: Optional[float],
                   max_hr: Optional[float]) -> Optional[float]:
    if not speed_mps or not avg_hr or not max_hr or speed_mps <= 0:
        return None
    hr_pct = avg_hr / max_hr * 100
    if hr_pct < VO2_MIN_HR_PCT or hr_pct > 100:
        return None
    vo2_pct = (hr_pct - 37.182) / 0.6463
    if vo2_pct <= 0:
        return None
    val = _vo2_of_speed(speed_mps * 60) / (vo2_pct / 100)
    return round(val, 1) if VO2_RANGE[0] <= val <= VO2_RANGE[1] else None


def _run_max_hr() -> tuple[Optional[float], str]:
    """FC máxima de las zonas de carrera de Garmin (o de las generales)."""
    try:
        zones = _call("get_heart_rate_zones") or []
        zones = zones if isinstance(zones, list) else [zones]
        for sport in ("RUNNING", "DEFAULT"):
            z = _zone_entry(zones, sport)
            if z and _num(z.get("maxHeartRateUsed")):
                return float(z["maxHeartRateUsed"]), f"zonas de Garmin ({sport.lower()})"
    except Exception:  # noqa: BLE001
        pass
    return None, "sin FC máxima en Garmin"


def _vo2_rows(acts: list, max_hr: float) -> list[dict]:
    rows = []
    for a in acts:
        if ((a.get("activityType") or {}).get("typeKey")) not in POWER_RUN_TYPES:
            continue
        mins = (a.get("duration") or 0) / 60.0
        if mins < VO2_MIN_MIN:
            continue
        gap = a.get("avgGradeAdjustedSpeed")
        speed = gap if isinstance(gap, (int, float)) and gap > 0 else a.get("averageSpeed")
        eff = _effective_vo2(speed, a.get("averageHR"), max_hr)
        if eff is None:
            continue
        rows.append({"date": str(a.get("startTimeLocal") or "")[:10],
                     "activity_id": str(a.get("activityId")), "name": a.get("activityName"),
                     "minutes": round(mins, 1), "vo2max_eff": eff,
                     "pace_used": _pace(speed), "grade_adjusted": speed is gap,
                     "avg_hr": a.get("averageHR"), "race": _is_race(a),
                     "distance_m": a.get("distance"), "duration_s": a.get("duration"),
                     "garmin_vo2max": a.get("vO2MaxValue")})
    rows.sort(key=lambda r: r["date"])
    return rows


def _shape(rows: list, day: _date, days: int = VO2_SHAPE_DAYS) -> Optional[float]:
    start = (day - timedelta(days=days - 1)).isoformat()
    win = [r for r in rows if start <= r["date"] <= day.isoformat()]
    w = sum(r["minutes"] for r in win)
    return round(sum(r["vo2max_eff"] * r["minutes"] for r in win) / w, 1) if w else None


def _race_factor(rows: list) -> Optional[dict]:
    best = None
    for r in rows:
        if not r["race"]:
            continue
        vd = _vdot_from_race(r["distance_m"], r["duration_s"])
        if vd and (best is None or vd > best["vdot"]):
            best = {"vdot": round(vd, 1), "factor": round(vd / r["vo2max_eff"], 3),
                    "date": r["date"], "name": r["name"]}
    return best


@_bg_tool(name="garmin_effective_vo2max",
          annotations={"title": "VO2max efectivo y predicción de carreras", **_RO})
def garmin_effective_vo2max(days: int = 180) -> dict:
    """VO2max efectivo (como Runalyze): uno por carrera con su ritmo ajustado por pendiente y
    su FC media frente a tu FC máxima de Garmin, tu forma actual (media de 30 días ponderada
    por duración), su tendencia semanal en el periodo (days: 42 a 730), el VO2max de Garmin
    para comparar y la predicción de 5 km, 10 km, media y maratón, corregida como Runalyze
    con tu forma de maratón (km por semana de 6 meses y tiradas largas de 10 semanas; también
    la predicción sin corregir). Si marcaste competencias en Garmin, se calibra con la mejor. Solo carreras de 20 min o más con FC media de al
    menos el 65 % de la máxima; la cinta queda fuera. Solo lectura.

    Fórmulas de Daniels y Gilbert (1979) y Swain (1994). El calor, la deshidratación y la
    altitud suben la FC y bajan el valor: compara contigo mismo en condiciones parecidas. La
    predicción vale para la altitud a la que entrenas.
    """
    try:
        days = max(42, min(int(days), 730))
        end = _date.fromisoformat(_d(None))
        start = end - timedelta(days=days + VO2_SHAPE_DAYS)
        max_hr, hr_src = _run_max_hr()
        if not max_hr:
            return {"error": "No encontré tu FC máxima en las zonas de Garmin; sin ella no se "
                             "puede calcular el VO2max efectivo."}
        fetch_from = min(start, end - timedelta(days=SHAPE_WEEK_DAYS))   # forma de maratón
        acts = _call("get_activities_by_date", fetch_from.isoformat(), end.isoformat(),
                     "running") or []
        rows = _vo2_rows([a for a in acts
                          if str(a.get("startTimeLocal") or "")[:10] >= start.isoformat()],
                         max_hr)
        cal = _race_factor(rows)
        factor = cal["factor"] if cal else 1.0
        shape_raw = _shape(rows, end)
        shape = round(shape_raw * factor, 1) if shape_raw else None
        trend = []
        d = end
        period_start = end - timedelta(days=days)
        while d >= period_start:
            s = _shape(rows, d)
            garmin = [r["garmin_vo2max"] for r in rows
                      if r["garmin_vo2max"] and r["date"] <= d.isoformat()]
            trend.append({"week_ending": d.isoformat(),
                          "vo2max_eff": round(s * factor, 1) if s else None,
                          "garmin_vo2max": garmin[-1] if garmin else None})
            d -= timedelta(days=7)
        trend.reverse()
        mshape = _marathon_shape(acts, shape, end) if shape else None
        preds = []
        for meters, label in RACE_DISTANCES:
            raw = _race_time(shape, meters) if shape else None
            f = _shape_factor(meters / 1000, mshape["percent"]) if mshape else 1.0
            secs = _race_time(shape * f, meters) if shape else None
            preds.append({"distance": label, "time": _clock(secs), "seconds": secs,
                          "pace_min_km": _pace(meters / secs) if secs else None,
                          "required_shape_pct": round((meters / 1000) ** 1.23),
                          "vo2_factor": round(f, 3),
                          "time_without_shape": _clock(raw), "seconds_without_shape": raw})
        in_period = [r for r in rows if r["date"] >= period_start.isoformat()]
        return {"period": {"start": period_start.isoformat(), "end": end.isoformat()},
                "max_hr": max_hr, "max_hr_source": hr_src,
                "vo2max_eff_now": shape, "runs_last_30_days":
                    sum(1 for r in rows if r["date"] >= (end - timedelta(days=29)).isoformat()),
                "calibration": cal or {"factor": 1.0, "note": (
                    "Sin competencias marcadas en Garmin: factor 1. Marca tus carreras como "
                    "competencia (garmin_update_activity) para calibrar.")},
                "garmin_vo2max_latest": next((r["garmin_vo2max"] for r in reversed(rows)
                                              if r["garmin_vo2max"]), None),
                "marathon_shape": mshape,
                "race_predictions": preds,
                "weekly_trend": trend,
                "runs": [{k: v for k, v in r.items() if k not in ("distance_m", "duration_s")}
                         for r in in_period],
                "note": ("VO2max efectivo: ritmo (ajustado por pendiente) frente a tu FC media "
                         "(Daniels y Gilbert 1979; Swain 1994), como Runalyze. Calor, "
                         "deshidratación, fatiga y altitud suben la FC y bajan el valor: mira "
                         "la tendencia, no una carrera suelta. La predicción vale para la "
                         "altitud a la que entrenas y, como en Runalyze, se corrige con tu "
                         "forma de maratón (km por semana y tiradas largas): cada distancia "
                         "pide distancia^1,23 % (media 42,5 %, maratón 100 %); "
                         "time_without_shape es la predicción sin esa corrección. Indicador "
                         "de entrenamiento, no un dispositivo médico.")}
    except Exception as e:  # noqa: BLE001
        return _err(e)


# --------------------------------------------------------------------------- #
# Herramientas — viento y clima por km, y plan frente a lo hecho (LECTURA)
# --------------------------------------------------------------------------- #
# Viento por km: la serie GPS de la carrera se corta en kilómetros; en cada uno, el rumbo de
# cada tramo se compara con el viento horario de Open-Meteo (a 10 m, en el centro del
# recorrido redondeado a ~1 km) para sacar viento de frente (+) o a favor (−) y lateral,
# ponderados por la longitud de cada tramo, más temperatura, humedad y punto de rocío a esa
# hora. La respuesta no lleva coordenadas. El viento a la altura del corredor es menor que a
# 10 m (en ciudad, más o menos la mitad o dos tercios).
RUN_WX_HOURLY = ("temperature_2m", "relative_humidity_2m", "dew_point_2m",
                 "apparent_temperature", "wind_speed_10m", "wind_direction_10m",
                 "wind_gusts_10m")
HEADWIND_FLAG_KMH = 10.0


def _bearing_deg(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Rumbo de 1 a 2 en grados (0 = norte, 90 = este)."""
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dl = math.radians(lon2 - lon1)
    y = math.sin(dl) * math.cos(p2)
    x = math.cos(p1) * math.sin(p2) - math.sin(p1) * math.cos(p2) * math.cos(dl)
    return (math.degrees(math.atan2(y, x)) + 360) % 360


def _wind_parts(heading: float, wind_from: float, speed: float) -> tuple[float, float]:
    """(de frente, lateral) en km/h para un rumbo; de frente < 0 es viento a favor."""
    rel = math.radians(wind_from - heading)        # 0 = el viento viene de donde vas
    return speed * math.cos(rel), abs(speed * math.sin(rel))


def _hourly_at(h: dict, key: str, epoch: float) -> Optional[float]:
    """Valor horario interpolado linealmente en `epoch` (dirección: por vectores)."""
    times, vals = h.get("time") or [], h.get(key) or []
    if not times or not vals:
        return None
    if epoch <= times[0] or epoch >= times[-1]:
        i = 0 if epoch <= times[0] else len(times) - 1
        return vals[i] if i < len(vals) and abs(times[i] - epoch) <= 3600 else None
    j = next(k for k in range(1, len(times)) if times[k] >= epoch)
    a, b = vals[j - 1], vals[j]
    if a is None or b is None:
        return a if b is None else b
    f = (epoch - times[j - 1]) / max(times[j] - times[j - 1], 1)
    if key == "wind_direction_10m":
        x = (1 - f) * math.cos(math.radians(a)) + f * math.cos(math.radians(b))
        y = (1 - f) * math.sin(math.radians(a)) + f * math.sin(math.radians(b))
        return round((math.degrees(math.atan2(y, x)) + 360) % 360)
    return round(a + (b - a) * f, 1)


PAUSE_GAP_S = 30.0          # sin el tiempo de reloj de Garmin, un salto mayor es una pausa
PARTIAL_KM_M = 990          # un km con menos metros es el pedazo final


def _km_splits_with_heading(pts: list, total_m: Optional[float] = None) -> list[dict]:
    """Corta la serie en kilómetros con los tramos (rumbo, metros) de cada uno.

    La distancia de cada tramo sale de la distancia acumulada de Garmin (la misma de los
    splits del reloj); sin ella, del GPS escalado a total_m. El tiempo de cada km es el del
    reloj corriendo (sumDuration de Garmin); sin él, el de las marcas de hora sin las pausas.
    t0 y t1 (hora real) solo sirven para buscar el clima de ese momento."""
    gaps = sorted(b["ts"] - a["ts"] for a, b in zip(pts, pts[1:])
                  if a.get("ts") and b.get("ts") and 0 < b["ts"] - a["ts"] <= PAUSE_GAP_S)
    typical = gaps[len(gaps) // 2] if gaps else 0.0     # la muestra que sigue a una pausa
    steps = []
    for a, b in zip(pts, pts[1:]):
        g = _haversine_km(a["lat"], a["lon"], b["lat"], b["lon"]) * 1000
        if a.get("dist") is not None and b.get("dist") is not None:
            d = b["dist"] - a["dist"]
            if d < 0 or d > 400:
                continue
        else:
            if g <= 0 or g > 200:                    # muestra repetida o salto del GPS
                continue
            d = g
        if a.get("tt") is not None and b.get("tt") is not None:
            dt = max(b["tt"] - a["tt"], 0.0)
        elif a.get("ts") and b.get("ts"):
            dt = b["ts"] - a["ts"]
            dt = typical if dt < 0 or dt > PAUSE_GAP_S else dt
        else:
            dt = None
        steps.append((a, b, g, d, dt))
    if not steps:
        return []
    have_dist = all(a.get("dist") is not None for a, *_ in steps)
    gps_total = sum(st[3] for st in steps)
    scale = (total_m / gps_total) if (not have_dist and total_m and gps_total) else 1.0
    out, cur, cum = [], None, 0.0
    for a, b, g, d, dt in steps:
        d *= scale
        k = int(cum // 1000)
        if cur is None or cur["k"] != k:
            cur = {"k": k, "segs": [], "t0": a.get("ts"), "t1": b.get("ts"), "m": 0.0,
                   "secs": 0.0, "timed": True, "hr": []}
            out.append(cur)
        if 0 < g <= 200 and d > 0:
            cur["segs"].append((_bearing_deg(a["lat"], a["lon"], b["lat"], b["lon"]), d))
        cur["m"] += d
        if dt is None:
            cur["timed"] = False
        else:
            cur["secs"] += dt
        cur["t1"] = b.get("ts")
        if b.get("hr"):
            cur["hr"].append(b["hr"])
        cum += d
    return [s for s in out if s["m"] >= 300]        # el pedazo final muy corto no cuenta


def _dew_point(t: Optional[float], rh: Optional[float]) -> Optional[float]:
    if t is None or not rh:
        return None
    g = math.log(rh / 100) + 17.62 * t / (243.12 + t)   # Magnus
    return round(243.12 * g / (17.62 - g), 1)


@_bg_tool(name="garmin_run_weather",
          annotations={"title": "Viento y clima por km de una carrera", **_RO})
def garmin_run_weather(activity_id: str) -> dict:
    """Viento y clima kilómetro a kilómetro de una carrera con GPS: en cada km, el viento de
    frente (positivo) o a favor (negativo) y lateral según tu rumbo, la temperatura, la
    humedad y el punto de rocío a esa hora, más tu ritmo y FC media de ese km. Clima horario
    de Open-Meteo (a 10 m; a tu altura el viento es menor), sin coordenadas en la respuesta.
    Los km se cortan con la distancia de Garmin y el ritmo usa el tiempo con el reloj
    corriendo (sin pausas), como los splits del reloj; el último tramo trae partial=true.
    Sirve para explicar un km lento o una FC alta; no corrige el ritmo. Solo lectura."""
    try:
        aid = str(activity_id).strip()
        if not aid.isdigit():
            return {"error": "activity_id debe ser el número de la actividad."}
        details = _call("get_activity_details", aid, 2000, 0) or {}
        pts = _points_from_details(details)
        if len(pts) < 10 or not any(p.get("ts") for p in pts):
            return {"error": "Esta actividad no tiene GPS con hora (¿cinta o interior?)."}
        total_m = None
        if not all(p.get("dist") is not None for p in pts):
            try:
                a = _call("get_activity", aid) or {}
                total_m = ({**a, **(a.get("summaryDTO") or {})}).get("distance")
            except Exception:  # noqa: BLE001
                total_m = None
        kms = _km_splits_with_heading(pts, total_m)
        if not kms:
            return {"error": "El recorrido con GPS es demasiado corto."}
        ts = [p["ts"] for p in pts if p.get("ts")]
        clat = sum(p["lat"] for p in pts) / len(pts)
        clon = sum(p["lon"] for p in pts) / len(pts)
        source, notes = "open-meteo", []
        try:
            data, endpoint = _om_fetch(clat, clon, min(ts), max(ts), hourly=RUN_WX_HOURLY)
            h = data.get("hourly") or {}
        except (urllib.error.URLError, TimeoutError, ValueError, OSError) as e:
            # Respaldo: la observación de la estación que Garmin asignó a la actividad, la
            # misma para toda la carrera.
            try:
                gw = _call("get_activity_weather", aid) or {}
            except Exception:  # noqa: BLE001
                gw = {}
            if not isinstance(gw, dict) or gw.get("windDirection") is None:
                return {"error": f"Open-Meteo no respondió ({type(e).__name__}: "
                                 f"{_scrub(e)[:120]}) y Garmin no trae viento para esta "
                                 "actividad."}
            source, endpoint = "garmin_station", None
            span = [min(ts) - 1800, max(ts) + 1800]
            t_c, dp_c = _f_to_c(gw.get("temp")), _f_to_c(gw.get("dewPoint"))
            h = {"time": span, "wind_direction_10m": [gw.get("windDirection")] * 2,
                 "wind_speed_10m": [gw.get("windSpeed")] * 2, "temperature_2m": [t_c] * 2,
                 "relative_humidity_2m": [gw.get("relativeHumidity")] * 2,
                 "dew_point_2m": [dp_c] * 2, "apparent_temperature": [_f_to_c(
                     gw.get("apparentTemp"))] * 2, "wind_gusts_10m": [None] * 2}
            notes.append("Open-Meteo no respondió: uso la estación que Garmin asignó a la "
                         "actividad (un solo dato para toda la carrera, a veces lejos). El "
                         "viento va en la unidad de Garmin, sin documentar: mira el signo "
                         "(de frente o a favor) más que el número.")
        rows = []
        for s in kms:
            mid = ((s["t0"] or 0) + (s["t1"] or 0)) / 2 if s["t0"] and s["t1"] else None
            wfrom = _hourly_at(h, "wind_direction_10m", mid) if mid else None
            wspd = _hourly_at(h, "wind_speed_10m", mid) if mid else None
            head = cross = None
            if wfrom is not None and wspd is not None:
                parts = [(_wind_parts(b, wfrom, wspd), m) for b, m in s["segs"]]
                seg_m = sum(m for _, m in parts)
                if seg_m:
                    head = round(sum(p[0] * m for p, m in parts) / seg_m, 1)
                    cross = round(sum(p[1] * m for p, m in parts) / seg_m, 1)
            secs = s["secs"] if s["timed"] and s["secs"] > 0 else None
            t = _hourly_at(h, "temperature_2m", mid) if mid else None
            rh = _hourly_at(h, "relative_humidity_2m", mid) if mid else None
            dp = _hourly_at(h, "dew_point_2m", mid) if mid else None
            rows.append({"km": s["k"] + 1, "meters": round(s["m"]),
                         "partial": s["m"] < PARTIAL_KM_M,
                         "pace_min_km": _pace(s["m"] / secs) if secs else None,
                         "avg_hr": round(sum(s["hr"]) / len(s["hr"])) if s["hr"] else None,
                         "headwind_kmh": head, "crosswind_kmh": cross,
                         "wind_kmh": wspd, "wind_from_deg": wfrom,
                         "gust_kmh": _hourly_at(h, "wind_gusts_10m", mid) if mid else None,
                         "temp_c": t, "rh_pct": rh,
                         "dew_point_c": dp if dp is not None else _dew_point(t, rh),
                         "apparent_temp_c": _hourly_at(h, "apparent_temperature", mid)
                         if mid else None})
        heads = [r for r in rows if r["headwind_kmh"] is not None]
        temps = [r["temp_c"] for r in rows if r["temp_c"] is not None]
        dps = [r["dew_point_c"] for r in rows if r["dew_point_c"] is not None]
        worst = max(heads, key=lambda r: r["headwind_kmh"]) if heads else None
        if worst and source == "open-meteo" and worst["headwind_kmh"] >= HEADWIND_FLAG_KMH:
            notes.append(f"Viento de frente fuerte en el km {worst['km']} "
                         f"({worst['headwind_kmh']:g} km/h a 10 m): ese km puede salir "
                         "más lento o con más FC sin que sea la forma.")
        if temps and max(temps) >= 22 or dps and max(dps) >= 16:
            notes.append("Calor o humedad altos: la FC sube a igual ritmo y el VO2máx "
                         "efectivo de esta carrera sale más bajo; compárala con días "
                         "parecidos.")
        return {"activity_id": aid, "source": source, "endpoint": endpoint,
                "kms": rows,
                "summary": {
                    "temp_c": [min(temps), max(temps)] if temps else None,
                    "dew_point_c_max": max(dps) if dps else None,
                    "headwind_avg_kmh": round(sum(r["headwind_kmh"] for r in heads)
                                              / len(heads), 1) if heads else None,
                    "km_most_headwind": worst["km"] if worst else None,
                    "km_most_tailwind": min(heads, key=lambda r: r["headwind_kmh"])["km"]
                    if heads else None},
                "units": {"wind": "km/h a 10 m; de frente > 0, a favor < 0",
                          "temp": "°C", "rh": "%"},
                "notes": notes}
    except Exception as e:  # noqa: BLE001
        return _err(e)


# Plan frente a lo hecho: el entrenamiento agendado ese día (pasos con su duración o
# distancia y su objetivo de ritmo o FC) frente a los bloques que el reloj grabó al seguirlo
# (splits tipados INTERVAL_*), en orden. Las repeticiones se despliegan.
HR_TOLERANCE_BPM = 2        # la FC media de un bloque a 1-2 lpm del límite cuenta en el objetivo
LONGER_PCT, SHORTER_PCT = 120, 80   # duración o distancia hecha frente a la planeada
# Techo de FC en un paso de trabajo (solo límite superior, típico de un Z2 o un largo): se
# juzga por el tiempo por encima del techo + 2 lpm (el mismo margen de la media; 1-2 lpm es
# ruido del sensor), no por la media, que puede quedar bajo el techo aunque haya muchos
# minutos por encima. Hasta un 10 % del bloque así (cuestas, deriva al final) sigue en el
# objetivo: regla práctica de entrenador, no un umbral validado. El calentamiento y la vuelta
# a la calma siguen con la media: ahí la FC sube o baja a propósito.
HR_CEILING_MAX_PCT = 10
HR_SAMPLE_MAX_GAP_S = 30    # un salto mayor entre muestras es una pausa: no cuenta


def _hr_samples(details: dict) -> list[tuple[float, float]]:
    """(hora epoch, FC) de get_activity_details, en orden, solo muestras con ambas."""
    try:
        hr, _, _, _, t_abs, _ = _extract_series(details or {})
    except Exception:  # noqa: BLE001
        return []
    if not hr or not t_abs:
        return []
    pts = [(float(t), float(h)) for t, h in zip(t_abs, hr)
           if isinstance(t, (int, float)) and isinstance(h, (int, float)) and h > 0]
    pts.sort()
    return pts


def _hr_time(samples: list, start: Optional[float], end: Optional[float],
             lo: Optional[float], hi: Optional[float]) -> Optional[dict]:
    """Minutos y % del bloque (con el reloj corriendo) por encima de hi y por debajo de lo,
    con el margen de HR_TOLERANCE_BPM.

    Cada muestra pesa el tiempo hasta la siguiente; los saltos de más de 30 s (pausas) no
    cuentan."""
    if not samples or start is None or end is None or end <= start:
        return None
    win = [(t, h) for t, h in samples if start <= t <= end]
    if len(win) < 10:
        return None
    total = above = below = 0.0
    for (t, h), (t2, _) in zip(win, win[1:]):
        dt = t2 - t
        if dt <= 0 or dt > HR_SAMPLE_MAX_GAP_S:
            continue
        total += dt
        if hi and h > hi + HR_TOLERANCE_BPM:
            above += dt
        if lo and h < lo - HR_TOLERANCE_BPM:
            below += dt
    if total < 60:
        return None
    out = {"minutes": round(total / 60, 1)}
    if hi:
        out.update(above_min=round(above / 60, 1), above_pct=round(above / total * 100))
    if lo:
        out.update(below_min=round(below / 60, 1), below_pct=round(below / total * 100))
    return out

_STEP_TO_BLOCK = {"warmup": "INTERVAL_WARMUP", "interval": "INTERVAL_ACTIVE",
                  "active": "INTERVAL_ACTIVE", "recovery": "INTERVAL_RECOVERY",
                  "rest": "INTERVAL_REST", "cooldown": "INTERVAL_COOLDOWN",
                  "other": "INTERVAL_ACTIVE"}


def _flat_steps(steps: list) -> list[dict]:
    out = []
    for st in sorted(steps or [], key=lambda x: x.get("stepOrder") or 0):
        if st.get("type") == "RepeatGroupDTO" or st.get("numberOfIterations"):
            for _ in range(int(st.get("numberOfIterations") or 1)):
                out += _flat_steps(st.get("workoutSteps") or [])
        else:
            out.append(st)
    return out


def _planned_step(st: dict) -> dict:
    kind = ((st.get("stepType") or {}).get("stepTypeKey") or "other").lower()
    end = ((st.get("endCondition") or {}).get("conditionTypeKey") or "").lower()
    val = st.get("endConditionValue")
    tkey = ((st.get("targetType") or {}).get("workoutTargetTypeKey") or "").lower()
    lo, hi = st.get("targetValueOne"), st.get("targetValueTwo")
    p = {"kind": kind, "end": end,
         "minutes": round(val / 60, 1) if end == "time" and val else None,
         "km": round(val / 1000, 2) if end == "distance" and val else None,
         "target": None}
    if tkey == "pace.zone" and lo and hi:
        p["target"] = {"type": "pace", "slow": _pace(min(lo, hi)), "fast": _pace(max(lo, hi)),
                       "lo_mps": min(lo, hi), "hi_mps": max(lo, hi)}
    elif tkey == "heart.rate.zone" and lo and hi:
        low = round(min(lo, hi))
        # Un piso de 80 lpm o menos es un techo de FC (así se crean los techos en Garmin).
        p["target"] = {"type": "hr", "low": low if low > 80 else None,
                       "high": round(max(lo, hi))}
    elif tkey == "heart.rate.zone" and st.get("zoneNumber"):
        p["target"] = {"type": "hr_zone", "zone": st.get("zoneNumber")}
    return p


def _check_step(p: dict, b: dict, floors: Optional[list],
                samples: Optional[list] = None) -> dict:
    dist, dur = b.get("distance") or 0, b.get("duration") or 0
    speed = dist / dur if dist and dur else None
    hr = b.get("averageHR")
    r = {"planned": {k: v for k, v in p.items() if k not in ("target",) and v is not None},
         "done": {"minutes": round(dur / 60, 1) if dur else None,
                  "km": round(dist / 1000, 2) if dist else None,
                  "pace_min_km": _pace(speed) if speed else None,
                  "avg_hr": round(hr) if hr else None},
         "target": None, "result": "sin objetivo"}
    t = p.get("target")
    if t:
        r["target"] = {k: v for k, v in t.items() if not k.endswith("_mps") and v is not None}
        if t["type"] == "pace" and speed:
            if speed < t["lo_mps"]:
                r["result"] = "más lento"
                r["off_s_km"] = round(1000 / speed - 1000 / t["lo_mps"])
            elif speed > t["hi_mps"]:
                r["result"] = "más rápido"
                r["off_s_km"] = round(1000 / speed - 1000 / t["hi_mps"])
            else:
                r["result"] = "en el objetivo"
        elif t["type"] in ("hr", "hr_zone") and hr:
            lo, hi = (t.get("low"), t.get("high"))
            if t["type"] == "hr_zone" and floors:
                z = int(t["zone"])
                lo = floors[z - 1] if 0 < z <= len(floors) else None
                hi = floors[z] - 1 if z < len(floors) else None
            ht = _hr_time(samples or [], _gmt_s(b.get("startTimeGMT")),
                          _gmt_s(b.get("endTimeGMT")), lo, hi)
            if ht:
                r["hr_time"] = ht
            work_step = p.get("kind") in ("interval", "active", "other")
            ceiling = work_step and t["type"] == "hr" and hi and not lo
            if ceiling and ht and "above_pct" in ht:
                # Techo en un paso de trabajo: manda el tiempo por encima, no la media.
                r["result"] = ("FC por encima" if ht["above_pct"] > HR_CEILING_MAX_PCT
                               else "en el objetivo")
                if hr > hi:
                    r["off_bpm"] = round(hr - hi)
                r["judged_by"] = "tiempo sobre el techo"
            elif lo and hr < lo - HR_TOLERANCE_BPM:
                r["result"] = "FC por debajo"
                r["off_bpm"] = round(hr - lo)
            elif hi and hr > hi + HR_TOLERANCE_BPM:
                r["result"] = "FC por encima"
                r["off_bpm"] = round(hr - hi)
            else:
                r["result"] = "en el objetivo"
                if (lo and hr < lo) or (hi and hr > hi):
                    r["off_bpm"] = round(hr - lo) if lo and hr < lo else round(hr - hi)
                    r["within_tolerance"] = True
    pct = None
    if p.get("minutes") and dur:
        r["duration_pct"] = pct = round(dur / 60 / p["minutes"] * 100)
    if p.get("km") and dist:
        r["distance_pct"] = pct = round(dist / 1000 / p["km"] * 100)
    if pct is not None and pct > LONGER_PCT:
        r["length"] = "más largo"
    elif pct is not None and pct < SHORTER_PCT:
        r["length"] = "más corto"
    return r


@_bg_tool(name="garmin_plan_vs_actual",
          annotations={"title": "Plan frente a lo hecho", **_RO})
def garmin_plan_vs_actual(date: Optional[str] = None,
                          activity_id: Optional[str] = None) -> dict:
    """Compara el entrenamiento agendado en tu calendario de Garmin con lo que corriste ese
    día: paso a paso (calentamiento, series, recuperaciones, vuelta a la calma), lo planeado
    (minutos o km y objetivo de ritmo o FC) frente a lo hecho (bloque que grabó el reloj al
    seguir el entrenamiento), con "en el objetivo", "más rápido", "más lento" o FC fuera (FC
    media con 2 lpm de tolerancia; un paso con solo techo de FC se juzga por el tiempo por
    encima del techo + 2 lpm en los pasos de trabajo, hasta un 10 % en el objetivo, con
    hr_time: minutos y % sobre el techo o bajo el piso), "más largo" o "más corto" si la duración se aparta más de un 20 %, y
    un resumen con el % de pasos de trabajo en el objetivo. date (ISO, por defecto hoy) o
    activity_id. Si corriste sin seguir el entrenamiento en el reloj no hay bloques: compara
    solo el total. Solo lectura."""
    try:
        act = None
        if activity_id:
            aid = str(activity_id).strip()
            if not aid.isdigit():
                return {"error": "activity_id debe ser el número de la actividad."}
            act = _call("get_activity", aid) or {}
            summ = {**act, **(act.get("summaryDTO") or {})}
            day = str(summ.get("startTimeLocal") or "")[:10]
            if not day:
                return {"error": "No encontré la fecha de esa actividad."}
        else:
            day = _iso(date).isoformat() if date else _d(None)
        d = _date.fromisoformat(day)
        planned = []
        for it in (_call("get_scheduled_workouts", d.year, d.month) or {}).get(
                "calendarItems") or []:
            if it.get("itemType") == "workout" and (it.get("date") or "")[:10] == day:
                planned.append(it)
        planned = list({it.get("id"): it for it in planned}.values())
        if not act:
            acts = [a for a in (_call("get_activities_by_date", day, day, "running") or [])
                    if "run" in ((a.get("activityType") or {}).get("typeKey") or "")]
            acts.sort(key=lambda a: a.get("duration") or 0, reverse=True)
            if acts:
                aid = str(acts[0].get("activityId"))
                act = acts[0]
        if not planned and not act:
            return {"date": day, "error": "Ese día no hay entrenamiento agendado ni carrera."}
        if not planned:
            return {"date": day, "activity_id": aid, "planned": None,
                    "note": "Ese día no había entrenamiento agendado en tu calendario de "
                            "Garmin: no hay plan con qué comparar."}
        it = planned[0]
        wk = _call("get_workout_by_id", it.get("workoutId")) or {}
        steps = []
        for seg in wk.get("workoutSegments") or []:
            steps += _flat_steps(seg.get("workoutSteps") or [])
        plan = [_planned_step(s) for s in steps]
        out = {"date": day, "workout": it.get("title") or wk.get("workoutName"),
               "workout_id": it.get("workoutId"), "planned_steps": len(plan)}
        if not act:
            out.update({"activity_id": None, "done": False,
                        "note": "El entrenamiento estaba agendado y no hay carrera ese día."})
            return out
        summ = {**act, **(act.get("summaryDTO") or {})}
        out.update({"activity_id": aid, "activity": summ.get("activityName"), "done": True})
        try:
            typed = (_call("get_activity_typed_splits", aid) or {}).get("splits") or []
        except Exception:  # noqa: BLE001
            typed = []
        blocks = [b for b in typed if str(b.get("type") or "").startswith("INTERVAL_")]
        floors = _hr_zone_floors()
        samples: list = []
        if blocks and any((p.get("target") or {}).get("type") in ("hr", "hr_zone")
                          for p in plan):
            try:
                samples = _hr_samples(_call("get_activity_details", aid, 2000, 0) or {})
            except Exception:  # noqa: BLE001
                samples = []
        plan_min = sum(p["minutes"] or 0 for p in plan)
        plan_km = sum(p["km"] or 0 for p in plan)
        out["totals"] = {"planned_minutes": round(plan_min, 1) if plan_min else None,
                         "planned_km": round(plan_km, 2) if plan_km else None,
                         "done_minutes": _r1(summ.get("duration"), 60.0),
                         "done_km": _r1(summ.get("distance"), 1000.0, 2)}
        if not blocks:
            out["steps"] = None
            out["note"] = ("El reloj no grabó los pasos del entrenamiento (¿lo corriste sin "
                           "abrirlo en el reloj?): solo se comparan los totales.")
            return out
        rows, i = [], 0
        for p in plan:
            want = _STEP_TO_BLOCK.get(p["kind"], "INTERVAL_ACTIVE")
            # Sigue el orden; si el reloj saltó un paso, busca el siguiente bloque del tipo.
            j = next((k for k in range(i, min(i + 3, len(blocks)))
                      if blocks[k].get("type") == want), None)
            if j is None:
                rows.append({"step": len(rows) + 1, "kind": p["kind"],
                             "planned": {k: v for k, v in p.items() if k != "target"
                                         and v is not None},
                             "done": None, "result": "no hecho"})
                continue
            r = _check_step(p, blocks[j], floors, samples)
            rows.append({"step": len(rows) + 1, "kind": p["kind"], **r})
            i = j + 1
        work = [r for r in rows if r["kind"] == "interval" and r.get("target")]
        hit = [r for r in work if r["result"] == "en el objetivo"]
        out["steps"] = rows
        out["summary"] = {
            "work_steps_with_target": len(work), "work_steps_on_target": len(hit),
            "on_target_pct": round(len(hit) / len(work) * 100) if work else None,
            "faster": sum(1 for r in work if r["result"] == "más rápido"),
            "slower": sum(1 for r in work if r["result"] == "más lento"),
            "hr_out": sum(1 for r in work if r["result"].startswith("FC")),
            "minutes_above_ceiling": round(sum((r.get("hr_time") or {}).get("above_min", 0)
                                               for r in work
                                               if r.get("judged_by")), 1) or None,
            "longer": sum(1 for r in rows if r.get("length") == "más largo"),
            "shorter": sum(1 for r in rows if r.get("length") == "más corto"),
            "steps_not_done": sum(1 for r in rows if r["result"] == "no hecho"),
            "extra_blocks": max(0, len(blocks) - (i if rows else 0))}
        out["note"] = ("Cada paso se compara con el bloque que grabó el reloj (ritmo o FC media "
                       "del bloque). La FC media a 2 lpm o menos del límite cuenta en el "
                       "objetivo (within_tolerance). Un paso de trabajo con solo techo de FC se "
                       "juzga por el tiempo a más de 2 lpm sobre el techo (hr_time): hasta un "
                       "10 % del bloque sigue en el objetivo; es una regla práctica, no un "
                       "umbral validado. "
                       "length marca un paso más largo (>120 %) o "
                       "más corto (<80 %) que lo planeado. Una serie apenas fuera del rango por "
                       "cuestas, viento o calor no es un fallo: léelo con garmin_run_weather.")
        return out
    except Exception as e:  # noqa: BLE001
        return _err(e)


# --------------------------------------------------------------------------- #
# Herramientas — monitor de carga y forma (LECTURA)
# --------------------------------------------------------------------------- #
# El veredicto de carga es el de Garmin (estado, carga aguda frente a su rango óptimo
# personal, relación aguda:crónica, enfoque de 4 semanas): es lo que muestra el reloj y su
# rango se ajusta al historial del corredor. Como tendencia, con la carga de Garmin de cada
# actividad (EPOC): estado físico = media exponencial de 42 días, fatiga = de 7 días, forma =
# estado físico menos fatiga del día anterior, en % del estado físico; arranca con la carga
# media de las primeras 6 semanas de la ventana de 12 meses, igual que el tablero. Sin zonas
# de forma: una sesión grande la hunde unos días y contradecía a Garmin. Monotonía (media /
# desviación estándar de la carga diaria de 7 días) y tensión (carga de 7 días × monotonía),
# de Foster (1998), que Garmin no da.
MONOTONY_HIGH = 2.0


def _garmin_load(day: str) -> Optional[dict]:
    """El veredicto de carga de Garmin (el que muestra el reloj): estado, carga aguda frente a
    su rango óptimo, relación aguda:crónica y enfoque de 4 semanas."""
    try:
        ts = _slim_training_status(_call("get_training_status", day))
    except Exception:  # noqa: BLE001
        return None
    if not isinstance(ts, dict):
        return None
    ld = ts.get("load") or {}
    lo, hi = (ld.get("chronic_optimal_range") or [None, None])[:2]
    acute = ld.get("acute")
    where = None
    if isinstance(acute, (int, float)) and isinstance(lo, (int, float)) \
            and isinstance(hi, (int, float)):
        where = "bajo" if acute < lo else "alto" if acute > hi else "óptimo"
    return {"status": ts.get("status"), "acute_load": acute, "optimal_range": [lo, hi],
            "acute_vs_range": where, "load_ratio": ld.get("acwr"),
            "load_ratio_status": ld.get("acwr_status"),
            "load_focus": (ts.get("load_balance_4w") or {}).get("feedback")}


def _daily_load(acts: list) -> dict[str, float]:
    by: dict[str, float] = {}
    for a in acts:
        load = a.get("activityTrainingLoad")
        if not isinstance(load, (int, float)) or isinstance(load, bool):
            continue
        day = str(a.get("startTimeLocal") or "")[:10]
        if day:
            by[day] = by.get(day, 0.0) + float(load)
    return by


def _fitness_series(by_day: dict[str, float], end: _date) -> list[dict]:
    if not by_day:
        return []
    d0 = _date.fromisoformat(min(by_day))
    seq = []
    d = d0
    while d <= end:
        seq.append(d.isoformat())
        d += timedelta(days=1)
    seed_days = seq[:42]
    seed = sum(by_day.get(k, 0.0) for k in seed_days) / len(seed_days)
    ctl = atl = seed
    out = []
    for k in seq:
        form, prev_ctl = ctl - atl, ctl
        load = by_day.get(k, 0.0)
        ctl += (load - ctl) / 42
        atl += (load - atl) / 7
        out.append({"date": k, "load": round(load), "fitness": round(ctl, 1),
                    "fatigue": round(atl, 1), "form": round(form, 1),
                    "form_pct": round(form / prev_ctl * 100, 1) if prev_ctl > 0 else None})
    return out


def _monotony(loads: list[float]) -> tuple[Optional[float], Optional[float]]:
    if len(loads) < 7:
        return None, None
    m = sum(loads) / len(loads)
    sd = (sum((x - m) ** 2 for x in loads) / len(loads)) ** 0.5
    if sd == 0:
        return None, None
    mono = m / sd
    return round(mono, 2), round(sum(loads) * mono)


@_bg_tool(name="garmin_fitness_monitor",
          annotations={"title": "Monitor de carga y forma", **_RO})
def garmin_fitness_monitor(days: int = 90, include_series: bool = False) -> dict:
    """Monitor de carga: el veredicto es el de Garmin (estado de entrenamiento, carga aguda
    frente a su rango óptimo personal, relación aguda:crónica y enfoque de 4 semanas), y
    como contexto la tendencia de estado físico (42 días), fatiga (7 días) y forma con la
    carga de Garmin de todas tus actividades, la monotonía y la tensión de los últimos 7
    días y una tabla semanal del periodo (days: 28 a 365). Con include_series=true agrega la
    serie diaria. Misma tendencia que el tablero. Solo lectura.

    La forma 42/7 es una tendencia, no un semáforo: una sola sesión grande la hunde unos
    días. Monotonía de 2 o más con carga alta se asocia a enfermedad y mal rendimiento
    (Foster 1998). Indicador de entrenamiento, no un dispositivo médico.
    """
    try:
        days = max(28, min(int(days), 365))
        end = _date.fromisoformat(_d(None))
        start = end - timedelta(days=365)
        acts = _call("get_activities_by_date", start.isoformat(), end.isoformat()) or []
        series = _fitness_series(_daily_load(acts), end)
        if not series:
            return {"error": "Garmin no trajo carga de entrenamiento en tus actividades."}
        today = series[-1]
        last7 = [r["load"] for r in series[-7:]]
        mono, strain = _monotony(last7)
        period = [r for r in series if r["date"] >= (end - timedelta(days=days)).isoformat()]
        weeks: dict[str, list] = {}
        for r in period:
            d = _date.fromisoformat(r["date"])
            weeks.setdefault((d - timedelta(days=d.weekday())).isoformat(), []).append(r)
        weekly = []
        for monday in sorted(weeks):
            rs = weeks[monday]
            wm, ws = _monotony([r["load"] for r in rs])
            fit, fat = rs[-1]["fitness"], rs[-1]["fatigue"]
            # Estado físico, fatiga y forma del mismo momento: al cierre del último día.
            weekly.append({"week_of": monday, "load": sum(r["load"] for r in rs),
                           "fitness": fit, "fatigue": fat,
                           "form_pct": round((fit - fat) / fit * 100, 1) if fit > 0 else None,
                           "monotony": wm, "strain": ws})
        out = {"date": today["date"],
               "garmin_load": _garmin_load(today["date"]),
               "trend": {"fitness": today["fitness"], "fatigue": today["fatigue"],
                         "form": today["form"], "form_pct": today["form_pct"]},
               "load_7d": round(sum(last7)),
               "monotony_7d": mono, "strain_7d": strain,
               "monotony_high": bool(mono and mono >= MONOTONY_HIGH),
               "weekly": weekly,
               "note": ("El veredicto de carga es el de Garmin (garmin_load): su rango óptimo se "
                        "ajusta a tu historial. Estado físico, fatiga y forma son medias "
                        "exponenciales de 42 y 7 días de la carga de Garmin (Banister): léelos "
                        "como tendencia de semanas, no como semáforo del día. Monotonía y "
                        "tensión: Foster 1998. Indicador de entrenamiento, no un dispositivo "
                        "médico.")}
        if include_series:
            out["series"] = period
        return out
    except Exception as e:  # noqa: BLE001
        return _err(e)


# --------------------------------------------------------------------------- #
# Herramientas — kilometraje móvil y comparación entre años (LECTURA)
# --------------------------------------------------------------------------- #
VOLUME_MAX_YEARS = 5


@_bg_tool(name="garmin_running_volume",
          annotations={"title": "Kilometraje móvil y comparación de años", **_RO})
def garmin_running_volume(years: int = 3) -> dict:
    """Kilometraje de carrera: móvil de 7, 28 y 365 días, las últimas 12 semanas, y la
    comparación entre años (years: 1 a 5): por año, km totales, km a la misma fecha de hoy,
    carreras, km por mes y el acumulado semana a semana para dibujar las curvas una sobre
    otra. Incluye cinta. Solo lectura."""
    try:
        years = max(1, min(int(years), VOLUME_MAX_YEARS))
        end = _date.fromisoformat(_d(None))
        first = _date(end.year - years + 1, 1, 1)
        start = min(first, end - timedelta(days=365))
        acts = _call("get_activities_by_date", start.isoformat(), end.isoformat(),
                     "running") or []
        km_day: dict[str, float] = {}
        n_day: dict[str, int] = {}
        for a in acts:
            day = str(a.get("startTimeLocal") or "")[:10]
            km = (a.get("distance") or 0) / 1000.0
            if day and km > 0:
                km_day[day] = km_day.get(day, 0.0) + km
                n_day[day] = n_day.get(day, 0) + 1

        def km_between(d0: _date, d1: _date) -> float:
            a0, a1 = d0.isoformat(), d1.isoformat()
            return round(sum(v for k, v in km_day.items() if a0 <= k <= a1), 1)

        rolling = {"km_7d": km_between(end - timedelta(days=6), end),
                   "km_28d": km_between(end - timedelta(days=27), end),
                   "km_365d": km_between(end - timedelta(days=364), end)}
        rolling["weekly_avg_28d"] = round(rolling["km_28d"] / 4, 1)
        monday = end - timedelta(days=end.weekday())
        last12 = [{"week_of": (monday - timedelta(weeks=i)).isoformat(),
                   "km": km_between(monday - timedelta(weeks=i),
                                    monday - timedelta(weeks=i) + timedelta(days=6))}
                  for i in range(11, -1, -1)]
        per_year = []
        for y in range(first.year, end.year + 1):
            y0, y1 = _date(y, 1, 1), _date(y, 12, 31)
            try:
                same = _date(y, end.month, end.day)
            except ValueError:              # 29 de febrero
                same = _date(y, end.month, 28)
            stop = min(y1, end)
            cum, acc, wk = [], 0.0, 0
            d = y0
            while d <= stop:
                acc += km_day.get(d.isoformat(), 0.0)
                if d.weekday() == 6 or d == stop:
                    wk += 1
                    cum.append({"week": wk, "date": d.isoformat(), "km": round(acc, 1)})
                d += timedelta(days=1)
            months = [km_between(_date(y, m, 1), (_date(y + (m == 12), m % 12 + 1, 1)
                                                  - timedelta(days=1))) for m in range(1, 13)]
            per_year.append({"year": y, "km_total": km_between(y0, stop),
                             "km_to_date": km_between(y0, same),
                             "runs": sum(v for k, v in n_day.items()
                                         if y0.isoformat() <= k <= stop.isoformat()),
                             "km_by_month": months, "cumulative_weekly": cum})
        while len(per_year) > 1 and per_year[0]["runs"] == 0:   # años antes de empezar a correr
            per_year.pop(0)
        cur, prev = per_year[-1], (per_year[-2] if len(per_year) > 1 else None)
        return {"date": end.isoformat(), "rolling": rolling, "last_12_weeks": last12,
                "years": per_year,
                "diff_vs_last_year_to_date_km": (round(cur["km_to_date"] - prev["km_to_date"], 1)
                                                 if prev else None),
                "note": "Solo carreras (calle, pista, trail y cinta). km a la misma fecha = del "
                        "1 de enero al mismo día y mes de hoy en cada año; diff_vs_last_year_to_date_km = este año "
                        "menos el anterior a la misma fecha. Se omiten los años anteriores a tu primera carrera."}
    except Exception as e:  # noqa: BLE001
        return _err(e)


# --------------------------------------------------------------------------- #
# Herramientas — mapas: cuadrículas, rutas, recorridos coloreados y pósters (LECTURA)
# --------------------------------------------------------------------------- #
# Las rutas salen de la serie GPS de cada actividad (get_activity_details). Privacidad: a cada
# ruta se le quitan los primeros y los últimos privacy_m metros (300 por defecto) para no
# marcar dónde empiezas y terminas. El recorrido de una carrera y las cuadrículas llevan mapa
# de fondo (OpenStreetMap; MAP_BASEMAP=0 lo apaga); el mapa de
# calor y el póster no. Las
# respuestas en texto nunca llevan coordenadas ni números de cuadrícula, solo conteos. Las
# imágenes solo viajan dentro del conector (ruta secreta): no hay otra dirección pública.
# Cuadrículas (como VeloViewer / Statshunters, pero de 1 km): cuadros de unos 1 x 1 km por los
# que pasó al menos una carrera; el cuadrado más grande totalmente
# visitado (max square) y el grupo más grande de cuadros visitados cuyos 4 vecinos también lo
# están (max cluster).
MAP_ZOOM = 14                   # mapa de fondo y compatibilidad
MAP_CELL_KM = 1.0               # lado de los cuadros del contador
_EARTH_CIRC_KM = 40075.017
MAP_PRIVACY_M = 300
MAP_TRACK_POINTS = 400          # puntos guardados por actividad (para cuadrículas y rutas)
MAP_AREA_KM = 25                # zona principal: radio alrededor del centro de tus carreras
MAP_RUN_TYPES = POWER_RUN_TYPES
_track_cache: dict[str, list[tuple[float, float]]] = {}
_MAP_BG = (16, 18, 22)


def _points_from_details(details: dict) -> list[dict]:
    """Puntos GPS con velocidad y FC de get_activity_details, en orden."""
    descs = details.get("metricDescriptors") or []
    rows = details.get("activityDetailMetrics") or []
    idx = {(d.get("key") or "").lower(): d.get("metricsIndex") for d in descs
           if d.get("key") and d.get("metricsIndex") is not None}
    la, lo = idx.get("directlatitude"), idx.get("directlongitude")
    sp = idx.get("directspeed", idx.get("directenhancedspeed"))
    hr = idx.get("directheartrate")
    tsi = idx.get("directtimestamp")
    di = idx.get("sumdistance")                      # metros acumulados (como los splits)
    tti = idx.get("sumduration")                     # segundos con el reloj corriendo
    if la is None or lo is None:
        return []

    def val(m, i):
        if i is None or i >= len(m):
            return None
        v = m[i]
        return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else None

    out = []
    for r in rows:
        m = r.get("metrics") or []
        lat, lon = val(m, la), val(m, lo)
        if lat is None or lon is None or (abs(lat) < 1e-6 and abs(lon) < 1e-6):
            continue
        if not (-85 < lat < 85 and -180 <= lon <= 180):
            continue
        t = val(m, tsi)
        out.append({"lat": lat, "lon": lon, "speed": val(m, sp), "hr": val(m, hr),
                    "ts": t / 1000.0 if t else None, "dist": val(m, di),
                    "tt": val(m, tti)})
    return out


def _thin(pts: list, n: int) -> list:
    if len(pts) <= n:
        return pts
    step = (len(pts) - 1) / (n - 1)
    return [pts[round(i * step)] for i in range(n)]


def _activity_track(aid: str) -> list[tuple[float, float]]:
    if aid in _track_cache:
        return _track_cache[aid]
    details = _call("get_activity_details", aid, 2000, 0) or {}
    pts = [(p["lat"], p["lon"]) for p in _points_from_details(details)]
    track = _thin(pts, MAP_TRACK_POINTS)
    if len(_track_cache) > 3000:
        _track_cache.pop(next(iter(_track_cache)))
    _track_cache[aid] = track
    return track


def _trim_ends(pts: list, meters: float, key=lambda p: (p[0], p[1])) -> list:
    """Quita los primeros y los últimos `meters` de una ruta (zona de privacidad)."""
    if meters <= 0 or len(pts) < 3:
        return pts
    cum = [0.0]
    for a, b in zip(pts, pts[1:]):
        (la1, lo1), (la2, lo2) = key(a), key(b)
        cum.append(cum[-1] + _haversine_km(la1, lo1, la2, lo2) * 1000)
    total = cum[-1]
    if total <= 2 * meters:
        return []
    return [p for p, c in zip(pts, cum) if meters <= c <= total - meters]


def _merc(lat: float, lon: float) -> tuple[float, float]:
    """Web Mercator en [0, 1)."""
    s = math.sin(math.radians(max(-85.0, min(85.0, lat))))
    return (lon + 180.0) / 360.0, 0.5 - math.log((1 + s) / (1 - s)) / (4 * math.pi)


def _tile_of(lat: float, lon: float, z: int = MAP_ZOOM, n: Optional[int] = None) -> tuple[int, int]:
    """Cuadro de la cuadrícula de n x n en Web Mercator (por defecto los de zoom z)."""
    x, y = _merc(lat, lon)
    n = n or 2 ** z
    return int(x * n), int(y * n)


def _grid_n(lat_ref: float, km: float = MAP_CELL_KM) -> int:
    """Cuadros por vuelta al mundo para que midan unos km de lado a la latitud de referencia
    (redondeada al grado, para que la cuadrícula no cambie de una llamada a otra). Mercator
    es conforme, así que el cuadro sale cuadrado; a 50 km de la latitud de referencia el lado
    cambia menos del 1 %."""
    ref = round(max(-80.0, min(80.0, lat_ref)))
    return max(1, round(_EARTH_CIRC_KM * math.cos(math.radians(ref)) / km))


def _tiles_of_track(track: list, z: int = MAP_ZOOM, n: Optional[int] = None) -> set:
    """Cuadros por los que pasa la ruta, interpolando entre puntos alejados."""
    out = set()
    n = n or 2 ** z
    step_km = max(0.05, _EARTH_CIRC_KM / n / 4)      # un cuarto del lado del cuadro
    for i, (lat, lon) in enumerate(track):
        out.add(_tile_of(lat, lon, n=n))
        if i:
            plat, plon = track[i - 1]
            d = _haversine_km(plat, plon, lat, lon)
            steps = int(d / step_km)
            for k in range(1, steps + 1):
                f = k / (steps + 1)
                out.add(_tile_of(plat + (lat - plat) * f, plon + (lon - plon) * f, n=n))
    return out


def _max_square(tiles: set) -> tuple[int, Optional[tuple[int, int]]]:
    """Lado del mayor cuadrado de cuadros visitados y su esquina inferior derecha."""
    best, corner, dp = 0, None, {}
    for x, y in sorted(tiles, key=lambda t: (t[1], t[0])):
        v = 1 + min(dp.get((x - 1, y), 0), dp.get((x, y - 1), 0), dp.get((x - 1, y - 1), 0))
        dp[(x, y)] = v
        if v > best:
            best, corner = v, (x, y)
    return best, corner


def _max_cluster(tiles: set) -> set:
    """Mayor grupo conectado de cuadros con sus 4 vecinos visitados."""
    inner = {t for t in tiles if all((t[0] + dx, t[1] + dy) in tiles
                                     for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1)))}
    best, seen = set(), set()
    for t in inner:
        if t in seen:
            continue
        comp, stack = set(), [t]
        seen.add(t)
        while stack:
            c = stack.pop()
            comp.add(c)
            for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1)):
                nb = (c[0] + dx, c[1] + dy)
                if nb in inner and nb not in seen:
                    seen.add(nb)
                    stack.append(nb)
        if len(comp) > len(best):
            best = comp
    return best


def _main_area(tracks: list, km: float = MAP_AREA_KM) -> tuple[list, int]:
    """Rutas cuyo centro cae a menos de `km` del centro (mediana) de todas: tu zona habitual.
    Devuelve (rutas dentro, cuántas quedaron fuera). Así un viaje no encoge el dibujo."""
    cents = [(sum(p[0] for p in t) / len(t), sum(p[1] for p in t) / len(t)) for t in tracks if t]
    if not cents:
        return [], 0
    mlat = sorted(c[0] for c in cents)[len(cents) // 2]
    mlon = sorted(c[1] for c in cents)[len(cents) // 2]
    inside = [t for t, c in zip([t for t in tracks if t], cents)
              if _haversine_km(mlat, mlon, c[0], c[1]) <= km]
    return inside, len(cents) - len(inside)


class _Frame:
    """Proyección de un conjunto de puntos a un lienzo de W x H con margen."""

    def __init__(self, pts: list, w: int, h: int, pad: int):
        xs, ys = zip(*[_merc(la, lo) for la, lo in pts])
        self.x0, self.x1, self.y0, self.y1 = min(xs), max(xs), min(ys), max(ys)
        self.scale = min((w - 2 * pad) / max(self.x1 - self.x0, 1e-9),
                         (h - 2 * pad) / max(self.y1 - self.y0, 1e-9))
        self.ox = pad + ((w - 2 * pad) - (self.x1 - self.x0) * self.scale) / 2
        self.oy = pad + ((h - 2 * pad) - (self.y1 - self.y0) * self.scale) / 2

    def xy(self, lat: float, lon: float) -> tuple[float, float]:
        x, y = _merc(lat, lon)
        return self.ox + (x - self.x0) * self.scale, self.oy + (y - self.y0) * self.scale


# Mapa de fondo: cuadros del mapa estándar de OpenStreetMap detrás de la ruta o de las
# cuadrículas, algo desaturados para que resalten los colores de las zonas, con la atribución
# en la imagen. Este servidor los pide (solo la zona del dibujo, sin nada de tu cuenta), con un
# User-Agent propio, y los guarda en memoria, como pide la política de uso de OpenStreetMap; si
# no llegan, la imagen sale sin fondo, como antes. MAP_BASEMAP=0 lo apaga; MAP_BASEMAP_URL y
# MAP_BASEMAP_ATTR cambian el proveedor (cuadros de 256 px, o de 512 con MAP_BASEMAP_TILE_PX).
MAP_BASEMAP_URL = os.environ.get("MAP_BASEMAP_URL", "https://tile.openstreetmap.org/{z}/{x}/{y}.png")
MAP_BASEMAP_ATTR = os.environ.get("MAP_BASEMAP_ATTR", "(c) OpenStreetMap contributors")
MAP_BASEMAP_TILE_PX = int(os.environ.get("MAP_BASEMAP_TILE_PX") or 512)  # cuadro en la imagen
MAP_BASEMAP_MAX_TILES = 36
_basemap_cache: dict[tuple, bytes] = {}


def _basemap_on() -> bool:
    return (os.environ.get("MAP_BASEMAP") or "1").strip().lower() not in ("0", "false", "no")


def _fetch_tile(z: int, x: int, y: int) -> bytes:
    req = urllib.request.Request(MAP_BASEMAP_URL.format(z=z, x=x, y=y),
                                 headers={"User-Agent": "garmin-mcp/1.0 (personal training maps)"})
    with urllib.request.urlopen(req, timeout=8) as r:  # noqa: S310 (URL fija del proveedor)
        data = r.read(2_000_000)
    if not data.startswith(b"\x89PNG") and not data.startswith(b"\xff\xd8"):
        raise ValueError("el cuadro del mapa no es una imagen")
    return data


def _tile_bytes(key: tuple[int, int, int]) -> Optional[bytes]:
    ck = (MAP_BASEMAP_URL, *key)
    if ck in _basemap_cache:
        return _basemap_cache[ck]
    try:
        data = _fetch_tile(*key)
    except Exception:  # noqa: BLE001
        return None
    if len(_basemap_cache) > 600:
        _basemap_cache.pop(next(iter(_basemap_cache)))
    _basemap_cache[ck] = data
    return data


def _basemap(w: int, h: int, scale: float, offx: float, offy: float):
    """Fondo de w x h px para la proyección px = off + mercator·scale (mercator en [0, 1)).
    Devuelve una imagen RGB o None si está apagado o no llegó ningún cuadro."""
    if not _basemap_on() or scale <= 0:
        return None
    import io
    from concurrent.futures import ThreadPoolExecutor
    from PIL import Image as PILImage, ImageEnhance
    z = max(2, min(18, round(math.log2(scale / MAP_BASEMAP_TILE_PX))))
    while True:
        n = 2 ** z
        tpx = scale / n
        tx0, tx1 = math.floor(-offx / tpx), math.floor((w - 1 - offx) / tpx)
        ty0, ty1 = math.floor(-offy / tpx), math.floor((h - 1 - offy) / tpx)
        if (tx1 - tx0 + 1) * (ty1 - ty0 + 1) <= MAP_BASEMAP_MAX_TILES or z <= 2:
            break
        z -= 1
    keys = [(z, tx % n, ty, tx) for ty in range(max(0, ty0), min(n - 1, ty1) + 1)
            for tx in range(tx0, tx1 + 1)]
    if not keys:
        return None
    with ThreadPoolExecutor(max_workers=6) as pool:
        datas = list(pool.map(lambda k: _tile_bytes(k[:3]), keys))
    canvas = PILImage.new("RGB", (w, h), _MAP_BG)
    got = 0
    for (_, _, ty, tx), data in zip(keys, datas):
        if not data:
            continue
        try:
            tile = PILImage.open(io.BytesIO(data)).convert("RGB")
        except Exception:  # noqa: BLE001
            continue
        x0, y0 = round(offx + tx * tpx), round(offy + ty * tpx)
        x1, y1 = round(offx + (tx + 1) * tpx), round(offy + (ty + 1) * tpx)
        canvas.paste(tile.resize((max(1, x1 - x0), max(1, y1 - y0)),
                                 PILImage.Resampling.LANCZOS), (x0, y0))
        got += 1
    if not got:
        return None
    # Menos color y un poco más oscuro: la ruta y los cuadros son lo que tiene que resaltar.
    return ImageEnhance.Brightness(ImageEnhance.Color(canvas).enhance(0.35)).enhance(0.9)


def _panel(img, box: tuple, alpha: int = 170):
    """Rectángulo oscuro semitransparente (detrás de leyendas y textos sobre el mapa)."""
    from PIL import Image as PILImage, ImageDraw
    over = PILImage.new("RGBA", img.size, (0, 0, 0, 0))
    ImageDraw.Draw(over).rounded_rectangle(box, radius=10, fill=(*_MAP_BG, alpha))
    return PILImage.alpha_composite(img.convert("RGBA"), over)


def _attribution(img):
    """Créditos del mapa de fondo, abajo a la derecha."""
    from PIL import ImageDraw
    f = _font(16)
    dr = ImageDraw.Draw(img)
    tw = dr.textlength(MAP_BASEMAP_ATTR, font=f)
    W, H = img.size
    img = _panel(img, (W - tw - 22, H - 30, W - 6, H - 6), 190)
    ImageDraw.Draw(img).text((W - tw - 14, H - 27), MAP_BASEMAP_ATTR, fill=(185, 185, 185),
                             font=f)
    return img


def _png(img) -> bytes:
    import io
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _plain(text: str) -> str:
    """Sin tildes: la fuente que trae Pillow no tiene esas letras."""
    import unicodedata
    return "".join(c for c in unicodedata.normalize("NFD", text) if unicodedata.category(c) != "Mn")


def _font(size: int):
    from PIL import ImageFont
    try:
        return ImageFont.load_default(size=size)
    except Exception:  # noqa: BLE001
        return ImageFont.load_default()


def _jpeg(img, quality: int = 84) -> bytes:
    """Una imagen con mapa de fondo pesa mucho en PNG (más de 1 MB); en JPEG, unos 200 KB."""
    import io
    buf = io.BytesIO()
    img.convert("RGB").save(buf, format="JPEG", quality=quality, optimize=True,
                            progressive=True)
    return buf.getvalue()


def _image_result(png: bytes, info: dict, include_png: bool, fmt: str = "png") -> Any:
    """Para el chat: la imagen y el resumen. Para el tablero (include_png=true): el resumen con
    la imagen en base64 (png_base64, aunque sea JPEG: image_format dice cuál), que la página
    muestra y deja guardar."""
    info = {**info, "image_kb": round(len(png) / 1024), "image_format": fmt}
    if include_png:
        return {**info, "png_base64": base64.b64encode(png).decode("ascii")}
    from fastmcp.utilities.types import Image
    return [Image(data=png, format=fmt), info]


def _map_runs(days: int) -> list[dict]:
    end = _date.fromisoformat(_d(None))
    acts = _call("get_activities_by_date", (end - timedelta(days=days)).isoformat(),
                 end.isoformat(), "running") or []
    runs = [a for a in acts if ((a.get("activityType") or {}).get("typeKey")) in MAP_RUN_TYPES
            and (a.get("distance") or 0) > 0]
    runs.sort(key=lambda a: str(a.get("startTimeLocal") or ""), reverse=True)
    return runs


def _load_tracks(runs: list, limit: int) -> tuple[list, int, int]:
    """(lista de (actividad, ruta)), errores, cuántas no se leyeron por el límite. Primero las
    que ya están en memoria (gratis), luego las más recientes."""
    cached = [a for a in runs if str(a.get("activityId")) in _track_cache]
    fresh = [a for a in runs if str(a.get("activityId")) not in _track_cache][:limit]
    out, errors = [], 0
    for a in cached + fresh:
        try:
            t = _activity_track(str(a.get("activityId")))
        except Exception:  # noqa: BLE001
            errors += 1
            continue
        if len(t) >= 2:
            out.append((a, t))
    return out, errors, max(0, len(runs) - len(cached) - len(fresh))


@_bg_tool(name="garmin_map_tiles",
          annotations={"title": "Cuadrículas del mapa (explorador)", **_RO})
def garmin_map_tiles(days: int = 3650, max_new_activities: int = 150,
                     include_png: bool = False) -> Any:
    """Contador de cuadrículas, como VeloViewer o Statshunters pero de 1 km: cuántos cuadros de
    unos 1 x 1 km has pisado corriendo en el periodo (days: 30 a 7300), los nuevos
    de los últimos 30 días y de este año, el cuadrado más grande totalmente visitado y el grupo
    más grande de cuadros rodeados (max cluster), con una imagen de tu zona habitual sobre
    el mapa de calles (OpenStreetMap). Lee hasta max_new_activities carreras que aún no estén en memoria (10 a
    400): las demás se suman en las siguientes llamadas. include_png=true devuelve el PNG en
    base64 (para el tablero) en vez de la imagen. Solo lectura."""
    try:
        from PIL import Image as PILImage, ImageDraw
        days = max(30, min(int(days), 7300))
        max_new = max(10, min(int(max_new_activities), 400))
        runs = _map_runs(days)
        loaded, errors, pending = _load_tracks(runs, max_new)
        if not loaded:
            return {"error": "No encontré carreras con GPS en el periodo."}
        end = _date.fromisoformat(_d(None))
        d30, y0 = (end - timedelta(days=29)).isoformat(), f"{end.year}-01-01"
        lats = sorted(p[0] for _, t in loaded for p in t)
        grid_n = _grid_n(lats[len(lats) // 2])
        all_t, before30, beforeyr = set(), set(), set()
        for a, t in sorted(loaded, key=lambda x: str(x[0].get("startTimeLocal") or "")):
            ts = _tiles_of_track(t, n=grid_n)
            day = str(a.get("startTimeLocal") or "")[:10]
            all_t |= ts
            if day < d30:
                before30 |= ts
            if day < y0:
                beforeyr |= ts
        side, corner = _max_square(all_t)
        cluster = _max_cluster(all_t)
        # Imagen: cuadros de la zona habitual
        inside, outside = _main_area([t for _, t in loaded])
        area_tiles = (set().union(*[_tiles_of_track(t, n=grid_n) for t in inside]) if inside
                      else all_t)
        W = H = 1000
        xs = [x for x, _ in area_tiles]
        ys = [y for _, y in area_tiles]
        nx, ny = max(xs) - min(xs) + 1, max(ys) - min(ys) + 1
        top, bottom = 70, 70           # franjas libres para el título y la leyenda
        cell = max(2, min((W - 60) // nx, (H - top - bottom) // ny))
        ox = (W - nx * cell) // 2 - min(xs) * cell
        oy = top + (H - top - bottom - ny * cell) // 2 - min(ys) * cell
        # Mapa de fondo con los cuadros encima, semitransparentes, para ver las calles.
        base = _basemap(W, H, cell * grid_n, ox, oy)
        img = (base or PILImage.new("RGB", (W, H), _MAP_BG)).convert("RGBA")
        over = PILImage.new("RGBA", (W, H), (0, 0, 0, 0))
        dr = ImageDraw.Draw(over)
        fill_a = 120 if base else 255
        for (x, y) in area_tiles:
            col = (232, 143, 60) if (x, y) in cluster else (60, 150, 120)
            dr.rectangle([ox + x * cell + 1, oy + y * cell + 1,
                          ox + (x + 1) * cell - 1, oy + (y + 1) * cell - 1],
                         fill=(*col, fill_a), outline=(*col, 255) if base else None,
                         width=1)
        if side and corner and corner in area_tiles:
            cx, cy = corner
            dr.rectangle([ox + (cx - side + 1) * cell, oy + (cy - side + 1) * cell,
                          ox + (cx + 1) * cell, oy + (cy + 1) * cell],
                         outline=(245, 245, 245, 255), width=3)
        img = PILImage.alpha_composite(img, over)
        f = _font(26)
        title = f"{len(all_t)} cuadros · max square {side}x{side} · max cluster {len(cluster)}"
        legend = "verde: visitado · naranja: max cluster · marco: max square"
        if base:
            tdr = ImageDraw.Draw(img)
            img = _panel(img, (12, 10, 36 + int(tdr.textlength(title, font=f)), 58))
            img = _panel(img, (12, H - 52, 36 + int(tdr.textlength(legend, font=_font(20))),
                               H - 14))
        dr = ImageDraw.Draw(img)
        dr.text((24, 20), title, fill=(235, 235, 235), font=f)
        dr.text((24, H - 44), legend, fill=(200, 200, 200) if base else (150, 150, 150),
                font=_font(20))
        if base:
            img = _attribution(img)
        img = img.convert("RGB")
        info = {"period_days": days, "tile_km": MAP_CELL_KM, "tiles": len(all_t), "basemap": bool(base),
                "new_last_30_days": len(all_t - before30),
                "new_this_year": len(all_t - beforeyr),
                "max_square": side, "max_cluster": len(cluster),
                "runs_with_gps": len(loaded), "runs_in_period": len(runs),
                "runs_pending": pending, "counts_complete": pending == 0,
                "runs_outside_main_area_in_image": outside,
                "note": ("Cuadros de unos 1 x 1 km (VeloViewer y Statshunters usan 2,4 km). La imagen "
                         "muestra tu zona habitual; los conteos usan todas "
                         "las carreras leídas. " + (f"Faltan {pending} carreras por leer (se "
                         "suman en la siguiente llamada): hasta entonces los cuadros nuevos "
                         "del mes y del año son provisionales, porque una carrera vieja aún "
                         "sin leer puede haber pisado ese cuadro antes." if pending else ""))}
        if errors:
            info["errors"] = errors
        return _image_result(_jpeg(img) if base else _png(img), info, include_png,
                             "jpeg" if base else "png")
    except Exception as e:  # noqa: BLE001
        return _err(e)


def _hr_zone_floors() -> Optional[list]:
    try:
        _, cur = _zones_and_entry("RUNNING")
        floors = [_num(v) for v in _zone_view(cur)["zone_floors"]]
        return floors if all(floors) else None
    except Exception:  # noqa: BLE001
        return None


_ZONE_RGB = ((150, 150, 150), (62, 131, 248), (48, 164, 108), (245, 165, 36), (229, 72, 77))
_PACE_RGB = ((62, 131, 248), (48, 164, 108), (245, 200, 36), (245, 120, 36), (229, 72, 77))


def _lerp_rgb(stops, f: float) -> tuple:
    f = max(0.0, min(1.0, f)) * (len(stops) - 1)
    i = min(int(f), len(stops) - 2)
    t = f - i
    return tuple(int(stops[i][k] + (stops[i + 1][k] - stops[i][k]) * t) for k in range(3))


@_bg_tool(name="garmin_route_map",
          annotations={"title": "Mapa de rutas y recorrido coloreado", **_RO})
def garmin_route_map(activity_id: Optional[str] = None, color_by: str = "hr_zone",
                     days: int = 90, privacy_m: int = MAP_PRIVACY_M,
                     max_new_activities: int = 120, include_png: bool = False) -> Any:
    """Con activity_id: el recorrido de esa carrera coloreado por zona de FC de Garmin
    (color_by="hr_zone") o por ritmo (color_by="pace", azul lento a rojo rápido). Sin
    activity_id: todas tus rutas del periodo (days: 7 a 3650) superpuestas, más brillantes
    donde más corres, en tu zona habitual (sin mapa de fondo). El recorrido de una carrera
    va sobre el mapa de calles (OpenStreetMap). A cada ruta se le quitan los
    primeros y últimos privacy_m metros (0 a 2000, 300 por defecto). include_png=true
    devuelve el PNG en base64 (para el tablero) en vez de la imagen. Solo lectura."""
    try:
        from PIL import Image as PILImage, ImageChops, ImageDraw
        privacy_m = max(0, min(int(privacy_m), 2000))
        if activity_id:
            aid = str(activity_id).strip()
            if not aid.isdigit():
                return {"error": "activity_id debe ser el número de la actividad."}
            details = _call("get_activity_details", aid, 2000, 0) or {}
            pts = _trim_ends(_points_from_details(details), privacy_m,
                             key=lambda p: (p["lat"], p["lon"]))
            if len(pts) < 2:
                return {"error": "Esta actividad no tiene GPS suficiente (¿cinta?) o es más "
                                 "corta que la zona de privacidad."}
            mode = "pace" if color_by == "pace" else "hr_zone"
            floors = _hr_zone_floors() if mode == "hr_zone" else None
            if mode == "hr_zone" and not floors:
                mode = "pace"
            speeds = sorted(p["speed"] for p in pts if p["speed"])
            lo_s = speeds[int(len(speeds) * 0.05)] if speeds else 0
            hi_s = speeds[int(len(speeds) * 0.95) - 1] if speeds else 1
            S, W = 2, 1000
            fr = _Frame([(p["lat"], p["lon"]) for p in pts], W * S, W * S, 60 * S)
            # La ruta va en una capa transparente encima del mapa de fondo (o del fondo liso).
            img = PILImage.new("RGBA", (W * S, W * S), (0, 0, 0, 0))
            dr = ImageDraw.Draw(img)
            counts = [0] * 5
            # Tramos seguidos del mismo color van en una sola línea con uniones redondeadas y
            # un punto en cada extremo: trazar segmento por segmento deja bordes dentados.
            runs: list[tuple[tuple, list]] = []
            for a, b in zip(pts, pts[1:]):
                if mode == "hr_zone":
                    hr = b["hr"] or a["hr"]
                    z = sum(1 for f in floors if hr and hr >= f) - 1 if hr else -1
                    z = max(0, min(4, z))
                    col = _ZONE_RGB[z]
                    counts[z] += 1
                else:
                    sp = b["speed"] or a["speed"] or lo_s
                    col = _lerp_rgb(_PACE_RGB, (sp - lo_s) / max(hi_s - lo_s, 1e-6))
                xy_a, xy_b = fr.xy(a["lat"], a["lon"]), fr.xy(b["lat"], b["lon"])
                if runs and runs[-1][0] == col:
                    runs[-1][1].append(xy_b)
                else:
                    runs.append((col, [xy_a, xy_b]))
            lw = 7 * S
            # Borde oscuro debajo de toda la ruta: se lee sobre calles y rótulos del mapa.
            for _, line in runs:
                dr.line(line, fill=(8, 9, 11, 230), width=lw + 4 * S, joint="curve")
            for x, y in (runs[0][1][0], runs[-1][1][-1]):
                r = (lw + 4 * S) / 2
                dr.ellipse([x - r, y - r, x + r, y + r], fill=(8, 9, 11, 230))
            for col, line in runs:
                dr.line(line, fill=col, width=lw, joint="curve")
                for x, y in (line[0], line[-1]):
                    dr.ellipse([x - lw / 2, y - lw / 2, x + lw / 2, y + lw / 2], fill=col)
            route = img.resize((W, W), PILImage.Resampling.LANCZOS)
            base = _basemap(W, W, fr.scale / S, (fr.ox - fr.x0 * fr.scale) / S,
                            (fr.oy - fr.y0 * fr.scale) / S)
            img = PILImage.alpha_composite(
                (base or PILImage.new("RGB", (W, W), _MAP_BG)).convert("RGBA"), route)
            if mode == "hr_zone":
                img = _panel(img, (12, W - 52, 12 + 5 * 80 + 4, W - 12))
                dr = ImageDraw.Draw(img)
                x = 24
                for i, c in enumerate(_ZONE_RGB):
                    dr.rectangle([x, W - 40, x + 18, W - 22], fill=c)
                    dr.text((x + 24, W - 44), f"Z{i + 1}", fill=(220, 220, 220), font=_font(20))
                    x += 80
            else:
                label = _plain(f"azul {_pace(lo_s)}/km a rojo {_pace(hi_s)}/km")
                img = _panel(img, (12, W - 52, 36 + int(ImageDraw.Draw(img).textlength(
                    label, font=_font(20))), W - 12))
                ImageDraw.Draw(img).text((24, W - 44), label, fill=(220, 220, 220),
                                         font=_font(20))
            if base:
                img = _attribution(img)
            img = img.convert("RGB")
            info = {"activity_id": aid, "color_by": mode, "privacy_m": privacy_m,
                    "points": len(pts), "basemap": bool(base)}
            if mode == "hr_zone":
                tot = sum(counts) or 1
                info["share_by_zone_pct"] = {f"Z{i + 1}": round(c / tot * 100) for i, c
                                             in enumerate(counts)}
            return _image_result(_jpeg(img) if base else _png(img), info, include_png,
                                 "jpeg" if base else "png")
        days = max(7, min(int(days), 3650))
        runs = _map_runs(days)
        loaded, errors, pending = _load_tracks(runs, max(10, min(int(max_new_activities), 400)))
        tracks = [_trim_ends(t, privacy_m) for _, t in loaded]
        inside, outside = _main_area([t for t in tracks if len(t) >= 2])
        if not inside:
            return {"error": "No encontré carreras con GPS en el periodo."}
        W = 1000
        fr = _Frame([p for t in inside for p in t], W, W, 50)
        acc = PILImage.new("L", (W, W), 0)
        step = max(18, min(90, int(900 / max(1, len(inside)) + 18)))
        for t in inside:
            layer = PILImage.new("L", (W, W), 0)
            ImageDraw.Draw(layer).line([fr.xy(la, lo) for la, lo in t], fill=step, width=3,
                                       joint="curve")
            acc = ImageChops.add(acc, layer)
        lut = [_lerp_rgb((_MAP_BG, (120, 40, 20), (240, 110, 40), (255, 200, 90),
                          (255, 250, 230)), v / 255) for v in range(256)]
        img = PILImage.merge("RGB", [acc.point([c[k] for c in lut]) for k in range(3)])
        ImageDraw.Draw(img).text((24, 20), _plain(f"{len(inside)} carreras · últimos {days} días"),
                                 fill=(235, 235, 235), font=_font(26))
        info = {"period_days": days, "runs_drawn": len(inside),
                "runs_outside_main_area": outside, "runs_pending": pending,
                "privacy_m": privacy_m,
                "note": "Más brillante = más veces por ahí. Sin mapa de fondo."}
        if errors:
            info["errors"] = errors
        return _image_result(_png(img), info, include_png)
    except Exception as e:  # noqa: BLE001
        return _err(e)


@_bg_tool(name="garmin_poster",
          annotations={"title": "Póster de tus carreras", **_RO})
def garmin_poster(year: Optional[int] = None, privacy_m: int = MAP_PRIVACY_M,
                  max_new_activities: int = 200, include_png: bool = False) -> Any:
    """Póster del año (year: por defecto el actual): la forma de cada carrera con GPS en una
    cuadrícula, con su fecha y km, y el total del año arriba (2000 px de ancho; en el tablero
    se puede guardar). Sin mapa de fondo; a cada ruta se le quitan los primeros y
    últimos privacy_m metros. include_png=true devuelve el PNG en base64. Solo lectura."""
    try:
        from PIL import Image as PILImage, ImageDraw
        end = _date.fromisoformat(_d(None))
        year = int(year or end.year)
        if not 2000 <= year <= end.year:
            return {"error": "Año fuera de rango."}
        privacy_m = max(0, min(int(privacy_m), 2000))
        stop = min(end, _date(year, 12, 31))
        acts = _call("get_activities_by_date", f"{year}-01-01", stop.isoformat(),
                     "running") or []
        runs = [a for a in acts if ((a.get("activityType") or {}).get("typeKey"))
                in MAP_RUN_TYPES and (a.get("distance") or 0) > 0]
        total_km = sum((a.get("distance") or 0) for a in acts) / 1000
        loaded, errors, pending = _load_tracks(runs, max(10, min(int(max_new_activities), 400)))
        loaded.sort(key=lambda x: str(x[0].get("startTimeLocal") or ""))
        shapes = [(a, _trim_ends(t, privacy_m)) for a, t in loaded]
        shapes = [(a, t) for a, t in shapes if len(t) >= 2]
        if not shapes:
            return {"error": "No encontré carreras con GPS ese año."}
        W, pad, head = 2000, 80, 260
        cols = max(4, min(12, math.ceil(math.sqrt(len(shapes) * 0.8))))
        cell = (W - 2 * pad) // cols
        rows = math.ceil(len(shapes) / cols)
        H = head + rows * cell + pad
        img = PILImage.new("RGB", (W, H), _MAP_BG)
        dr = ImageDraw.Draw(img)
        dr.text((pad, 70), str(year), fill=(245, 245, 245), font=_font(110))
        dr.text((pad + 320, 95), f"{total_km:,.0f} km · {len(acts)} carreras".replace(",", "."),
                fill=(200, 200, 200), font=_font(48))
        lab = _font(max(14, cell // 11))
        for i, (a, t) in enumerate(shapes):
            r, c = divmod(i, cols)
            x0, y0 = pad + c * cell, head + r * cell
            fr = _Frame(t, cell, int(cell * 0.82), int(cell * 0.12))
            dr.line([(x0 + x, y0 + y) for x, y in (fr.xy(la, lo) for la, lo in t)],
                    fill=(240, 140, 60), width=max(2, cell // 70), joint="curve")
            iso = str(a.get("startTimeLocal") or "")[:10]
            day = f"{iso[8:10]}/{iso[5:7]}"  # dd/mm
            km = (a.get("distance") or 0) / 1000
            dr.text((x0 + cell * 0.12, y0 + cell * 0.82), f"{day} · {km:.1f} km".replace(".", ","),
                    fill=(150, 150, 150), font=lab)
        info = {"year": year, "runs_in_poster": len(shapes), "runs_in_year": len(acts),
                "km_year": round(total_km, 1), "runs_pending": pending, "privacy_m": privacy_m,
                "size_px": [W, H],
                "note": ("Cinta y carreras sin GPS no tienen forma: cuentan en el total pero no "
                         "en la cuadrícula." + (f" Faltan {pending} por leer: vuelve a "
                         "llamar." if pending else ""))}
        if errors:
            info["errors"] = errors
        return _image_result(_png(img), info, include_png)
    except Exception as e:  # noqa: BLE001
        return _err(e)


# --------------------------------------------------------------------------- #
# Herramientas — DFA α1 de la VFC durante la sesión (LECTURA)
# --------------------------------------------------------------------------- #
# DFA α1 (análisis de fluctuación sin tendencia, escala corta 4-16 latidos) sobre los
# intervalos RR que el reloj guarda en el archivo FIT cuando "Registrar VFC" está activo
# y se usa banda de pecho. α1 ≈ 1 en reposo y esfuerzo suave; cae con la intensidad:
# 0,75 ≈ primer umbral (Rogers 2021, Front Physiol) y 0,5 ≈ segundo umbral (Rogers 2021,
# J Funct Morphol Kinesiol). Ventanas de 2 min cada 10 s; latidos fuera de 250-2000 ms o
# a más de un 20 % de la mediana de sus vecinos se cuentan como artefacto y se quitan;
# una ventana con más de 5 % de artefactos no se usa. Lector FIT propio (solo mensajes
# hrv, n.º 78): sin dependencias nuevas.
DFA_WINDOW_S = 120
DFA_STEP_S = 10
DFA_MAX_ARTIFACT_PCT = 5.0
DFA_HRVT1, DFA_HRVT2 = 0.75, 0.5
_FIT_HRV_MSG = 78


def _fit_rr_ms(data: bytes) -> list[float]:
    """Intervalos RR (ms) de los mensajes hrv de un archivo FIT, en orden."""
    import struct
    out: list[float] = []
    pos = 0
    while pos + 12 <= len(data):
        hsize = data[pos]
        if hsize not in (12, 14) or data[pos + 8:pos + 12] != b".FIT":
            break
        size = struct.unpack_from("<I", data, pos + 4)[0]
        p, end = pos + hsize, min(pos + hsize + size, len(data))
        defs: dict[int, tuple] = {}
        while p < end:
            h = data[p]
            p += 1
            if h & 0x80:                       # cabecera de marca de tiempo comprimida
                local, is_def, dev = (h >> 5) & 0x3, False, False
            else:
                local, is_def, dev = h & 0x0F, bool(h & 0x40), bool(h & 0x20)
            if is_def:
                arch = data[p + 1]
                gnum = struct.unpack_from(">H" if arch else "<H", data, p + 2)[0]
                nf = data[p + 4]
                p += 5
                fields = [(data[p + 3 * i], data[p + 3 * i + 1]) for i in range(nf)]
                p += 3 * nf
                dev_size = 0
                if dev:
                    nd = data[p]
                    p += 1
                    dev_size = sum(data[p + 3 * i + 1] for i in range(nd))
                    p += 3 * nd
                defs[local] = (gnum, arch, fields, dev_size)
                continue
            if local not in defs:
                raise ValueError("FIT con un mensaje sin definición")
            gnum, arch, fields, dev_size = defs[local]
            for fnum, fsize in fields:
                if gnum == _FIT_HRV_MSG and fnum == 0:
                    fmt = (">" if arch else "<") + "H" * (fsize // 2)
                    for v in struct.unpack_from(fmt, data, p):
                        if v != 0xFFFF:
                            out.append(float(v))
                p += fsize
            p += dev_size
        pos = end + 2                          # CRC del archivo
    return out


def _clean_rr(rr: list[float]) -> list[tuple[float, float, bool]]:
    """[(t_fin_s, rr_ms, valido)]: t acumulado con todos los latidos; valido=False si es
    artefacto (fuera de rango o >20 % de la mediana de los 5 vecinos de cada lado)."""
    out, t = [], 0.0
    for i, v in enumerate(rr):
        t += v / 1000.0
        ok = 250 <= v <= 2000
        if ok:
            nb = [x for x in rr[max(0, i - 5):i] + rr[i + 1:i + 6] if 250 <= x <= 2000]
            if len(nb) >= 4:
                med = sorted(nb)[len(nb) // 2]
                ok = abs(v - med) <= 0.2 * med
        out.append((t, v, ok))
    return out


def _dfa_alpha1(rr: list[float]) -> Optional[float]:
    n_tot = len(rr)
    if n_tot < 50:
        return None
    mean = sum(rr) / n_tot
    y, acc = [], 0.0
    for v in rr:
        acc += v - mean
        y.append(acc)
    logs = []
    for n in range(4, 17):
        boxes = n_tot // n
        if boxes < 4:
            continue
        sk = n * (n - 1) / 2
        sxx = sum((k - sk / n) ** 2 for k in range(n))
        ss = 0.0
        for b in range(boxes):
            seg = y[b * n:(b + 1) * n]
            sy = sum(seg)
            sky = sum(k * v for k, v in enumerate(seg))
            syy = sum(v * v for v in seg)
            cxy = sky - sk * sy / n
            ss += (syy - sy * sy / n) - cxy * cxy / sxx
        f = math.sqrt(max(ss, 0.0) / (boxes * n))
        if f > 0:
            logs.append((math.log10(n), math.log10(f)))
    if len(logs) < 5:
        return None
    mx = sum(a for a, _ in logs) / len(logs)
    my = sum(b for _, b in logs) / len(logs)
    sxx = sum((a - mx) ** 2 for a, _ in logs)
    return sum((a - mx) * (b - my) for a, b in logs) / sxx


def _dfa_windows(beats: list[tuple[float, float, bool]]) -> list[dict]:
    if not beats:
        return []
    out, end_t, start = [], beats[-1][0], 0
    w_end = DFA_WINDOW_S
    while w_end <= end_t + 1e-9:
        w0 = w_end - DFA_WINDOW_S
        while start < len(beats) and beats[start][0] <= w0:
            start += 1
        win = []
        j = start
        while j < len(beats) and beats[j][0] <= w_end:
            win.append(beats[j])
            j += 1
        good = [v for _, v, ok in win if ok]
        art = (1 - len(good) / len(win)) * 100 if win else 100.0
        a1 = _dfa_alpha1(good) if art <= DFA_MAX_ARTIFACT_PCT else None
        out.append({"t_min": round(w_end / 60, 2),
                    "hr": round(60000 / (sum(good) / len(good))) if good else None,
                    "alpha1": round(a1, 3) if a1 is not None else None,
                    "artifacts_pct": round(art, 1)})
        w_end += DFA_STEP_S
    return out


def _hr_at_alpha(pts: list[tuple[float, float]], target: float) -> Optional[dict]:
    """FC donde la recta α1 ~ FC cruza target, solo si los datos llegan a ese valor."""
    if len(pts) < 10:
        return None
    hrs = [h for h, _ in pts]
    a1s = [a for _, a in pts]
    if max(hrs) - min(hrs) < 15 or not (min(a1s) <= target <= max(a1s)):
        return None
    n = len(pts)
    mh, ma = sum(hrs) / n, sum(a1s) / n
    shh = sum((h - mh) ** 2 for h in hrs)
    saa = sum((a - ma) ** 2 for a in a1s)
    sha = sum((h - mh) * (a - ma) for h, a in pts)
    if shh <= 0 or saa <= 0:
        return None
    slope, r = sha / shh, sha / math.sqrt(shh * saa)
    if r > -0.5 or slope >= 0:
        return None
    hr = mh + (target - ma) / slope
    if not (min(hrs) - 3 <= hr <= max(hrs) + 3):
        return None
    return {"hr": round(hr), "r": round(r, 2), "windows": n}


def _dfa_summary(windows: list[dict]) -> dict:
    used = [w for w in windows if w["alpha1"] is not None and w["hr"]]
    out: dict = {"windows_total": len(windows), "windows_used": len(used)}
    if not used:
        return out
    a = [w["alpha1"] for w in used]
    step = DFA_STEP_S / 60
    out["time_min"] = {"alpha1_above_0_75": round(sum(x > DFA_HRVT1 for x in a) * step, 1),
                       "alpha1_0_5_to_0_75": round(sum(DFA_HRVT2 <= x <= DFA_HRVT1
                                                       for x in a) * step, 1),
                       "alpha1_below_0_5": round(sum(x < DFA_HRVT2 for x in a) * step, 1)}
    third = max(1, len(used) // 3)
    first, last = used[:third], used[-third:]
    out["first_vs_last_third"] = {
        "alpha1_first": round(sum(w["alpha1"] for w in first) / len(first), 2),
        "alpha1_last": round(sum(w["alpha1"] for w in last) / len(last), 2),
        "hr_first": round(sum(w["hr"] for w in first) / len(first)),
        "hr_last": round(sum(w["hr"] for w in last) / len(last))}
    pts = [(w["hr"], w["alpha1"]) for w in used if 0.2 <= w["alpha1"] <= 1.6]
    t1, t2 = _hr_at_alpha(pts, DFA_HRVT1), _hr_at_alpha(pts, DFA_HRVT2)
    out["thresholds"] = {
        "hrvt1_hr_at_alpha1_0_75": t1, "hrvt2_hr_at_alpha1_0_5": t2,
        "note": None if (t1 or t2) else
        ("Sin umbral: la sesión no recorrió suficiente rango de FC (15 lpm o más) con α1 "
         "cruzando 0,75 o 0,5. Para estimarlo hace falta una rampa o una carrera de "
         "intensidad progresiva.")}
    return out


@mcp.tool(name="garmin_hrv_dfa",
          annotations={"title": "DFA α1 de la VFC en una sesión", "readOnlyHint": True,
                       "destructiveHint": False, "idempotentHint": True,
                       "openWorldHint": True})
def garmin_hrv_dfa(activity_id: str, include_series: bool = False) -> dict:
    """DFA α1 de la VFC durante una sesión, desde los latidos (intervalos RR) del archivo
    FIT. Requiere "Registrar VFC" activo en el reloj (Sistema → Registro de datos) y banda
    de pecho: la muñeca no sirve. Devuelve el % de artefactos, minutos con α1 > 0,75,
    entre 0,5 y 0,75 y < 0,5, α1 y FC del primer frente al último tercio (durabilidad) y,
    si la sesión recorrió rango de intensidad (rampa o progresivo), la FC donde α1 cruza
    0,75 (≈ primer umbral) y 0,5 (≈ segundo umbral). include_series añade α1 y FC por
    minuto. Solo lectura.

    Las extrasístoles y la mala señal bajan α1 de forma artificial: por eso se quitan los
    artefactos y no se usa una ventana con más de 5 %.
    """
    aid = str(activity_id)
    try:
        import io
        import zipfile
        raw = _call("download_activity", aid, Garmin.ActivityDownloadFormat.ORIGINAL)
        if not raw:
            return {"activity_id": aid, "error": "Garmin no devolvió el archivo de la actividad."}
        fit = raw
        if raw[:2] == b"PK":
            with zipfile.ZipFile(io.BytesIO(raw)) as z:
                name = next((n for n in z.namelist() if n.lower().endswith(".fit")), None)
                if not name:
                    return {"activity_id": aid, "error": "El archivo original no trae un FIT."}
                fit = z.read(name)
        rr = _fit_rr_ms(fit)
        if len(rr) < 200:
            return {"activity_id": aid, "beats": len(rr),
                    "error": "La actividad no tiene latidos (intervalos RR) guardados.",
                    "how_to": ("Activa en el reloj Sistema → Registro de datos → Registrar "
                               "VFC y usa la banda de pecho (HRM-Pro Plus). La muñeca no "
                               "sirve para esto.")}
        beats = _clean_rr(rr)
        arts = sum(not ok for _, _, ok in beats)
        windows = _dfa_windows(beats)
        out = {"activity_id": aid, "beats": len(rr),
               "duration_min": round(beats[-1][0] / 60, 1),
               "artifacts_pct": round(arts / len(beats) * 100, 1),
               **_dfa_summary(windows)}
        if out["artifacts_pct"] > DFA_MAX_ARTIFACT_PCT:
            out["quality_note"] = ("Más de 5 % de artefactos en la sesión: revisa la banda "
                                   "(humedécela, ajústala) o conéctala por otro canal.")
        if include_series:
            per_min, seen = [], set()
            for w in windows:
                m = int(w["t_min"])
                if m not in seen and w["alpha1"] is not None:
                    seen.add(m)
                    per_min.append({"min": m, "hr": w["hr"], "alpha1": w["alpha1"]})
            out["series_per_min"] = per_min
        out["note"] = ("α1 ≈ 1 en suave y baja con la intensidad; 0,75 ≈ primer umbral "
                       "(Rogers 2021, Front Physiol) y 0,5 ≈ segundo umbral (Rogers 2021, J "
                       "Funct Morphol Kinesiol). Un rodaje constante no da umbral. Indicador "
                       "de entrenamiento, no un dispositivo médico.")
        return out
    except Exception as e:  # noqa: BLE001
        return _err(e)


# --------------------------------------------------------------------------- #
# Herramientas — temperatura de la piel y ciclo menstrual (LECTURA)
# --------------------------------------------------------------------------- #
# Temperatura de la piel: Garmin la mide durante el sueño solo en dispositivos con sensor
# (Elevate Gen 5 de fēnix 7 Pro y 8, epix Pro, Venu 3/4, Venu X1, Forerunner 570/970...;
# Index Sleep Monitor; banda CIRQA). Los Forerunner 965/265 no la tienen. No es una temperatura absoluta: es la
# desviación de cada noche frente a la línea base personal (3 noches para empezar,
# ~20 noches de referencia). Llega en la raíz de la respuesta de sueño:
# skinTempDataExists, avgSkinTempDeviationC/F, skinTempCalibrationDays.
# Ciclo menstrual: /periodichealth-service/menstrualcycle/* (no documentado). Se lee
# a la defensiva y se devuelven los nombres de campo vistos para poder ajustarlo.
# Por privacidad NO se devuelven actividad sexual, deseo sexual ni notas libres.

SKIN_MAX_DAYS = TREND_PER_DAY_MAX
CYCLE_CAL_MAX_DAYS = 90          # Garmin rechaza ventanas de 92 días o más
_CYCLE_PATH = "/periodichealth-service/menstrualcycle"
CYCLE_DISCLAIMER = (
    "Estimaciones de bienestar para organizar el entrenamiento: no es un dispositivo "
    "médico ni un método anticonceptivo. No las uses para evitar ni para buscar un "
    "embarazo; para eso existen métodos validados.")
CYCLE_REFERENCES = [
    "McNulty KL et al. Sports Med 2020;50:1813-27. doi:10.1007/s40279-020-01319-3",
    "Colenso-Semple LM et al. Front Sports Act Living 2023;5:1054542. "
    "doi:10.3389/fspor.2023.1054542",
    "Giersch GEW et al. J Sci Med Sport 2020;23:1134-40. doi:10.1016/j.jsams.2020.05.014",
    "Schmalenberger KM et al. J Clin Med 2020;9:617. doi:10.3390/jcm9030617",
    "Shilaih M et al. Biosci Rep 2018;38:BSR20171279. doi:10.1042/BSR20171279",
    "Wilcox AJ et al. N Engl J Med 1995;333:1517-21. doi:10.1056/NEJM199512073332301",
]
_PRIVATE_LOG_KEYS = {"sexualactivity", "sexdrive", "notes", "note", "userprofilepk"}
_CYCLE_STATE: dict[str, float] = {}   # {"off_until": epoch} si la cuenta no registra ciclo


# ---------------------------------------------------------------- temperatura de piel
def _skin_from_sleep(data: Any) -> dict:
    """Desviación nocturna de temperatura de la piel a partir de get_sleep_data."""
    data = data if isinstance(data, dict) else {}
    dto = data.get("dailySleepDTO") or {}

    def pick(k):
        v = data.get(k)
        return dto.get(k) if v is None else v

    dev = pick("avgSkinTempDeviationC")
    if not isinstance(dev, (int, float)):
        f = pick("avgSkinTempDeviationF")
        dev = f * 5.0 / 9.0 if isinstance(f, (int, float)) else None
    return {"deviation_c": round(dev, 2) if dev is not None else None,
            "calibration_days": pick("skinTempCalibrationDays"),
            "data_exists": pick("skinTempDataExists")}


def _skin_night(iso: str) -> Optional[dict]:
    try:
        s = _skin_from_sleep(_call("get_sleep_data", iso))
    except Exception:  # noqa: BLE001 — noche sin dato
        return None
    if s["deviation_c"] is None:
        return None
    return {"date": iso, "deviation_c": s["deviation_c"],
            "calibration_days": s["calibration_days"]}


def _skin_series(d0: _date, d1: _date) -> dict:
    """Noches con desviación de temperatura entre d0 y d1. Mira primero las 3 noches
    más recientes: si ninguna trae dato asume reloj sin sensor y no pide más. El
    resto se pide con 4 hilos (1 llamada por noche a Garmin)."""
    from concurrent.futures import ThreadPoolExecutor

    isos = [iso for iso in _days(d0, d1)]
    recent, older = isos[-3:], isos[:-3]
    got = [n for n in (_skin_night(i) for i in reversed(recent)) if n]
    if not got:
        return {"nights": [], "checked": len(recent), "supported": False}
    if older:
        with ThreadPoolExecutor(max_workers=4) as pool:
            futs = [pool.submit(contextvars.copy_context().run, _skin_night, x) for x in older]
            got += [n for n in (f.result() for f in futs) if n]
    got.sort(key=lambda n: n["date"])
    return {"nights": got, "checked": len(isos), "supported": True}


def _temp_shifts(nights: list[dict]) -> list[dict]:
    """Desplazamientos térmicos bifásicos con la regla '3 sobre 6' (Sensiplan),
    adaptada a la desviación nocturna de la muñeca: 3 lecturas seguidas (en <= 4 días)
    por encima de la más alta de las 6 previas (línea de cobertura) y la tercera al
    menos 0,2 °C por encima. Marca el paso a la fase lútea; la ovulación suele ocurrir
    el día anterior a la primera noche alta o ese mismo día (Shilaih 2018)."""
    pts = [(n["date"], n["deviation_c"]) for n in nights
           if isinstance(n.get("deviation_c"), (int, float))]
    out, i = [], 6
    while i <= len(pts) - 3:
        prev = [v for _, v in pts[i - 6:i]]
        cover = max(prev)
        (d_a, a), (_, b), (d_c, c) = pts[i], pts[i + 1], pts[i + 2]
        span = (_iso(d_c) - _iso(d_a)).days
        if a > cover and b > cover and c >= cover + 0.2 and span <= 4:
            first = _iso(d_a)
            out.append({
                "first_high_night": d_a,
                "confirmed_on": d_c,
                "coverline_c": round(cover, 2),
                "rise_c": round((a + b + c) / 3 - sum(prev) / len(prev), 2),
                "estimated_ovulation": (first - timedelta(days=1)).isoformat(),
                "estimated_ovulation_range": [(first - timedelta(days=2)).isoformat(),
                                              first.isoformat()],
            })
            i += 10            # un desplazamiento por ciclo
        else:
            i += 1
    return out


# ---------------------------------------------------------------- ciclo menstrual
def _cycle_get(path: str, **params) -> Any:
    """GET a periodichealth-service; None si Garmin responde vacío (204) o 404."""
    kwargs = {"params": params} if params else {}
    try:
        return _call("connectapi", path, **kwargs)
    except ValueError:            # cuerpo vacío (204) -> JSONDecodeError
        return None
    except GarminConnectAuthenticationError:
        raise
    except Exception as e:  # noqa: BLE001
        if "404" in str(e) or "Not Found" in str(e):
            return None
        raise


def _walk(obj: Any, depth: int = 0):
    if depth > 6:
        return
    if isinstance(obj, dict):
        for k, v in obj.items():
            yield k, v
            yield from _walk(v, depth + 1)
    elif isinstance(obj, list):
        for v in obj:
            yield from _walk(v, depth + 1)


def _first(obj: Any, *keys: str) -> Any:
    want = {k.lower() for k in keys}
    for k, v in _walk(obj):
        if isinstance(k, str) and k.lower() in want and v not in (None, "", [], {}):
            return v
    return None


def _keys_seen(*objs: Any, limit: int = 80) -> list[str]:
    seen: set[str] = set()
    for o in objs:
        for k, _ in _walk(o):
            if isinstance(k, str):
                seen.add(k)
    return sorted(seen)[:limit]


def _as_date(v: Any) -> Optional[_date]:
    if isinstance(v, str) and len(v) >= 10:
        try:
            return _date.fromisoformat(v[:10])
        except ValueError:
            return None
    if isinstance(v, (int, float)) and v > 1e11:          # epoch en ms
        return datetime.fromtimestamp(v / 1000, timezone.utc).date()
    return None


def _cycle_day_to_date(v: Any, start: Optional[_date]) -> Optional[str]:
    """Convierte 'día del ciclo' (int, 1 = primer día de regla) o fecha a ISO."""
    d = _as_date(v)
    if d:
        return d.isoformat()
    if isinstance(v, int) and not isinstance(v, bool) and start and 0 < v < 120:
        return (start + timedelta(days=v - 1)).isoformat()
    return None


_PHASE_MAP = (("menstru", "menstrual"), ("period", "menstrual"), ("bleed", "menstrual"),
              ("follic", "folicular"), ("fertil", "ventana_fertil"),
              ("ovul", "ovulacion"), ("lute", "lutea"), ("pregnan", "embarazo"))


def _phase_key(raw: Any) -> Optional[str]:
    if isinstance(raw, dict):
        raw = _first(raw, "phaseType", "type", "name", "phase")
    if not isinstance(raw, str):
        return None
    low = raw.lower()
    for needle, key in _PHASE_MAP:
        if needle in low:
            return key
    return None


def _parse_cycle_summary(summary: Any, dayview: Any) -> dict:
    src = {"summary": summary, "dayview": dayview}
    start = _as_date(_first(src, "startDate", "cycleStartDate", "periodStartDate",
                            "currentCycleStartDate", "cycleStartCalendarDate"))
    phase_raw = _first(src, "currentPhase", "currentPhaseType", "phaseType", "phase")
    if isinstance(phase_raw, dict):
        phase_raw = _first(phase_raw, "phaseType", "type", "name")
    out = {
        "day_in_cycle": _first(src, "dayInCycle", "cycleDay", "currentDayInCycle"),
        "phase_garmin": phase_raw,
        "phase": _phase_key(phase_raw),
        "days_until_next_phase": _first(src, "daysUntilNextPhase"),
        "cycle_type": _first(src, "cycleType"),
        "cycle_start": start.isoformat() if start else None,
        "predicted_cycle_length": _first(src, "predictedCycleLength", "cycleLength",
                                         "averageCycleLength"),
        "period_length": _first(src, "periodLength", "predictedPeriodLength",
                                "averagePeriodLength"),
    }
    fw = _first(src, "fertileWindowStart", "fertileWindowStartDate",
                "fertileWindowStartDay", "predictedFertileWindowStart")
    fw_len = _first(src, "lengthOfFertileWindow", "fertileWindowLength")
    fw_start = _cycle_day_to_date(fw, start)
    out["fertile_window_garmin"] = None
    if fw_start:
        end = None
        if isinstance(fw_len, int) and not isinstance(fw_len, bool):
            end = (_iso(fw_start) + timedelta(days=fw_len - 1)).isoformat()
        out["fertile_window_garmin"] = {"start": fw_start, "end": end, "length_days": fw_len}
    out["ovulation_garmin"] = _cycle_day_to_date(
        _first(src, "ovulationDate", "predictedOvulationDate", "ovulationDay",
               "estimatedOvulationDate"), start)
    out["next_period_garmin"] = _cycle_day_to_date(
        _first(src, "nextPeriodStartDate", "predictedNextPeriodStartDate",
               "nextPredictedPeriodStartDate", "predictedPeriodStartDate"), start)
    log = _first(dayview, "dayLog") if dayview else None
    if isinstance(log, dict):
        out["day_log"] = {k: v for k, v in log.items()
                          if k.lower() not in _PRIVATE_LOG_KEYS
                          and k.lower() in {"flow", "symptoms", "moods", "discharge",
                                            "ovulationday", "calendardate"}
                          and v not in (None, [], "")} or None
    return out


def _cycle_starts(calendar: Any, today: Optional[_date] = None) -> list[dict]:
    """Ciclos (inicio, duración, regla, si es predicción) en la respuesta del
    calendario, sea cual sea su anidación. Los que empiezan después de hoy se marcan
    como predicción."""
    found: dict[str, dict] = {}

    def visit(o, depth=0):
        if depth > 6:
            return
        if isinstance(o, dict):
            st = None
            for k in ("startDate", "cycleStartDate", "periodStartDate"):
                st = _as_date(o.get(k))
                if st:
                    break
            if st:
                pred = o.get("isPredicted", o.get("predicted", o.get("isPredictedCycle")))
                rec = found.setdefault(st.isoformat(), {"start": st.isoformat()})
                for src_k, dst in (("cycleLength", "cycle_length"),
                                   ("actualCycleLength", "cycle_length"),
                                   ("periodLength", "period_length"),
                                   ("actualPeriodLength", "period_length")):
                    if isinstance(o.get(src_k), int) and dst not in rec:
                        rec[dst] = o[src_k]
                if pred is not None:
                    rec["predicted"] = bool(pred)
            for v in o.values():
                visit(v, depth + 1)
        elif isinstance(o, list):
            for v in o:
                visit(v, depth + 1)

    visit(calendar)
    cycles = sorted(found.values(), key=lambda c: c["start"])
    if today:
        for c in cycles:
            if _iso(c["start"]) > today:
                c["predicted"] = True
    for a, b in zip(cycles, cycles[1:]):         # duración real entre inicios confirmados
        if not a.get("predicted") and not b.get("predicted") and "cycle_length" not in a:
            a["cycle_length"] = (_iso(b["start"]) - _iso(a["start"])).days
    return cycles


def _cycle_brief(cdate: str) -> Optional[dict]:
    """Fase y día del ciclo para chequeos rápidos (morning_check, calibración).
    None si la cuenta no registra ciclo; se recuerda 6 h para no repetir llamadas."""
    now = datetime.now(timezone.utc).timestamp()
    if _CYCLE_STATE.get("off_until", 0) > now:
        return None
    summary = _cycle_get(f"{_CYCLE_PATH}/summary/{cdate}")
    parsed = _parse_cycle_summary(summary, None) if summary else {}
    if not parsed or (parsed.get("day_in_cycle") is None and not parsed.get("phase_garmin")):
        _CYCLE_STATE["off_until"] = now + 6 * 3600
        return None
    return {k: parsed.get(k) for k in ("day_in_cycle", "phase", "phase_garmin",
                                       "days_until_next_phase", "cycle_type",
                                       "fertile_window_garmin", "next_period_garmin")}


def _training_notes(phase: Optional[str], cycle_type: Any, late_luteal: bool,
                    symptoms: Optional[list], temp_luteal: bool) -> list[str]:
    ctype = str(cycle_type or "").upper()
    if "PREGNAN" in ctype or phase == "embarazo":
        return ["Embarazo registrado: la carga de entrenamiento debe seguir las "
                "indicaciones de su obstetra; no se aplican reglas por fase."]
    notes = ["En promedio, el efecto de la fase sobre el rendimiento es trivial y muy "
             "variable (McNulty 2020) y no se ha demostrado sobre fuerza ni hipertrofia "
             "(Colenso-Semple 2023): no reprogramar por calendario; ajustar por síntomas, "
             "readiness y la respuesta propia de cada ciclo."]
    if symptoms:
        notes.append("Síntomas registrados hoy (" + ", ".join(map(str, symptoms)) + "): "
                     "si molestan, cambiar la sesión clave por rodaje suave o moverla 1–2 "
                     "días; el volumen aeróbico suave suele tolerarse bien.")
    if any(t in ctype for t in ("HORMON", "CONTRACEP", "BIRTH")):
        notes.append("Anticoncepción hormonal: no hay fases ováricas naturales; usa "
                     "readiness/HRV como siempre. La semana de descanso puede traer "
                     "sangrado y síntomas: ajusta por cómo se siente.")
        return notes
    if phase == "menstrual":
        if not symptoms:
            notes.append("Fase menstrual sin síntomas registrados: entrenar según lo "
                         "previsto.")
        notes.append("Si el sangrado es abundante en cada ciclo, conviene revisar el "
                     "hierro con su médico.")
    elif phase in ("folicular", "ventana_fertil", "ovulacion"):
        notes.append("Fase folicular/periovulatoria: sin restricción específica; buen "
                     "momento para sesiones clave si se siente bien (respuesta individual).")
    if phase == "lutea" or temp_luteal:
        notes.append("Fase lútea: temperatura central ~0,3–0,5 °C más alta y peor tolerancia "
                     "al calor (Giersch 2020). Con calor o humedad, controla por FC/RPE y no "
                     "por ritmo, hidrata más y evita la calidad en las horas de más calor.")
        notes.append("HRV más baja y FC en reposo más alta son esperables en la fase lútea "
                     "(Schmalenberger 2020): compáralas con la fase lútea de ciclos previos "
                     "antes de leerlas como fatiga o mala recuperación.")
    if late_luteal:
        notes.append("Fase lútea tardía (últimos ~5 días antes de la regla): si aparecen "
                     "síntomas premenstruales, deja flexible el día de la sesión de calidad.")
    return notes


_RO_CYCLE = {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True,
             "openWorldHint": True}


@mcp.tool(name="garmin_get_skin_temperature",
          annotations={"title": "Temperatura de la piel (noches)", **_RO_CYCLE})
def garmin_get_skin_temperature(start_date: Optional[str] = None,
                                end_date: Optional[str] = None) -> dict:
    """Desviación nocturna de la temperatura de la piel frente a la línea base personal
    (°C), noche a noche, con resumen y detección del desplazamiento térmico bifásico
    (regla 3 sobre 6) que suele marcar el paso a la fase lútea.

    Solo dispositivos con sensor de temperatura de la piel (Elevate Gen 5 de fēnix 7 Pro/8,
    epix Pro, Venu 3/4, Venu X1, Forerunner 570/970, Index Sleep Monitor, y la banda CIRQA).
    Los Forerunner 965/265 no la miden. La última noche se compara con tus noches previas
    (media ± 2 DE): por encima, pregunta por síntomas; también la suben el alcohol, una cena
    tarde o un cuarto caluroso.

    Args:
        start_date: Fecha inicial ISO. Por defecto 35 días antes de end_date.
        end_date: Fecha final ISO. Por defecto hoy.

    Límite: 186 noches (1 llamada por noche, 4 en paralelo).
    """
    try:
        d1 = _iso(_d(end_date))
        d0 = _iso(start_date) if start_date else d1 - timedelta(days=34)
        if d0 > d1:
            return {"error": "start_date no puede ser posterior a end_date."}
        if (d1 - d0).days + 1 > SKIN_MAX_DAYS:
            return {"error": f"Rango demasiado amplio (máx. {SKIN_MAX_DAYS} noches)."}
        s = _skin_series(d0, d1)
        out: dict[str, Any] = {"start": d0.isoformat(), "end": d1.isoformat(),
                               "unit": "°C de desviación frente a la línea base",
                               "supported": s["supported"], "count": len(s["nights"]),
                               "nights": s["nights"]}
        if not s["supported"]:
            out["note"] = ("Sin datos de temperatura de la piel en las últimas noches: el "
                           "dispositivo no tiene el sensor (p. ej. Forerunner 965/265) o no se "
                           "usó para dormir.")
            return out
        vals = [n["deviation_c"] for n in s["nights"]]
        out["summary"] = {"mean": round(sum(vals) / len(vals), 2), "min": min(vals),
                          "max": max(vals), "last": vals[-1]}
        out["temperature_shifts"] = _temp_shifts(s["nights"])
        flag = _skin_flag(s["nights"])
        if flag:
            out["last_night_vs_usual"] = flag
            if flag.get("high"):
                out["alert"] = flag["note"]
        return out
    except Exception as e:  # noqa: BLE001
        return _err(e)


@mcp.tool(name="garmin_get_menstrual_cycle",
          annotations={"title": "Ciclo menstrual (día)", **_RO_CYCLE})
def garmin_get_menstrual_cycle(date: Optional[str] = None) -> dict:
    """Lo que Garmin Connect registra del ciclo menstrual para un día: día del ciclo,
    fase, días hasta la siguiente fase, tipo de ciclo, ventana fértil y próxima regla
    previstas por Garmin, y el registro del día (flujo, síntomas, ánimo, flujo vaginal).
    No devuelve actividad sexual ni notas libres.

    Requiere tener activado el seguimiento del ciclo en Garmin Connect.

    Args:
        date: Fecha ISO 'YYYY-MM-DD'. Por defecto hoy.
    """
    cdate = _d(date)
    try:
        summary = _cycle_get(f"{_CYCLE_PATH}/summary/{cdate}")
        dayview = _cycle_get(f"{_CYCLE_PATH}/dayview/{cdate}", todayDate=_today())
        if not summary and not dayview:
            return {"date": cdate, "tracking": False,
                    "note": "Garmin no devuelve datos de ciclo: activa el seguimiento del "
                            "ciclo menstrual en Garmin Connect (Salud de la mujer)."}
        parsed = _parse_cycle_summary(summary, dayview)
        return {"date": cdate, "tracking": True, **parsed,
                "garmin_fields_seen": _keys_seen(summary, dayview),
                "disclaimer": CYCLE_DISCLAIMER}
    except Exception as e:  # noqa: BLE001
        return _err(e)


@mcp.tool(name="garmin_cycle_insights",
          annotations={"title": "Ciclo, ovulación y entrenamiento", **_RO_CYCLE})
def garmin_cycle_insights(date: Optional[str] = None, lookback_days: int = 60) -> dict:
    """Integra ciclo menstrual y temperatura de la piel para PLANIFICAR ENTRENAMIENTOS:
    fase actual, predicción de ovulación y ventana fértil (la de Garmin, una estimación
    propia por calendario con la duración media de los ciclos y, si el reloj mide
    temperatura de la piel, la confirmación retrospectiva por desplazamiento térmico)
    y consideraciones de entrenamiento basadas en evidencia, con referencias.

    Úsala antes de planificar la semana o de crear entrenamientos de una usuaria que
    registra su ciclo. No es un método anticonceptivo ni un dispositivo médico.

    Args:
        date: Fecha ISO 'YYYY-MM-DD'. Por defecto hoy.
        lookback_days: Días hacia atrás para historial de ciclos (30–90) y noches de
            temperatura (hasta 45). Por defecto 60.
    """
    cdate = _d(date)
    today = _iso(cdate)
    look = max(30, min(int(lookback_days or 60), CYCLE_CAL_MAX_DAYS))
    out: dict[str, Any] = {"date": cdate, "_notes": {}}
    try:
        summary = _cycle_get(f"{_CYCLE_PATH}/summary/{cdate}")
        dayview = _cycle_get(f"{_CYCLE_PATH}/dayview/{cdate}", todayDate=_today())
    except Exception as e:  # noqa: BLE001
        return _err(e)
    cur = _parse_cycle_summary(summary, dayview) if (summary or dayview) else {}
    tracking = bool(cur.get("day_in_cycle") or cur.get("phase_garmin")
                    or cur.get("cycle_start"))

    cycles: list[dict] = []
    if tracking:
        try:
            cal = _cycle_get(f"{_CYCLE_PATH}/calendar/"
                             f"{(today - timedelta(days=look - 1)).isoformat()}/{cdate}")
            cycles = _cycle_starts(cal, today)
        except Exception as e:  # noqa: BLE001
            out["_notes"]["calendar"] = f"{type(e).__name__}: {_scrub(e)}"

    skin = {"nights": [], "supported": False}
    try:
        skin = _skin_series(today - timedelta(days=min(look, 45) - 1), today)
    except Exception as e:  # noqa: BLE001
        out["_notes"]["skin_temperature"] = f"{type(e).__name__}: {_scrub(e)}"
    shifts = _temp_shifts(skin["nights"]) if skin["supported"] else []

    if not tracking and not skin["supported"]:
        return {"date": cdate, "tracking": False, "skin_temperature_supported": False,
                "note": "Sin seguimiento del ciclo en Garmin Connect y sin temperatura de "
                        "la piel: no hay datos para estimar fases. Actívalo en Garmin "
                        "Connect (Salud de la mujer) si aplica."}

    # Inicio del ciclo actual y duraciones confirmadas.
    start = _as_date(cur.get("cycle_start"))
    if not start and isinstance(cur.get("day_in_cycle"), int):
        start = today - timedelta(days=cur["day_in_cycle"] - 1)
    if not start:
        past = [c for c in cycles if not c.get("predicted") and _iso(c["start"]) <= today]
        start = _iso(past[-1]["start"]) if past else None
    lengths = [c["cycle_length"] for c in cycles
               if not c.get("predicted") and isinstance(c.get("cycle_length"), int)
               and 18 <= c["cycle_length"] <= 60][-6:]
    pred_len = cur.get("predicted_cycle_length")
    avg_len = round(sum(lengths) / len(lengths)) if lengths else (
        pred_len if isinstance(pred_len, int) else None)
    day = (today - start).days + 1 if start else cur.get("day_in_cycle")

    # Fase lútea personal: de la primera noche alta al siguiente inicio de regla.
    luteal_obs = []
    for s in shifts:
        nxt = [c for c in cycles if not c.get("predicted")
               and _iso(c["start"]) > _iso(s["first_high_night"])]
        if nxt:
            n = (_iso(nxt[0]["start"]) - _iso(s["estimated_ovulation"])).days - 1
            if 9 <= n <= 18:
                luteal_obs.append(n)
    luteal = round(sum(luteal_obs) / len(luteal_obs)) if luteal_obs else 14

    ctype = str(cur.get("cycle_type") or "").upper()
    no_ovulation = any(t in ctype for t in ("HORMON", "CONTRACEP", "BIRTH", "PREGNAN"))
    estimate = None
    if start and avg_len and not no_ovulation:
        lo = min(lengths) if lengths else avg_len
        hi = max(lengths) if lengths else avg_len
        ov = start + timedelta(days=avg_len - luteal - 1)   # 28 d y lútea 14 -> día 14
        estimate = {
            "method": f"calendario: duración media {avg_len} d"
                      + (f" (rango {lo}–{hi}, {len(lengths)} ciclos)" if lengths else
                         " (predicción de Garmin)")
                      + f"; fase lútea {luteal} d "
                      + ("personal (temperatura)" if luteal_obs else "estándar"),
            "next_period": (start + timedelta(days=avg_len)).isoformat(),
            "ovulation": ov.isoformat(),
            "fertile_window": {
                "start": (start + timedelta(days=lo - luteal - 6)).isoformat(),
                "end": (start + timedelta(days=hi - luteal - 1)).isoformat(),
                "basis": "6 días que terminan el día de ovulación (Wilcox 1995), "
                         "ampliados por la variabilidad de tus ciclos"},
        }

    this_shift = None
    if shifts:
        if start:
            cand = [s for s in shifts if _iso(s["first_high_night"]) > start]
        else:   # sin fecha de regla: solo un desplazamiento reciente (<= 16 noches)
            cand = [s for s in shifts if (today - _iso(s["first_high_night"])).days <= 16]
        this_shift = cand[-1] if cand else None

    # Fase final: la temperatura (medida) manda sobre el calendario (Garmin o propio).
    phase = cur.get("phase")
    phase_note = None
    if this_shift and phase in (None, "folicular", "ventana_fertil", "ovulacion"):
        if phase:
            phase_note = (f"Garmin indica '{cur.get('phase_garmin')}', pero la temperatura "
                          f"ya confirmó el paso a fase lútea desde "
                          f"{this_shift['first_high_night']}.")
        phase = "lutea"
    if not phase and day and estimate:
        per = cur.get("period_length") if isinstance(cur.get("period_length"), int) else 5
        fw0, fw1 = (_iso(estimate["fertile_window"]["start"]),
                    _iso(estimate["fertile_window"]["end"]))
        phase = ("menstrual" if day <= per else "folicular" if today < fw0
                 else "ventana_fertil" if today <= fw1 else "lutea")
    next_period = cur.get("next_period_garmin") or (estimate or {}).get("next_period")
    days_to_period = (_iso(next_period) - today).days if next_period else None
    late_luteal = phase == "lutea" and days_to_period is not None and 0 <= days_to_period <= 5
    symptoms = ((cur.get("day_log") or {}).get("symptoms") or None)

    out.update({
        "tracking": tracking,
        "cycle_type": cur.get("cycle_type"),
        "cycle_start": start.isoformat() if start else None,
        "day_in_cycle": day,
        "phase": phase,
        "phase_source": ("temperatura" if this_shift and phase == "lutea"
                         and (phase_note or not cur.get("phase")) else
                         "garmin" if cur.get("phase") else
                         "calendario" if phase else None),
        "phase_note": phase_note,
        "late_luteal": late_luteal,
        "days_to_next_period": days_to_period,
        "garmin_prediction": {"fertile_window": cur.get("fertile_window_garmin"),
                              "ovulation": cur.get("ovulation_garmin"),
                              "next_period": cur.get("next_period_garmin"),
                              "days_until_next_phase": cur.get("days_until_next_phase")}
        if tracking else None,
        "calendar_estimate": estimate if estimate else (
            {"note": "Sin estimación de ovulación: con anticoncepción hormonal o embarazo "
                     "no hay ciclo ovulatorio natural."} if no_ovulation else None),
        "past_cycles": [c for c in cycles if not c.get("predicted")][-6:],
        "skin_temperature": {
            "supported": skin["supported"],
            "last_night_c": skin["nights"][-1]["deviation_c"] if skin["nights"] else None,
            "shift_this_cycle": this_shift,
            "ovulation_confirmed": bool(this_shift),
            "note": ("La temperatura confirma la ovulación a posteriori (tras 3 noches "
                     "altas); no la anticipa.") if skin["supported"] else
                    "El dispositivo no registra temperatura de la piel (p. ej. Forerunner 965).",
        },
        "day_log": cur.get("day_log"),
        "training_considerations": _training_notes(phase, cur.get("cycle_type"),
                                                   late_luteal, symptoms,
                                                   bool(this_shift)),
        "disclaimer": CYCLE_DISCLAIMER,
        "references": CYCLE_REFERENCES,
    })
    if tracking and not cur.get("phase") and not cur.get("fertile_window_garmin"):
        out["garmin_fields_seen"] = _keys_seen(summary, dayview)
    if not out["_notes"]:
        out.pop("_notes")
    return out


# --------------------------------------------------------------------------- #
# Análisis de VFC (HRV) frente al rango normal personal
# --------------------------------------------------------------------------- #
# Método (ver HRV_REFERENCES):
#  - ln rMSSD de la VFC nocturna de Garmin (la transformación logarítmica reduce la
#    heterocedasticidad; AIS 2023).
#  - Línea base = media de 7 días (≥3 noches; Plews 2012/2013, AIS 2023).
#  - Rango normal = media de los últimos 90 días ± 0,5 DE (Vesterinen 2016: media ±
#    0,5·DE; AIS 2023: ventana de ~60 días y SWC = 0,5·CV). 90 por defecto para que un
#    período atípico de unas semanas no se vuelva toda la referencia; configurable con
#    reference_days. Provisional con menos de 42 noches.
#  - Referencia de largo plazo de 180 días: si el estado frente al rango corto no
#    coincide con el de 180 días (o sus medias se separan más de 1 DE), la referencia
#    está desplazada (reference_shift). Entonces una FC en reposo o una VFC normalizada
#    "below" solo cuentan si también lo son frente a los 180 días: así un regreso a tu
#    normal tras semanas atípicas no se lee como fatiga ni saturación.
#  - FC en reposo con la misma lógica; VFC normalizada = ln rMSSD / RR (s)
#    (Buchheit 2014; Plews 2017); CV de 7 días del ln rMSSD (Plews 2012).
#  - Correlación ln rMSSD–RR en 2 y 6 semanas para la saturación parasimpática
#    (Plews 2017; Altini).
# Se interpreta la TENDENCIA (línea base), no la noche suelta, y las sensaciones
# mandan sobre los datos (Alfonso 2025). La VFC sirve sobre todo para frenar.

HRV_RANGE_DAYS = 90       # ventana del rango normal (configurable: reference_days)
HRV_RANGE_MIN_DAYS, HRV_RANGE_MAX_DAYS = 42, 180
HRV_LONG_DAYS = 180       # referencia de largo plazo
HRV_SHIFT_SD = 1.0        # medias separadas más de 1 DE (de 180 días): referencia desplazada
HRV_BASE_DAYS = 7
HRV_MIN_WEEK = 3          # noches mínimas en 7 días para una línea base válida
HRV_MIN_RANGE = 21        # noches mínimas para un rango normal
HRV_FULL_RANGE = 42       # por debajo, el rango es provisional
HRV_SWC_SD = 0.5          # ancho del rango: media ± 0,5 DE
HRV_CV_SD = 1.0           # CV "alto" o "bajo": ± 1 DE de sus propios valores (sin consenso)
HRV_SAT_R = 0.2           # correlación ln rMSSD–RR por debajo de esto: posible saturación
HRV_FAR_SD = 1.0          # por encima de media + 1 DE: VFC anormalmente alta (no solo alta)
# Pausa de entrenamiento: carga de los últimos 14 días frente a los 42 anteriores (por semana).
# Por debajo de la mitad, VFC baja o FC en reposo alta es desentrenamiento, no un estrés: el
# volumen plasmático cae sin entrenar (Coyle 1986), la VFC lo sigue (Buchheit 2009/2011) y
# 4 semanas sin entrenar bajaron la VFC en reposo (Pereira 2016). Se retoma progresivo.
BREAK_RECENT_DAYS, BREAK_PREV_DAYS, BREAK_RATIO = 14, 42, 0.5
BREAK_PATTERNS = {"estres_grande", "fatiga_acumulada", "fc_reposo_alta"}
# Cambio de dispositivo (otro sensor de VFC/FC en reposo): fecha en GARMIN_DEVICE_CHANGE o en
# el argumento device_change. Con 21 noches del nuevo, si su media se aleja más de 1 DE de
# la de antes, el rango se rehace solo con noches del dispositivo nuevo.
DEVICE_CHANGE_ENV = "GARMIN_DEVICE_CHANGE"
HRV_DISCLAIMER = (
    "Indicadores de entrenamiento, no un dispositivo médico. La VFC nocturna de muñeca "
    "tiene error frente al ECG: usa la tendencia frente a tu propio rango, no el valor "
    "absoluto ni comparaciones con otras personas.")
HRV_REFERENCES = [
    "Kiviniemi AM et al. Eur J Appl Physiol 2007;101:743-51. doi:10.1007/s00421-007-0552-2",
    "Plews DJ et al. Eur J Appl Physiol 2012;112:3729-41. doi:10.1007/s00421-012-2354-4",
    "Plews DJ et al. Sports Med 2013;43:773-81. doi:10.1007/s40279-013-0071-8",
    "Le Meur Y et al. Med Sci Sports Exerc 2013;45:2061-71. "
    "doi:10.1249/MSS.0b013e3182980125",
    "Buchheit M. Front Physiol 2014;5:73. doi:10.3389/fphys.2014.00073",
    "Vesterinen V et al. Med Sci Sports Exerc 2016;48:1347-54. "
    "doi:10.1249/MSS.0000000000000910",
    "Plews DJ et al. Int J Sports Physiol Perform 2017;12:697-703. "
    "doi:10.1123/ijspp.2016-0343",
    "Javaloyes A et al. Int J Sports Physiol Perform 2019;14:23-32. "
    "doi:10.1123/ijspp.2018-0122",
    "Hautala AJ et al. Am J Physiol Heart Circ Physiol 2003;285:H1747-52. "
    "doi:10.1152/ajpheart.00202.2003",
    "Bellenger C et al. AIS Best Practice Guidelines: resting HR and HRV in athletes, 2023",
    "Bulte KR et al. Int J Sports Physiol Perform 2025;20:918-24. "
    "doi:10.1123/ijspp.2024-0362",
    "Alfonso C et al. Sci Rep 2025;15:34023. doi:10.1038/s41598-025-13540-z",
    "Coyle EF et al. J Appl Physiol 1986;60:95-9. doi:10.1152/jappl.1986.60.1.95",
    "Buchheit M et al. Eur J Appl Physiol 2009;105:471-81. doi:10.1007/s00421-008-0925-1",
    "Buchheit M et al. Scand J Med Sci Sports 2011;21:e477-85. "
    "doi:10.1111/j.1600-0838.2011.01378.x",
    "Pereira LA et al. J Sports Med Phys Fitness 2016;56:1583-91. PMID 26986993",
    "Smarr BL et al. Sci Rep 2020;10:21640. doi:10.1038/s41598-020-78355-6",
    "Mitratza M et al. Lancet Digit Health 2022;4:e370-83. doi:10.1016/S2589-7500(22)00019-X",
    "Dial MB et al. Physiol Rep 2025;13:e70527. doi:10.14814/phy2.70527",
    "Altini M. HRV4Training (hrv4training.substack.com): rango normal, VFC normalizada, CV",
]


def _mean_sd(vals: list[float]) -> tuple[Optional[float], Optional[float]]:
    n = len(vals)
    if n == 0:
        return None, None
    m = sum(vals) / n
    if n < 2:
        return m, None
    return m, math.sqrt(sum((v - m) ** 2 for v in vals) / (n - 1))


def _pearson(xs: list[float], ys: list[float]) -> Optional[float]:
    n = len(xs)
    if n < 3:
        return None
    mx, my = sum(xs) / n, sum(ys) / n
    sxy = sum((x - mx) * (y - my) for x, y in zip(xs, ys))
    sxx = sum((x - mx) ** 2 for x in xs)
    syy = sum((y - my) ** 2 for y in ys)
    if sxx <= 0 or syy <= 0:
        return None
    return sxy / math.sqrt(sxx * syy)


def _band(vals: list[float], k: float = HRV_SWC_SD) -> Optional[dict]:
    m, sd = _mean_sd(vals)
    if m is None or sd is None:
        return None
    return {"mean": m, "sd": sd, "low": m - k * sd, "high": m + k * sd, "n": len(vals)}


def _where(v: Optional[float], band: Optional[dict]) -> Optional[str]:
    if v is None or not band:
        return None
    return "below" if v < band["low"] else "above" if v > band["high"] else "within"


def _window(series: dict[str, float], end: _date, days: int) -> list[float]:
    return [series[d] for d in _days(end - timedelta(days=days - 1), end) if d in series]


def _hrv_inputs(d0: _date, d1: _date) -> tuple[dict, dict, dict]:
    """Series por fecha: ln rMSSD, FC en reposo y valores de Garmin (estado y banda)."""
    hrv, _ = _daily_series("hrv", d0, d1)
    rhr, _ = _daily_series("resting_hr", d0, d1)
    ln = {d: math.log(r["last_night_avg"]) for d, r in hrv.items()
          if isinstance(r.get("last_night_avg"), (int, float)) and r["last_night_avg"] > 0}
    hr = {d: float(r["resting_hr"]) for d, r in rhr.items()
          if isinstance(r.get("resting_hr"), (int, float)) and 25 <= r["resting_hr"] <= 120}
    return ln, hr, hrv


def _device_change_date(arg: Optional[str], d1: _date) -> Optional[_date]:
    """Fecha del cambio de dispositivo: el argumento o la variable de entorno. Solo cuenta
    si cae dentro de los 180 días que mira el análisis."""
    raw = (arg or os.environ.get(DEVICE_CHANGE_ENV) or "").strip()
    if not raw:
        return None
    try:
        dc = _iso(raw[:10])
    except Exception:  # noqa: BLE001 — fecha mal escrita: se ignora
        return None
    if dc > d1 or (d1 - dc).days >= HRV_LONG_DAYS:
        return None
    return dc


def _device_split(ln: dict, hr: dict, dc: _date, ref_days: int) -> tuple[dict, dict, dict]:
    """Compara las noches del dispositivo nuevo (desde dc) con las de antes. Con un
    escalón (> 1 DE) y noches suficientes, deja solo las noches nuevas."""
    cut = dc.isoformat()
    start = (dc - timedelta(days=ref_days)).isoformat()

    def stats(series: dict) -> dict:
        after = [v for d, v in series.items() if d >= cut]
        before = [v for d, v in series.items() if start <= d < cut]
        mb, sdb = _mean_sd(before)
        ma = sum(after) / len(after) if after else None
        diff = (ma - mb) / sdb if (ma is not None and mb is not None and sdb) else None
        return {"after": len(after), "before": len(before), "mean_after": ma,
                "mean_before": mb, "diff_sd": diff}

    sh, sr = stats(ln), stats(hr)
    nights = sh["after"]
    step = any(x["diff_sd"] is not None and abs(x["diff_sd"]) > HRV_SHIFT_SD for x in (sh, sr))
    rebuilt = nights >= HRV_MIN_RANGE and step
    info: dict[str, Any] = {
        "date": cut, "nights_with_new_device": nights,
        "hrv_mean_ms_before": round(math.exp(sh["mean_before"])) if sh["mean_before"] is not None else None,
        "hrv_mean_ms_after": round(math.exp(sh["mean_after"])) if sh["mean_after"] is not None else None,
        "resting_hr_mean_before": round(sr["mean_before"], 1) if sr["mean_before"] is not None else None,
        "resting_hr_mean_after": round(sr["mean_after"], 1) if sr["mean_after"] is not None else None,
        "difference_sd": {"hrv": round(sh["diff_sd"], 2) if sh["diff_sd"] is not None else None,
                          "resting_hr": round(sr["diff_sd"], 2) if sr["diff_sd"] is not None else None},
        "in_transition": nights < HRV_MIN_RANGE,
        "step": step if nights >= HRV_MIN_RANGE else None,
        "range_rebuilt": rebuilt,
    }
    if rebuilt:
        info["note"] = ("El dispositivo nuevo mide distinto (más de 1 DE): el rango se rehízo "
                        "solo con sus noches.")
        return ({d: v for d, v in ln.items() if d >= cut},
                {d: v for d, v in hr.items() if d >= cut}, info)
    if nights < HRV_MIN_RANGE:
        info["note"] = (f"Transición de sensor: {nights} de {HRV_MIN_RANGE} noches con el "
                        "dispositivo nuevo. Un cambio frente a tu rango puede ser del sensor y "
                        "no tuyo: decide por sensaciones.")
    else:
        info["note"] = "El dispositivo nuevo mide como el anterior: se mantiene el rango."
    return ln, hr, info


SKIN_FLAG_MIN_NIGHTS, SKIN_FLAG_PREV, SKIN_FLAG_SD = 14, 28, 2.0


def _skin_flag(nights: list[dict]) -> Optional[dict]:
    """Última noche de temperatura de la piel frente a tus noches previas (media ± 2 DE de
    hasta 28). No hay umbral validado para wearables: es una señal para preguntar por
    síntomas, no un diagnóstico (Smarr 2020; Mitratza 2022)."""
    pts = [n for n in nights if isinstance(n.get("deviation_c"), (int, float))]
    if not pts:
        return None
    last, prev = pts[-1], [n["deviation_c"] for n in pts[:-1]][-SKIN_FLAG_PREV:]
    out: dict[str, Any] = {"date": last["date"], "deviation_c": last["deviation_c"],
                           "nights_used": len(prev)}
    if len(prev) < SKIN_FLAG_MIN_NIGHTS:
        out.update(high=None, note=f"Construyendo tu rango de temperatura: {len(prev)} de "
                                   f"{SKIN_FLAG_MIN_NIGHTS} noches.")
        return out
    m, sd = _mean_sd(prev)
    hi = m + SKIN_FLAG_SD * (sd or 0)
    out.update(usual_range_c=[round(m - SKIN_FLAG_SD * (sd or 0), 2), round(hi, 2)],
               high=last["deviation_c"] > hi)
    if out["high"]:
        out["note"] = ("Temperatura de la piel por encima de tu rango anoche: pregunta por "
                       "síntomas (fiebre, malestar, garganta). Con síntomas, descanso. También "
                       "la suben el alcohol, una cena tarde, un cuarto caluroso o, en mujeres, "
                       "la fase lútea.")
    return out


def _training_break(d1: _date) -> Optional[dict]:
    """Carga semanal reciente frente a la habitual, con la carga de Garmin de cada
    actividad (o los km de carrera si no hay carga). None si no hay historial."""
    start = d1 - timedelta(days=BREAK_RECENT_DAYS + BREAK_PREV_DAYS - 1)
    items = _call("get_activities_by_date", start.isoformat(), d1.isoformat(), None)
    items = items if isinstance(items, list) else []
    rows = []
    for a in items:
        day = str(a.get("startTimeLocal") or "")[:10]
        if not day:
            continue
        typ = str((a.get("activityType") or {}).get("typeKey") or "")
        rows.append((day, a.get("activityTrainingLoad"), "running" in typ,
                     (a.get("distance") or 0) / 1000.0))
    use_load = any(isinstance(load, (int, float)) for _, load, _, _ in rows)
    cut = (d1 - timedelta(days=BREAK_RECENT_DAYS)).isoformat()

    def val(load, run, km):
        return (load or 0) if use_load else (km if run else 0)

    recent = sum(val(*r[1:]) for r in rows if r[0] > cut) / (BREAK_RECENT_DAYS / 7)
    prev = sum(val(*r[1:]) for r in rows if r[0] <= cut) / (BREAK_PREV_DAYS / 7)
    if prev <= 0:
        return None
    ratio = recent / prev
    return {"unit": "carga" if use_load else "km", "weekly_recent": round(recent),
            "weekly_previous": round(prev), "ratio": round(ratio, 2),
            "active": ratio < BREAK_RATIO,
            "rule": "Últimos 14 días frente a los 42 anteriores, por semana; pausa si es "
                    "menos de la mitad."}


def _hrv_pattern(h: Optional[str], r: Optional[str], ratio: Optional[str],
                 cv: Optional[str], sat: bool, rhr_low_side: bool,
                 far_above: bool = False) -> dict:
    """Patrón e indicación para el día (Buchheit 2014, tabla 2; Plews 2012/2017; Altini)."""
    if h is None:
        if r == "above":
            return {"pattern": "fc_reposo_alta",
                    "meaning": "FC en reposo por encima de tu rango: suele anticipar un estrés "
                               "grande (enfermedad, mal sueño, alcohol, viaje, calor).",
                    "intensity": "cautela",
                    "advice": "Sin VFC disponible: si además te sientes mal, cambia la calidad "
                              "por rodaje suave."}
        return {"pattern": "sin_vfc",
                "meaning": "No hay VFC suficiente; la FC en reposo está en tu rango."
                if r == "within" else "No hay datos suficientes para un patrón.",
                "intensity": "según plan y sensaciones",
                "advice": "Decide por sensaciones; la FC en reposo sola es menos sensible."}
    if h == "below" and r == "above":
        return {"pattern": "estres_grande",
                "meaning": "VFC baja con FC en reposo alta: estrés importante (enfermedad, "
                           "mal sueño, alcohol, viaje, calor no habitual o carga excesiva).",
                "intensity": "solo suave o descanso",
                "advice": "Sin sesiones de calidad hasta que la línea base vuelva al rango. "
                          "Revisa síntomas; si hay fiebre o malestar, descanso."}
    if h == "below" and sat:
        return {"pattern": "saturacion_o_fatiga",
                "meaning": "VFC baja con FC en reposo baja y poca relación entre ambas: puede "
                           "ser saturación parasimpática (habitual en bloques de mucho "
                           "volumen; no es mala señal) o fatiga (p. ej. déficit calórico, "
                           "frío, bloque muy denso).",
                "intensity": "según sensaciones",
                "advice": "Si rindes y te sientes bien, sigue el plan. Si no, cambia la "
                          "calidad por suave. Una medición matinal sentado con banda de "
                          "pecho distingue mejor ambos casos."}
    if h == "below":
        resp = (" La variabilidad día a día ha subido: el sistema aún responde al estímulo."
                if cv == "high" else
                " Con poca variabilidad día a día: supresión sostenida; vigílala."
                if cv in ("within", "low") else "")
        return {"pattern": "fatiga_acumulada",
                "meaning": "Línea base de VFC por debajo de tu rango: es poco probable que "
                           "asimiles más intensidad ahora." + resp,
                "intensity": "sin intensidad",
                "advice": "Cambia las sesiones de intensidad por rodaje suave (si empiezas a "
                          "correr, un día libre) hasta que la línea base vuelva al rango. El "
                          "volumen suave suele tolerarse si te sientes bien."}
    if h == "above" and r == "above":
        return {"pattern": "vfc_alta_fc_alta",
                "meaning": "VFC y FC en reposo por encima de tu rango: patrón poco común. Al "
                           "inicio de un bloque tras una fase de mucha carga puede indicar "
                           "frescura; en otro contexto, fatiga acumulada.",
                "intensity": "sin añadir carga",
                "advice": "Decide por sensaciones y contexto; no añadas sesiones ni "
                          "intensidad hasta que vuelva al rango."}
    if h == "above" and r == "below" and not far_above:
        return {"pattern": "asimilando_bien",
                "meaning": "VFC algo por encima de tu rango con FC en reposo baja: patrón "
                           "habitual cuando se asimila bien el entrenamiento.",
                "intensity": "según plan",
                "advice": "Sigue el plan; no añadas carga por este dato."}
    if h == "above" and r == "below":
        return {"pattern": "vfc_anormalmente_alta",
                "meaning": "VFC por encima de tu rango con FC en reposo baja: tras un estrés "
                           "grande (carrera, accidente, bloque duro) suele ser el cuerpo "
                           "recuperándose, no una señal de estar fresco; también puede ser "
                           "sobrecarga funcional.",
                "intensity": "sin añadir carga",
                "advice": "No lo tomes como luz verde. Sigue el plan sin añadir sesiones ni "
                          "intensidad y vuelve a mirar en 2-3 días."}
    if h == "above":
        return {"pattern": "vfc_alta_estable",
                "meaning": "VFC por encima de tu rango con FC en reposo normal: suele "
                           "acompañarse de buenas sensaciones.",
                "intensity": "según plan",
                "advice": "Sigue el plan; no añadas carga por un solo dato. Si vienes de una "
                          "carrera o de un bloque muy duro, trátalo con cautela."}
    if r == "above":
        return {"pattern": "fc_reposo_alta",
                "meaning": "VFC en rango pero FC en reposo alta: la FC suele ser la primera "
                           "en reaccionar a estresores grandes (enfermedad, alcohol, viaje).",
                "intensity": "cautela",
                "advice": "Haz el plan con cautela; si además te sientes mal, cambia la "
                          "calidad por suave."}
    if ratio == "below" and rhr_low_side:
        return {"pattern": "vfc_normalizada_baja",
                "meaning": "FC en reposo bajando sin que la VFC suba (VFC normalizada baja): "
                           "puede ser fatiga que la VFC sola no muestra (déficit calórico, "
                           "frío, bloque denso) o saturación si llevas mucho volumen.",
                "intensity": "según sensaciones",
                "advice": "No añadas intensidad; si hay déficit calórico o un bloque denso, "
                          "prioriza recuperación."}
    if cv == "high":
        return {"pattern": "inestable",
                "meaning": "VFC en rango pero con más variación día a día de lo habitual: te "
                           "cuesta volver a tu normalidad entre sesiones (picos de carga, mal "
                           "sueño, estrés).",
                "intensity": "según plan, sin añadir carga",
                "advice": "Sigue el plan sin añadir carga; si la línea base empieza a bajar, "
                          "quita intensidad."}
    return {"pattern": "estable",
            "meaning": "VFC y FC en reposo en tu rango y estables: estás asimilando la carga.",
            "intensity": "según plan",
            "advice": "Sigue el plan. Si sigues así al empezar un bloque de carga, es buen "
                      "momento para hacerlo: una VFC base alta y estable se asocia a mejor "
                      "respuesta al entrenamiento."}


@_bg_tool(name="garmin_hrv_analysis",
          annotations={"title": "VFC frente a tu rango normal", **_RO_CYCLE})
def garmin_hrv_analysis(date: Optional[str] = None, include_days: bool = False,
                        reference_days: int = HRV_RANGE_DAYS,
                        device_change: Optional[str] = None) -> dict:
    """Interpreta la VFC (HRV) nocturna y la FC en reposo frente al rango normal del corredor.

    Úsala antes de una sesión de calidad, al planificar la semana o cuando la VFC "baja"
    preocupa. Línea base de 7 días (ln rMSSD) frente al rango normal de 90 días (media ±
    0,5 DE; configurable) y frente a una referencia de 180 días que detecta si el rango
    corto cayó en un período atípico (reference_shift), FC en reposo con la misma lógica, VFC
    normalizada por la FC (ln rMSSD / RR), coeficiente de variación de 7 días y la
    correlación VFC–RR (saturación parasimpática). Devuelve un patrón (estable, fatiga
    acumulada, estrés grande, saturación o fatiga, VFC anormalmente alta, inestable...)
    con la intensidad recomendada para hoy. Si vienes de una pausa de entrenamiento (2
    semanas con menos de la mitad de tu carga habitual), la VFC baja o la FC en reposo alta
    se leen como desentrenamiento y la indicación pasa a retoma progresiva (training_break).
    Tras un cambio de dispositivo (device_change o la variable GARMIN_DEVICE_CHANGE) compara
    el sensor nuevo con el anterior y, si mide distinto, rehace el rango con sus noches.
    Si hay temperatura de la piel, la compara con tus noches previas (skin_temp).

    Reglas: decide por la línea base, no por una noche suelta; la VFC sirve sobre todo
    para frenar (una VFC alta no es luz verde); si las sensaciones contradicen los datos,
    mandan las sensaciones. Sirve para cualquier nivel: cada métrica se compara con el
    propio rango del corredor, nunca con valores de población.

    Args:
        date: día a evaluar 'YYYY-MM-DD' (por defecto hoy).
        include_days: añade las últimas 14 noches (rMSSD y FC en reposo).
        reference_days: días del rango normal, de 42 a 180 (por defecto 90).
        device_change: fecha 'YYYY-MM-DD' en que cambiaste el dispositivo que mide la VFC
            nocturna (por defecto, la de GARMIN_DEVICE_CHANGE si existe).

    Returns:
        dict: {"date", "pattern", "meaning", "intensity_today", "advice", "hrv",
               "resting_hr", "normalized_hrv", "cv", "saturation_check", "training_break",
               "device_change", "skin_temp", "garmin",
               "reference", "reference_shift", "ask_the_runner", "data_quality", "references",
               "disclaimer"}.
    """
    try:
        d1 = _iso(date) if date else _iso(_today())
        try:
            ref_days = int(reference_days)
        except (TypeError, ValueError):
            raise ValueError("reference_days debe ser un número de días entre 42 y 180.")
        if not HRV_RANGE_MIN_DAYS <= ref_days <= HRV_RANGE_MAX_DAYS:
            raise ValueError("reference_days debe estar entre 42 y 180.")
        d0 = d1 - timedelta(days=max(ref_days, HRV_LONG_DAYS) + HRV_BASE_DAYS - 2)
        ln, hr, raw = _hrv_inputs(d0, d1)
        dc = _device_change_date(device_change, d1)
        dev_info = None
        if dc:
            ln, hr, dev_info = _device_split(ln, hr, dc, ref_days)
        rr = {d: 60.0 / v for d, v in hr.items()}                     # RR medio en s
        ratio = {d: ln[d] / rr[d] for d in ln if d in rr}

        # --- VFC: línea base de 7 días frente al rango de 60
        base_vals = _window(ln, d1, HRV_BASE_DAYS)
        range_vals = _window(ln, d1, ref_days)
        band = _band(range_vals) if len(range_vals) >= HRV_MIN_RANGE else None
        base = sum(base_vals) / len(base_vals) if len(base_vals) >= HRV_MIN_WEEK else None
        h_status = _where(base, band)
        today_ln = ln.get(d1.isoformat())
        prev_ln = ln.get((d1 - timedelta(days=1)).isoformat())

        def ms(x):
            return round(math.exp(x)) if x is not None else None

        hrv_out: dict[str, Any] = {
            "baseline_7d_ms": ms(base), "baseline_7d_ln": round(base, 2) if base else None,
            "nights_in_7d": len(base_vals), "nights_in_reference": len(range_vals),
            "reference_days": ref_days,
            "normal_range_ms": [ms(band["low"]), ms(band["high"])] if band else None,
            "normal_range_ln": [round(band["low"], 2), round(band["high"], 2)] if band else None,
            "status": h_status,
            "last_night_ms": ms(today_ln),
            "last_night_vs_range": _where(today_ln, band),
        }
        if band and band["n"] < HRV_FULL_RANGE:
            hrv_out["range_note"] = (f"Rango provisional ({band['n']} noches): mejora con 6 "
                                     "semanas de datos.")
        if len(range_vals) < HRV_MIN_RANGE:
            hrv_out["range_note"] = (f"Construyendo tu rango: {len(range_vals)} de "
                                     f"{HRV_MIN_RANGE} noches mínimas. Mientras tanto, "
                                     "decide por sensaciones y FC en reposo.")
        if (h_status == "within" and today_ln is not None and band
                and today_ln < band["low"]):
            two = prev_ln is not None and prev_ln < band["low"]
            hrv_out["acute_note"] = (
                "Dos noches seguidas por debajo del rango: si te sientes mal, quita la "
                "intensidad hoy." if two else
                "Una noche baja aislada: no cambia el plan si te sientes bien; si se repite "
                "mañana, quita la intensidad.")

        # --- FC en reposo
        hr_band = _band(_window(hr, d1, ref_days)) \
            if len(_window(hr, d1, ref_days)) >= HRV_MIN_RANGE else None
        hr_week = _window(hr, d1, HRV_BASE_DAYS)
        hr_base = sum(hr_week) / len(hr_week) if len(hr_week) >= HRV_MIN_WEEK else None
        r_status = _where(hr_base, hr_band)
        rhr_out = {"baseline_7d": round(hr_base, 1) if hr_base else None,
                   "normal_range": [round(hr_band["low"], 1), round(hr_band["high"], 1)]
                   if hr_band else None,
                   "status": r_status, "today": hr.get(d1.isoformat())}

        # --- VFC normalizada (ln rMSSD / RR en s)
        rb = _band(_window(ratio, d1, ref_days)) \
            if len(_window(ratio, d1, ref_days)) >= HRV_MIN_RANGE else None
        rw = _window(ratio, d1, HRV_BASE_DAYS)
        rbase = sum(rw) / len(rw) if len(rw) >= HRV_MIN_WEEK else None
        ratio_status = _where(rbase, rb)
        norm_out = {"baseline_7d": round(rbase, 3) if rbase else None,
                    "normal_range": [round(rb["low"], 3), round(rb["high"], 3)] if rb else None,
                    "status": ratio_status,
                    "note": "ln rMSSD dividido por el intervalo RR medio (s) derivado de la FC "
                            "en reposo diaria de Garmin; aproximación a la de Buchheit."}

        # --- CV de 7 días y su rango propio
        def cv_at(end: _date) -> Optional[float]:
            w = _window(ln, end, HRV_BASE_DAYS)
            if len(w) < 4:
                return None
            m, sd = _mean_sd(w)
            return sd / m * 100 if m and sd is not None else None

        cv_now = cv_at(d1)
        cv_hist = [c for c in (cv_at(d1 - timedelta(days=k))
                               for k in range(HRV_BASE_DAYS, ref_days)) if c is not None]
        cv_band = _band(cv_hist, HRV_CV_SD) if len(cv_hist) >= HRV_MIN_RANGE else None
        cv_status = ({"below": "low", "above": "high", "within": "within"}
                     .get(_where(cv_now, cv_band)))
        cv_out = {"cv_7d_pct": round(cv_now, 1) if cv_now is not None else None,
                  "usual_range_pct": [round(cv_band["low"], 1), round(cv_band["high"], 1)]
                  if cv_band else None,
                  "status": cv_status,
                  "note": "Variación día a día de la VFC. Sin umbral consensuado: se compara "
                          "con tus propios valores (± 1 DE)."}

        # --- Referencia de largo plazo (180 días) y desplazamiento de la referencia
        def lt_band(series: dict) -> Optional[dict]:
            vals = _window(series, d1, HRV_LONG_DAYS)
            return _band(vals) if len(vals) >= 2 * HRV_MIN_RANGE else None

        lt_h, lt_r, lt_q = lt_band(ln), lt_band(hr), lt_band(ratio)

        def shifted(short: Optional[dict], long_: Optional[dict], status: Optional[str],
                    value: Optional[float]) -> bool:
            if not short or not long_:
                return False
            if abs(short["mean"] - long_["mean"]) > HRV_SHIFT_SD * long_["sd"]:
                return True
            lt_status = _where(value, long_)
            return status is not None and lt_status is not None and status != lt_status

        shift = {"hrv": shifted(band, lt_h, h_status, base),
                 "resting_hr": shifted(hr_band, lt_r, r_status, hr_base),
                 "normalized_hrv": shifted(rb, lt_q, ratio_status, rbase)}
        reference_shift = any(shift.values())

        def below_both(status: Optional[str], value: Optional[float],
                       long_: Optional[dict]) -> Optional[str]:
            # Con la referencia desplazada, "below" solo cuenta si también lo es a 180 días.
            if status == "below" and long_ is not None and _where(value, long_) != "below":
                return "within"
            return status

        r_eff = below_both(r_status, hr_base, lt_r) if reference_shift else r_status
        # VFC "above" con la referencia desplazada: solo cuenta si también lo es a 180 días
        # (salir de unas semanas bajas no es estar por encima de lo tuyo). "below" no se
        # toca: una caída frente a lo reciente sigue siendo una señal para frenar.
        h_eff = h_status
        if shift["hrv"] and h_status == "above" and lt_h is not None \
                and _where(base, lt_h) != "above":
            h_eff = "within"
        ratio_eff = below_both(ratio_status, rbase, lt_q) if reference_shift else ratio_status
        if reference_shift and lt_r is not None and r_eff != "below" \
                and hr_base is not None and hr_base > lt_r["low"]:
            rhr_low_lt = False
        else:
            rhr_low_lt = True

        def rnd(x, k=1):
            return round(x, k) if x is not None else None

        reference_out: dict[str, Any] = {
            "days": ref_days, "long_term_days": HRV_LONG_DAYS,
            "hrv_mean_ms": ms(band["mean"]) if band else None,
            "hrv_long_term_mean_ms": ms(lt_h["mean"]) if lt_h else None,
            "hrv_vs_long_term": _where(base, lt_h),
            "resting_hr_mean": rnd(hr_band["mean"]) if hr_band else None,
            "resting_hr_long_term_mean": rnd(lt_r["mean"]) if lt_r else None,
            "resting_hr_long_term_range": [rnd(lt_r["low"]), rnd(lt_r["high"])] if lt_r else None,
            "resting_hr_vs_long_term": _where(hr_base, lt_r),
            "normalized_hrv_vs_long_term": _where(rbase, lt_q),
            "shifted": shift,
        }
        if reference_shift:
            reference_out["note"] = (
                f"La ventana de referencia ({ref_days} días) incluye un período atípico frente a "
                f"tus {HRV_LONG_DAYS} días: interpreta 'below/above' con cautela. Una FC en "
                "reposo o una VFC normalizada por debajo del rango corto solo se tienen en "
                "cuenta si también lo están frente a los 180 días.")

        # --- Correlación ln rMSSD–RR (saturación)
        def corr(days: int) -> Optional[float]:
            ds = [d for d in _days(d1 - timedelta(days=days - 1), d1) if d in ln and d in rr]
            if len(ds) < max(10, days // 2):
                return None
            r = _pearson([ln[d] for d in ds], [rr[d] for d in ds])
            return round(r, 2) if r is not None else None

        r14, r42 = corr(14), corr(42)
        rhr_low_side = bool(hr_base and hr_band and hr_base <= hr_band["mean"]) and rhr_low_lt
        weak = [x for x in (r14, r42) if x is not None]
        sat = (h_status == "below" and rhr_low_side and ratio_eff == "below"
               and bool(weak) and min(weak) < HRV_SAT_R)
        sat_out = {"corr_ln_rmssd_rr_2wk": r14, "corr_ln_rmssd_rr_6wk": r42,
                   "plausible": sat,
                   "note": "Correlación positiva = normal. Cercana a cero o negativa con VFC "
                           "baja y FC baja: posible saturación parasimpática."}

        far = bool(band and base is not None
                   and base > band["mean"] + HRV_FAR_SD * band["sd"])
        far = far and h_eff == "above"
        pat = _hrv_pattern(h_eff, r_eff, ratio_eff, cv_status, sat, rhr_low_side, far)
        try:
            brk = _training_break(d1)
        except Exception:  # noqa: BLE001
            brk = None
        if brk and brk["active"] and pat["pattern"] in BREAK_PATTERNS:
            brk["applies"] = True
            pat = {**pat,
                   "meaning": "Vienes de una pausa de entrenamiento (2 semanas con menos de la "
                              "mitad de tu carga habitual): VFC baja o FC en reposo alta es lo "
                              "esperable por desentrenamiento (menos volumen plasmático), no un "
                              "estrés. Sin la pausa se leería así: " + pat["meaning"],
                   "intensity": "retoma progresiva",
                   "advice": "Si te sientes bien y sin síntomas, no hace falta más descanso: "
                             "retoma de a poco (ninguna carrera más de 10 % más larga que la "
                             "más larga de los últimos 30 días). Con fiebre, síntomas o "
                             "malestar, descanso. El patrón suele ceder en 2-4 semanas de "
                             "entrenamiento constante."}
        elif brk:
            brk["applies"] = False
        if dev_info and dev_info["in_transition"] and pat["pattern"] not in ("estable", "sin_vfc"):
            pat = {**pat, "advice": pat["advice"] + " " + dev_info["note"]}
        try:
            skin_s = _skin_series(d1 - timedelta(days=SKIN_FLAG_PREV), d1)
            skin = _skin_flag(skin_s["nights"]) if skin_s["supported"] else None
        except Exception:  # noqa: BLE001
            skin = None
        if skin and skin.get("high"):
            pat = {**pat, "advice": pat["advice"] + " " + skin["note"]}
        last = raw.get(d1.isoformat()) or {}
        out: dict[str, Any] = {
            "date": d1.isoformat(),
            "pattern": pat["pattern"], "meaning": pat["meaning"],
            "intensity_today": pat["intensity"], "advice": pat["advice"],
            "hrv": hrv_out, "resting_hr": rhr_out, "normalized_hrv": norm_out, "cv": cv_out,
            "saturation_check": sat_out, "training_break": brk,
            "device_change": dev_info, "skin_temp": skin,
            "reference": reference_out, "reference_shift": reference_shift,
            "garmin": {"hrv_status": last.get("status"),
                       "balanced_range_ms": [last.get("balanced_low"),
                                             last.get("balanced_upper")]
                       if last.get("balanced_low") else None},
            "ask_the_runner": ["¿Cómo dormiste?", "¿Fatiga o dolor muscular?",
                               "¿Estrés fuera del entrenamiento, viaje o enfermedad?",
                               "¿Ganas de entrenar?"],
            "rules": ["Decide por la línea base de 7 días, no por una noche.",
                      "La VFC sirve para frenar: una VFC alta no es luz verde.",
                      "Si las sensaciones contradicen los datos, mandan las sensaciones.",
                      "Se ajusta sobre todo la intensidad, no el volumen suave."],
            "data_quality": ("VFC nocturna de sensor óptico de muñeca: útil para tendencias "
                             "propias, con error frente al ECG. Para decisiones finas, una "
                             "medición de 1-5 min al despertar, sentado y con banda de pecho, "
                             "es más fiable."),
            "references": HRV_REFERENCES,
            "disclaimer": HRV_DISCLAIMER,
        }
        if include_days:
            out["last_14_nights"] = [
                {"date": d, "rmssd_ms": round(math.exp(ln[d])) if d in ln else None,
                 "resting_hr": hr.get(d)}
                for d in _days(d1 - timedelta(days=13), d1)]
        return out
    except Exception as e:  # noqa: BLE001
        return _err(e)



# --------------------------------------------------------------------------- #
# Skills publicados y guía del coach
# --------------------------------------------------------------------------- #
# La metodología vive en el servidor: al actualizarla basta con desplegar, sin tocar
# el cliente. Se publica como skill (Skills over MCP) y, para clientes que aún no
# cargan skills, también por la herramienta garmin_coach_guide. El repositorio
# público no incluye el skill del coach y entonces la herramienta no se registra.
if _SKILLS_DIR.is_dir():
    from fastmcp.skills.provider import SkillsDirectoryProvider  # noqa: E402

    mcp.add_provider(SkillsDirectoryProvider(_SKILLS_DIR))

_GUIDE_FILE = _COACH_SKILL


def _strip_frontmatter(text: str) -> str:
    if text.startswith("---"):
        end = text.find("\n---", 3)
        if end != -1:
            return text[end + 4:].lstrip("\n")
    return text


if _GUIDE_FILE.exists():
    def _guide_sections(text: str) -> dict[str, str]:
        out, cur, buf = {}, "intro", []
        for line in text.splitlines():
            if line.startswith("## "):
                out[cur] = "\n".join(buf).strip()
                cur, buf = line[3:].strip(), []
            else:
                buf.append(line)
        out[cur] = "\n".join(buf).strip()
        return {k: v for k, v in out.items() if v}

    @mcp.tool(name="garmin_coach_guide",
              annotations={"title": "Guía del coach (versión vigente)", **_RO_CYCLE})
    def garmin_coach_guide(section: Optional[str] = None) -> dict:
        """Metodología VIGENTE del coach de carrera: análisis de sesiones, clima, readiness
        por VFC, ciclo, planificación (carrera o semana a semana, 5 zonas de Garmin) y
        entrenamientos. Llámala al empezar cualquier tarea de coaching y síguela; siempre
        trae la última versión.

        Args:
            section: opcional, el título de una sección (p. ej. "Appendix - Planning").
                Sin él devuelve la guía completa.

        Returns:
            dict: {"updated", "sections", "text"}.
        """
        try:
            text = _strip_frontmatter(_GUIDE_FILE.read_text(encoding="utf-8"))
            secs = _guide_sections(text)
            updated = datetime.fromtimestamp(_GUIDE_FILE.stat().st_mtime,
                                             timezone.utc).date().isoformat()
            if section:
                q = section.strip().lower()
                hit = next((k for k in secs if k.lower() in (q, f"appendix - {q}")), None) \
                    or next((k for k in secs if q in k.lower()), None)
                if not hit:
                    return {"updated": updated, "sections": list(secs),
                            "error": "Sección no encontrada."}
                return {"updated": updated, "sections": list(secs),
                        "text": f"## {hit}\n\n{secs[hit]}"}
            return {"updated": updated, "sections": list(secs), "text": text}
        except Exception as e:  # noqa: BLE001
            return _err(e)


# --------------------------------------------------------------------------- #
# /health (keep-alive de UptimeRobot; no expone datos)
# --------------------------------------------------------------------------- #
from starlette.requests import Request  # noqa: E402
from starlette.responses import PlainTextResponse  # noqa: E402


@mcp.custom_route("/health", methods=["GET"])
async def health(_: Request) -> PlainTextResponse:
    return PlainTextResponse("ok")


# --------------------------------------------------------------------------- #
# Arranque
# --------------------------------------------------------------------------- #


if __name__ == "__main__":
    import sys

    _local = HOST in ("127.0.0.1", "localhost", "::1")
    if MCP_PATH == "/mcp" and not _local:
        sys.exit("ERROR: falta MCP_SECRET (o MCP_PATH=/mcp/<secreto>). Sin secreto, "
                 "cualquiera con la URL podría leer tu cuenta de Garmin. "
                 "Para pruebas locales usa HOST=127.0.0.1.")
    if not CATALOG:
        print("Aviso: no se encontró garmin_exercise_catalog.json; la validación de "
              "ejercicios de fuerza está desactivada.", flush=True)
    # Visible solo para el dueño del servicio en los logs de Render: es la ruta que
    # va al final de la URL del conector.
    print(f"Conector MCP: https://<tu-servicio>.onrender.com{MCP_PATH}", flush=True)
    mcp.run(transport="http", host=HOST, port=PORT, path=MCP_PATH, show_banner=False)
