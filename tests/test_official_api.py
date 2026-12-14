"""Hybrid reads: Garmin's official Personal API for the allowed paths, the usual session
for everything else and as a fallback. Garmin is never contacted."""
import pytest


class Inner:
    def __init__(self):
        self.calls = []

    def connectapi(self, path, **kw):
        self.calls.append(("connectapi", path))
        return {"from": "session", "path": path}

    def download(self, path, **kw):
        self.calls.append(("download", path))
        return b"session-bytes"

    def put(self, *a, **kw):
        self.calls.append(("put", a[1]))
        return "written"


@pytest.fixture
def papi(m, monkeypatch):
    monkeypatch.setattr(m, "GARMIN_PERSONAL_API_KEY", "k" * 40)
    monkeypatch.setitem(m._papi_stats, "official", 0)
    monkeypatch.setitem(m._papi_stats, "fallback", 0)
    seen = []

    def fake_get(path, params=None, raw=False):
        seen.append((path, params, raw))
        return b"official-bytes" if raw else {"from": "official", "path": path}
    monkeypatch.setattr(m, "_papi_get", fake_get)
    return seen


def test_only_allowed_reads_go_to_the_official_api(m, papi):
    inner = Inner()
    c = m._RoutedClient(inner)
    assert c.connectapi("/hrv-service/hrv/2026-12-11")["from"] == "official"
    assert c.connectapi("/activitylist-service/activities/search/activities",
                        params={"start": 0, "limit": 5})["from"] == "official"
    assert c.download("/download-service/files/activity/123") == b"official-bytes"
    # a path with a display name, or a sub-resource the official API lacks: the session
    assert c.connectapi("/wellness-service/wellness/dailySleepData/someone")["from"] == "session"
    assert c.connectapi("/activity-service/activity/123/splits")["from"] == "session"
    # writes always use the session
    assert c.put("connectapi", "/activity-service/activity/123") == "written"
    assert m._papi_stats["official"] == 3
    assert ("put", "/activity-service/activity/123") in inner.calls


def test_a_failing_official_read_falls_back_to_the_session(m, papi, monkeypatch):
    def boom(*a, **kw):
        raise RuntimeError("503 Service Unavailable token=" + "x" * 40)
    monkeypatch.setattr(m, "_papi_get", boom)
    c = m._RoutedClient(Inner())
    assert c.connectapi("/hrv-service/hrv/2026-12-11")["from"] == "session"
    assert m._papi_stats["fallback"] == 1
    assert "x" * 40 not in m._papi_stats["last_error"]       # no secrets in the status


def test_without_a_session_only_official_reads_answer(m, papi):
    c = m._RoutedClient(None)
    assert c.connectapi("/hrv-service/hrv/2026-12-11")["from"] == "official"
    with pytest.raises(m.GarminConnectAuthenticationError):
        c.connectapi("/wellness-service/wellness/dailySleepData/someone")


def test_without_a_key_nothing_is_routed(m, monkeypatch):
    monkeypatch.setattr(m, "GARMIN_PERSONAL_API_KEY", None)
    assert not m._papi_routable("/hrv-service/hrv/2026-12-11")
    g = type("G", (), {})()
    g.client = Inner()
    assert m._route(g).client.__class__ is Inner


def test_login_failure_keeps_official_reads_alive(m, papi, monkeypatch):
    monkeypatch.setattr(m, "_client", None)

    def fail(*a, **kw):
        raise m.GarminConnectAuthenticationError("Inicio de sesión en pausa")
    monkeypatch.setattr(m, "_login", fail)
    g = m._get_client()
    assert isinstance(g.client, m._RoutedClient) and m._client is None


def test_token_is_reused_until_it_is_near_expiry(m, monkeypatch):
    import json as _json
    import time as _time
    monkeypatch.setattr(m, "GARMIN_PERSONAL_API_KEY", "k" * 40)
    monkeypatch.setitem(m._papi_token, "value", None)
    monkeypatch.setitem(m._papi_token, "exp", 0.0)
    calls = []

    class Resp:
        def __init__(self, tok):
            self.tok = tok

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self):
            return self.tok.encode()

    def fake_urlopen(req, timeout=0):
        calls.append(req.get_header("Authorization"))
        import base64
        body = base64.urlsafe_b64encode(_json.dumps({"exp": _time.time() + 86400}).encode())
        return Resp("h." + body.decode().rstrip("=") + ".s")
    monkeypatch.setattr(m.urllib.request, "urlopen", fake_urlopen)
    t1 = m._papi_bearer()
    t2 = m._papi_bearer()
    assert t1 == t2 and len(calls) == 1 and calls[0].startswith("ApiKey ")
    m._papi_token["exp"] = _time.time() + 600                 # under 1 h left: renew
    m._papi_bearer()
    assert len(calls) == 2
