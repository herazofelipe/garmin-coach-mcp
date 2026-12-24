"""One log line per tool call: tool, result, time. Never arguments, answers or error text."""
import asyncio
import logging
import time

import pytest
from fastmcp import Client

SECRET_BITS = ("persona@example.com", "2031-04-05", "Tobillo izquierdo", "163.7")


@pytest.fixture
def lines(m):
    """Everything any logger writes, formatted as Render would show it."""
    seen = []

    class Grab(logging.Handler):
        def emit(self, record):
            seen.append(self.format(record))

    h = Grab()
    targets = [m._calls_log, logging.getLogger(), logging.getLogger("fastmcp")]
    for t in targets:
        t.addHandler(h)
    yield seen
    for t in targets:
        t.removeHandler(h)


def call(m, name, args=None):
    async def run():
        async with Client(m.mcp) as c:
            return await c.call_tool(name, args or {}, raise_on_error=False)
    return asyncio.run(run())


def one(lines, tool):
    hits = [x for x in lines if x.startswith("llamada ") and f"herramienta={tool} " in x]
    assert len(hits) == 1, lines
    return hits[0]


def through_call(m, monkeypatch, client):
    """Keep the real `_call` (it does the timing) and fake only the Garmin client."""
    monkeypatch.setattr(m, "_get_client", lambda: client)


class Garmin:
    def __init__(self, exc=None, wait=0.0):
        self.exc, self.wait = exc, wait

    def __getattr__(self, name):
        def fn(*a, **k):
            time.sleep(self.wait)
            if self.exc:
                raise self.exc
            return {}
        return fn


def test_ok_call_logs_time_and_garmin_share(m, monkeypatch, lines):
    through_call(m, monkeypatch, Garmin(wait=0.02))
    call(m, "garmin_get_hydration", {"date": "2031-04-05"})
    line = one(lines, "garmin_get_hydration")
    assert " estado=ok " in line and " garmin=1 " in line
    assert int(line.split(" garmin_ms=")[1].split()[0]) >= 20
    assert not any(b in x for x in lines for b in SECRET_BITS)


def test_handled_error_logs_type_code_and_line_but_no_text(m, monkeypatch, lines):
    exc = m.GarminConnectConnectionError("HTTP 503 persona@example.com 163.7 Tobillo izquierdo")
    through_call(m, monkeypatch, Garmin(exc))
    call(m, "garmin_get_hydration", {"date": "2031-04-05"})
    line = one(lines, "garmin_get_hydration")
    assert " estado=error " in line
    assert "tipo=GarminConnectConnectionError/503@garmin_get_hydration:" in line
    assert not any(b in x for x in lines for b in SECRET_BITS)


def test_unhandled_error_leaves_no_text_or_traceback(m, monkeypatch, lines):
    def boom(*a, **k):
        raise KeyError("persona@example.com 163.7 Tobillo izquierdo")
    monkeypatch.setattr(m, "_today", boom)
    call(m, "garmin_morning_check")
    line = one(lines, "garmin_morning_check")
    assert " estado=error " in line and " tipo=KeyError@" in line
    assert not any(b in x for x in lines for b in SECRET_BITS)
    assert not any("Traceback" in x for x in lines)


def test_partial_failure_names_the_block_only(m, monkeypatch, lines):
    monkeypatch.setitem(m._CYCLE_STATE, "off_until", time.time() + 60)
    through_call(m, monkeypatch, Garmin(ValueError("163.7 persona@example.com")))
    call(m, "garmin_morning_check")
    line = one(lines, "garmin_morning_check")
    assert " estado=parcial " in line and "hrv:ValueError" in line
    assert not any(b in x for x in lines for b in SECRET_BITS)


def test_garmin_failures_the_tool_hides_still_show(m, monkeypatch, lines):
    through_call(m, monkeypatch, Garmin(m.GarminConnectConnectionError("HTTP 503")))
    call(m, "garmin_get_readiness_range", {"start_date": "2031-04-05", "end_date": "2031-04-05"})
    # This client supports background tasks: first "pendiente", then the real run.
    ours = [x for x in lines if x.startswith("llamada ")]
    assert len(ours) == 2 and " estado=pendiente " in ours[0]
    assert " garmin=2 " in ours[1] and " garmin_fallos=2" in ours[1]


def test_unknown_or_forged_tool_name_cannot_write_to_the_log(m, lines):
    call(m, "x\nllamada herramienta=falsa estado=ok")
    ours = [x for x in lines if x.startswith("llamada ")]
    assert len(ours) == 1 and "herramienta=desconocida " in ours[0] and "\n" not in ours[0]


def test_background_task_run_is_logged_once(m, monkeypatch, lines):
    """Run outside a request (as the task worker does): the wrapper writes the line."""
    through_call(m, monkeypatch, Garmin())

    async def run():
        tool = await m.mcp.get_tool("garmin_get_readiness_range")
        return await tool.fn(start_date="2031-04-05", end_date="2031-04-05")
    asyncio.run(run())
    one(lines, "garmin_get_readiness_range")


def test_log_failure_never_breaks_the_tool(m, monkeypatch):
    through_call(m, monkeypatch, Garmin())
    monkeypatch.setattr(m._calls_log, "info", lambda *a, **k: 1 / 0)
    assert not call(m, "garmin_get_hydration").is_error


# --------------------------------------------------------------------------- #
# Speed goal of the morning check: its Garmin queries overlap
# --------------------------------------------------------------------------- #
def test_morning_check_queries_overlap_three_at_most(m, monkeypatch):
    import threading
    monkeypatch.setitem(m._CYCLE_STATE, "off_until", time.time() + 60)
    lock, state = threading.Lock(), {"now": 0, "max": 0, "n": 0}

    def slow(method, *a, **k):
        with lock:
            state["now"] += 1
            state["n"] += 1
            state["max"] = max(state["max"], state["now"])
        time.sleep(0.05)
        with lock:
            state["now"] -= 1
        return {}
    monkeypatch.setattr(m, "_call", slow)
    out = m.garmin_morning_check("2031-04-05")
    assert state["n"] == 5 and 2 <= state["max"] <= 3
    assert "_notes" not in out


def test_morning_check_keeps_shape_and_isolates_failures(m, fake_garmin, monkeypatch):
    monkeypatch.setitem(m._CYCLE_STATE, "off_until", time.time() + 60)

    def bad(*a):
        raise ValueError("sin datos")
    fake_garmin({
        "get_training_readiness": [{"score": 80, "level": "HIGH"}],
        "get_hrv_data": bad,
        "get_rhr_day": {"restingHeartRate": 47},
        "get_sleep_data": {"dailySleepDTO": {"sleepTimeSeconds": 25200,
                                             "sleepScores": {"overall": {"value": 81}}}},
        "get_body_battery": [{"bodyBatteryValuesArray": [[1, 30], [2, 79], [3, 49]]}],
    })
    out = m.garmin_morning_check("2031-04-05")
    assert out["training_readiness"] == {"score": 80, "level": "HIGH"}
    assert out["hrv"] is None and out["_notes"] == {"hrv": "ValueError: sin datos"}
    assert out["resting_hr"] == {"resting_hr": 47}
    assert out["sleep"]["sleep_score"] == 81 and out["sleep"]["duration_h"] == 7.0
    assert out["body_battery"] == {"latest": 49, "max": 79, "min": 30}
    assert "cycle" not in out and "skin_temp" not in out
