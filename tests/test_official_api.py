"""The usual session answers everything first; Garmin's official Personal API is only a
backup for the reads it covers when the session fails. Garmin is never contacted."""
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
    monkeypatch.setitem(m._papi_stats, "official_errors", 0)
    seen = []

    def fake_get(path, params=None, raw=False):
        seen.append((path, params, raw))
        return b"official-bytes" if raw else {"from": "official", "path": path}
    monkeypatch.setattr(m, "_papi_get", fake_get)
    return seen


class Failing(Inner):
    def connectapi(self, path, **kw):
        self.calls.append(("connectapi", path))
        raise m_auth_error("401 Unauthorized token=" + "x" * 40)

    def download(self, path, **kw):
        raise m_auth_error("429 Too Many Requests")


def m_auth_error(msg):
    import garmin_mcp_server as srv
    return srv.GarminConnectAuthenticationError(msg)


def test_the_session_answers_first_even_for_covered_reads(m, papi):
    inner = Inner()
    c = m._RoutedClient(inner)
    assert c.connectapi("/hrv-service/hrv/2026-12-11")["from"] == "session"
    assert c.download("/download-service/files/activity/123") == b"session-bytes"
    assert c.connectapi("/wellness-service/wellness/dailySleepData/someone")["from"] == "session"
    assert c.put("connectapi", "/activity-service/activity/123") == "written"
    assert papi == [] and m._papi_stats["official"] == 0


def test_the_official_api_covers_a_failing_session_only_for_its_reads(m, papi):
    c = m._RoutedClient(Failing())
    assert c.connectapi("/hrv-service/hrv/2026-12-11")["from"] == "official"
    assert c.download("/download-service/files/activity/123") == b"official-bytes"
    assert m._papi_stats["official"] == 2
    assert "x" * 40 not in m._papi_stats["last_session_error"]      # no secrets in the status
    # a read the official API does not cover: the session's own error
    with pytest.raises(m.GarminConnectAuthenticationError):
        c.connectapi("/activity-service/activity/123/splits")


def test_when_both_fail_the_session_error_is_raised(m, papi, monkeypatch):
    def boom(*a, **kw):
        raise RuntimeError("503")
    monkeypatch.setattr(m, "_papi_get", boom)
    c = m._RoutedClient(Failing())
    with pytest.raises(m.GarminConnectAuthenticationError, match="401"):
        c.connectapi("/hrv-service/hrv/2026-12-11")
    assert m._papi_stats["official_errors"] == 1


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
