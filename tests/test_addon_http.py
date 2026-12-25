"""HTTP-layer tests for the printer-monitor add-on (POST security & routes)."""
from __future__ import annotations

import importlib.util
import io
import json
import os
import tempfile
from email.message import Message

import pytest

ADDON = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "addon", "server.py")


@pytest.fixture(scope="module")
def srv():
    os.environ["PM_DATA_DIR"] = tempfile.mkdtemp(prefix="pmhttp-")
    spec = importlib.util.spec_from_file_location("pm_server_http", ADDON)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    mod.CONFIG.setdefault("qidi", {})["ip"] = "192.168.1.20"
    return mod


def _handler(srv, path, body, ctype="application/json", origin=None,
             host="192.168.1.10:8099", raw=None):
    h = srv.Handler.__new__(srv.Handler)
    msg = Message()
    if ctype is not None:
        msg["Content-Type"] = ctype
    if origin is not None:
        msg["Origin"] = origin
    if host is not None:
        msg["Host"] = host
    payload = raw if raw is not None else json.dumps(body if body is not None else {}).encode()
    msg["Content-Length"] = str(len(payload))
    h.headers = msg
    h.path = path
    h.rfile = io.BytesIO(payload)
    h.wfile = io.BytesIO()
    sent = []

    def _send(code, ctype2, body2, extra=None):
        try:
            sent.append((code, json.loads(body2) if isinstance(body2, (str, bytes)) else body2))
        except Exception:
            sent.append((code, body2))
    h._send = _send
    return h, sent


@pytest.fixture
def upd(srv, monkeypatch):
    calls = []

    def fake(body):
        calls.append(dict(body))
        return {"enabled": bool(body.get("enabled", False)), "armed": bool(body.get("armed", False)),
                "temp": body.get("temp", 45), "hours": body.get("hours", 1), "last_msg": ""}
    monkeypatch.setattr(srv, "_keep_update", fake)
    return calls


def post(srv, body=None, **kw):
    h, sent = _handler(srv, kw.pop("path", "/api/keepdry"), body, **kw)
    h.do_POST()
    return sent[-1]


def test_content_type_required(srv, upd):
    code, j = post(srv, {"enabled": True}, ctype="text/plain")
    assert code == 415 and "Content-Type" in j["error"] and upd == []
    code, j = post(srv, {"enabled": True}, ctype=None)
    assert code == 415 and upd == []
    # charset parameter is accepted
    code, j = post(srv, {"enabled": True}, ctype="application/json; charset=utf-8")
    assert code == 200 and upd == [{"enabled": True}]


def test_foreign_origin_rejected(srv, upd):
    code, j = post(srv, {"enabled": True, "temp": 65}, origin="http://evil.example")
    assert code == 403 and j["error"] == "origin not allowed" and upd == []
    # lookalike hostname is not treated as an IP/localhost same-origin
    code, j = post(srv, {"enabled": True}, origin="http://192.168.1.10.evil.example",
                   host="192.168.1.10.evil.example")
    assert code == 403 and upd == []
    code, j = post(srv, {"enabled": True}, origin="http://evil.example", host="evil.example")
    assert code == 403 and upd == []


def test_allowed_origins(srv, upd):
    code, _ = post(srv, {"enabled": True}, origin="http://192.168.1.20:10088")
    assert code == 200 and len(upd) == 1
    code, _ = post(srv, {"enabled": True}, origin="http://192.168.1.20")
    assert code == 200 and len(upd) == 2
    # same-origin dashboard on the IP and localhost
    code, _ = post(srv, {"enabled": True}, origin="http://192.168.1.10:8099",
                   host="192.168.1.10:8099")
    assert code == 200 and len(upd) == 3
    code, _ = post(srv, {"enabled": True}, origin="http://localhost:8099", host="localhost:8099")
    assert code == 200 and len(upd) == 4
    # no Origin header (CLI/local) allowed
    code, _ = post(srv, {"enabled": True})
    assert code == 200 and len(upd) == 5
    # same-origin branch requires matching Host
    code, _ = post(srv, {"enabled": True}, origin="http://192.168.1.10:8099", host="192.168.1.20:7125")
    assert code == 403 and len(upd) == 5


def test_body_and_route_validation(srv, upd):
    code, _ = post(srv, path="/api/nope", origin="http://192.168.1.20")
    assert code == 404
    code, _ = post(srv, raw=b"{bad json")
    assert code == 400
    code, _ = post(srv, raw=b"[]")
    assert code == 400
    big = json.dumps({"x": "a" * 9000}).encode()
    code, _ = post(srv, raw=big)
    assert code == 400
    code, j = post(srv, {"printer": "qidi", "action": "pause"}, path="/api/control")
    assert code == 400 and "hold-to-confirm" in j["error"]
    assert upd == []


def test_options_preflight(srv):
    def options(origin):
        h, sent = _handler(srv, "/api/keepdry", None, origin=origin)
        events = []
        h.send_response = lambda code: events.append(("code", code))
        h.send_header = lambda k, v: events.append((k, v))
        h.end_headers = lambda: None
        h._send = lambda code, ctype, body, extra=None: events.append(("send", code))
        h.do_OPTIONS()
        return events

    ev = options("http://192.168.1.20:10088")
    assert ("code", 204) in ev
    assert ("Access-Control-Allow-Origin", "http://192.168.1.20:10088") in ev
    ev = options("http://evil.example")
    assert ("send", 403) in ev
    assert not any(k == "Access-Control-Allow-Origin" for k, _ in ev)


def test_keepdry_validation_and_save_failure_over_http(srv, monkeypatch):
    before = dict(srv._keep)
    for body in ({"temp": 99}, {"temp": True}, {"hours": 0}, {"enabled": "false"}, {"enabled": 1}):
        code, j = post(srv, body, origin="http://192.168.1.20")
        assert code == 400, (body, code, j)
        assert j["ok"] is False
    assert srv._keep["temp"] == before["temp"]
    assert srv._keep["enabled"] == before["enabled"]
    assert srv._keep["hours"] == before["hours"]
    monkeypatch.setattr(srv, "_keep_save_locked", lambda: False)
    code, j = post(srv, {"temp": 50, "hours": 2}, origin="http://192.168.1.20")
    assert code == 500 and "persist" in j["error"]
    assert srv._keep["temp"] == before["temp"]
    assert srv._keep["hours"] == before["hours"]


def test_h3c_chamber_packed_temp(srv, monkeypatch):
    def status(raw, chamber_temper=None, target=None):
        pr = {"gcode_state": "RUNNING", "info": {"temp": raw}}
        if chamber_temper is not None:
            pr["chamber_temper"] = chamber_temper
        if target is not None:
            pr["chamber_target_temper"] = target
        monkeypatch.setattr(srv, "_h3c_state", {"online": True, "last": 9e18, "print": pr, "error": None})
        return srv.h3c_status()
    # H3C packed (target<<16)|current from the live printer: 0x3C003B -> 60 / 59
    o = status(0x003C003B)
    assert o["chamber"] == 59.0 and o["chamberTarget"] == 60.0
    o = status(0x003C003C)
    assert o["chamber"] == 60.0 and o["chamberTarget"] == 60.0
    # plain plausible value
    o = status(32.5)
    assert o["chamber"] == 32.5 and o["chamberTarget"] is None
    # explicit fields win
    o = status(0x003C003B, chamber_temper=41, target=42)
    assert o["chamber"] == 41 and o["chamberTarget"] == 42
    # implausible packed words => unknown (no 3932219-style display)
    o = status(0xFFFFFFFF)
    assert o["chamber"] is None and o["chamberTarget"] is None


def test_h3c_negative_remain_is_unknown_and_not_low_alert(srv, monkeypatch):
    pr = {"gcode_state": "RUNNING",
          "tray_now": 0,
          "ams": {"ams": [{"tray": [
              {"id": "0", "remain": "-1", "tray_type": "ABS", "cols": ["000000FF"]},
              {"id": "1", "remain": "53", "tray_type": "PLA", "cols": ["FF0000FF"]}]}]}}
    monkeypatch.setattr(srv, "_h3c_state", {"online": True, "last": 9e18, "print": pr, "error": None})
    h = srv.h3c_status()
    assert h["ams"]["slots"][0]["remain"] is None
    assert h["ams"]["active"]["remain"] is None
    assert h["ams"]["slots"][1]["remain"] == 53.0
    alerts = []
    monkeypatch.setattr(srv, "_emit_alert", lambda *a, **k: alerts.append(a))
    srv._h3c_alert_state.update({"low_alerted": False, "low_slot": None,
                                 "runout_alerted": False, "runout_slot": None})
    srv._check_h3c_ams_alerts(h)
    assert not [a for a in alerts if "filament low" in a[3]]


@pytest.mark.parametrize("origin,want", [
    ("http://linaro-alip.local", 200), ("http://linaro-alip.local:10088", 200),
    ("http://other-device.local", 403), ("http://linaro-alip.local.evil.example", 403),
])
def test_printer_hostname_origin(srv, upd, origin, want):
    code, _ = post(srv, {"armed": False}, origin=origin)
    assert code == want


def test_concurrent_stale_status_requests_share_one_collection(srv, monkeypatch):
    import threading
    import time
    calls = []

    def slow_qidi():
        calls.append(1)
        time.sleep(0.3)
        return {"online": False}
    monkeypatch.setattr(srv, "qidi_status", slow_qidi)
    monkeypatch.setattr(srv, "h3c_status", lambda: {"online": False})
    srv._status_cache, srv._status_time = {"qidi": {}, "h3c": {}}, 0.0
    ts = [threading.Thread(target=srv.status) for _ in range(8)]
    [t.start() for t in ts]
    [t.join(10) for t in ts]
    assert len(calls) <= 2, "every client ran its own slow collection"


def test_stalled_video_stream_ends(srv):
    import subprocess
    import time
    p = subprocess.Popen(["sh", "-c", "printf abc; exec sleep 30"], stdout=subprocess.PIPE, bufsize=0)
    try:
        assert srv._read_stream(p.stdout, 8192, 5) == b"abc"
        t0 = time.time()
        assert srv._read_stream(p.stdout, 8192, 0.3) == b""
        assert time.time() - t0 < 5
    finally:
        p.kill()
        p.wait()
        p.stdout.close()


def test_video_loops_use_the_stall_timeout(srv):
    import inspect
    for fn in (srv._h3c_camera_loop, srv.Handler._serve_h3c_hi):
        assert "stdout.read(" not in inspect.getsource(fn)


def test_start_timeout_is_unknown_but_refusal_is_failure(srv, monkeypatch):
    import urllib.error

    def raising(exc):
        def f(*a, **k):
            raise exc
        return f
    for exc, want in ((TimeoutError("timed out"), None), (ConnectionResetError(), None),
                      (urllib.error.URLError("refused"), False),
                      (urllib.error.HTTPError("u", 400, "bad", {}, None), False)):
        monkeypatch.setattr(srv.urllib.request, "urlopen", raising(exc))
        assert srv._qidi_gcode("X")[0] is want


# ---- DNS rebinding: a foreign name pointed at the monitor is refused
GOOD_HOSTS = ["192.168.1.10:8099", "192.168.1.10", "localhost:8099", "[::1]:8099",
              "homeassistant.local:8099", "ha-pi:8099", None]
BAD_HOSTS = ["evil.example:8099", "evil.example", "192.168.1.10.evil.example:8099",
             "local.evil.example", "evil.example.", "", "[bad", "a@evil.example"]


@pytest.mark.parametrize("host", BAD_HOSTS)
@pytest.mark.parametrize("path", ["/", "/api/status", "/api/keepdry", "/api/history",
                                  "/cam/h3c/snap", "/cam/h3c.mjpg", "/snapshots/x.jpg"])
def test_get_refuses_foreign_host(srv, monkeypatch, host, path):
    monkeypatch.setattr(srv, "status", lambda: pytest.fail("status collected for a foreign host"))
    h, sent = _handler(srv, path, None, host=host)
    h.send_response = lambda *a: pytest.fail("stream opened for a foreign host")
    h.do_GET()
    assert [c for c, _ in sent] == [403]


@pytest.mark.parametrize("host", BAD_HOSTS)
def test_post_refuses_foreign_host_without_origin(srv, upd, host):
    code, _ = post(srv, {"enabled": True}, host=host)
    assert code == 403 and upd == []


@pytest.mark.parametrize("host", GOOD_HOSTS)
def test_own_hosts_still_work(srv, upd, monkeypatch, host):
    monkeypatch.setattr(srv, "status", lambda: {"ok": 1})
    for path in ("/api/status", "/api/keepdry", "/api/history"):
        h, sent = _handler(srv, path, None, host=host)
        h.do_GET()
        assert sent[-1][0] == 200, path
    assert post(srv, {"enabled": True}, host=host)[0] == 200


def test_raw_debug_page_is_gone(srv):
    h, sent = _handler(srv, "/api/h3c/raw", None)
    h.do_GET()
    assert sent[-1][0] == 404


# ---- login: one password for everything except keep-dry (used by the Fluidd card)
PROTECTED = ["/api/status", "/api/history", "/snapshots/x.jpg", "/cam/h3c.mjpg", "/cam/h3c-hi.mjpg",
             "/cam/h3c/snap", "/cam/qidi/snap", "/cam/qidi/stream", "/nope"]


@pytest.fixture
def login(srv, monkeypatch):
    monkeypatch.setattr(srv, "_password", "s3cret-pässword")
    monkeypatch.setattr(srv, "_login_fails", {})
    monkeypatch.setattr(srv, "status", lambda: {"ok": 1})
    return srv


def ask(srv, method, path, body=None, cookie=None, ip="192.168.1.50", **kw):
    h, sent = _handler(srv, path, body, **kw)
    h.client_address = (ip, 1234)
    if cookie is not None:
        h.headers["Cookie"] = cookie
    raw, extras = h._send, []

    def _send(code, ctype, data, extra=None):
        extras.append(extra or {})
        raw(code, ctype, data)
    h._send = _send
    h.send_response = lambda *a: pytest.fail("stream opened")
    getattr(h, "do_" + method)()
    return sent[-1][0], sent[-1][1], extras[-1]


def sign_in(srv, **kw):
    code, _, extra = ask(srv, "POST", "/api/login", {"password": "s3cret-pässword"}, **kw)
    assert code == 200
    return extra["Set-Cookie"]


@pytest.mark.parametrize("path", PROTECTED)
@pytest.mark.parametrize("cookie", [None, "", "pm_login=", "pm_login=wrong", "pm_login=\xff", "x=1; ;;"])
def test_get_needs_login(login, path, cookie):
    assert ask(login, "GET", path, cookie=cookie)[0] == 401


def test_root_shows_login_page_without_dashboard(login):
    code, page, _ = ask(login, "GET", "/")
    assert code == 200 and b"/api/login" in page and b"/api/status" not in page


def test_control_needs_login(login, monkeypatch):
    done = []
    monkeypatch.setattr(login, "_control", lambda *a: done.append(a) or (True, "ok"))
    monkeypatch.setattr(login, "_set_h3c_camera", lambda *a: done.append(a) or (True, "ok"))
    body = {"printer": "h3c", "action": "cancel", "confirm": True}
    assert ask(login, "POST", "/api/control", body)[0] == 401
    assert ask(login, "POST", "/api/h3c/camera", {"camera_id": 1})[0] == 401
    assert done == []
    cookie = sign_in(login).split(";")[0]
    assert ask(login, "POST", "/api/control", body, cookie=cookie)[0] == 200
    assert done == [("h3c", "cancel")]


def test_login_cookie_opens_the_monitor(login):
    full = sign_in(login)
    assert "HttpOnly" in full and "SameSite=Lax" in full and "Max-Age=31536000" in full
    assert "s3cret" not in full
    cookie = "other=1; " + full.split(";")[0]
    assert ask(login, "GET", "/api/status", cookie=cookie)[0] == 200
    assert b"/api/status" in ask(login, "GET", "/", cookie=cookie)[1]


def test_changed_password_signs_everyone_out(login, monkeypatch):
    cookie = sign_in(login).split(";")[0]
    monkeypatch.setattr(login, "_password", "another one")
    assert ask(login, "GET", "/api/status", cookie=cookie)[0] == 401


def test_keepdry_stays_open_for_the_card(login, upd):
    o = "http://192.168.1.20:10088"
    assert ask(login, "GET", "/api/keepdry", origin=o)[0] == 200
    assert ask(login, "POST", "/api/keepdry", {"enabled": True}, origin=o)[0] == 200
    assert upd == [{"enabled": True}]


@pytest.mark.parametrize("bad", ["", "wrong", None, 5, ["s3cret-pässword"], "S3CRET-PÄSSWORD"])
def test_wrong_password_refused(login, bad):
    code, _, extra = ask(login, "POST", "/api/login", {"password": bad})
    assert code == 401 and "Set-Cookie" not in extra


def test_guessing_is_slowed_per_device(login, monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(login.time, "time", lambda: now[0])
    good = {"password": "s3cret-pässword"}
    for _ in range(5):
        assert ask(login, "POST", "/api/login", {"password": "x"})[0] == 401
    assert ask(login, "POST", "/api/login", good)[0] == 429
    assert ask(login, "POST", "/api/login", good, ip="192.168.1.51")[0] == 200
    now[0] += 61
    assert ask(login, "POST", "/api/login", good)[0] == 200


def test_login_refuses_foreign_site(login):
    good = {"password": "s3cret-pässword"}
    assert ask(login, "POST", "/api/login", good, origin="http://evil.example")[0] == 403
    assert ask(login, "POST", "/api/login", good, host="evil.example")[0] == 403


def test_no_password_means_open_as_before(login, monkeypatch):
    monkeypatch.setattr(login, "_password", "")
    assert ask(login, "GET", "/api/status")[0] == 200
    assert ask(login, "POST", "/api/login", {"password": ""})[0] == 200


def test_password_comes_from_addon_options(srv, monkeypatch, tmp_path):
    monkeypatch.delenv("PM_PASSWORD", raising=False)
    monkeypatch.delenv("PM_ALLOW_NO_PASSWORD", raising=False)
    f = tmp_path / "options.json"

    def load(**options):
        f.write_text(json.dumps(options))
        return srv._load_password(str(f))
    assert load(ha_token="t", monitor_password=" abc ") == "abc"
    assert load(monitor_password="abc", allow_no_password=True) == "abc"
    # no password: locked, unless the owner says otherwise
    assert load(ha_token="t") is None
    assert load(monitor_password="  ") is None
    assert load(monitor_password="", allow_no_password="false") is None
    assert load(monitor_password="", allow_no_password=True) == ""
    assert srv._load_password(str(tmp_path / "none.json")) is None
    monkeypatch.setenv("PM_ALLOW_NO_PASSWORD", "1")
    assert srv._load_password(str(tmp_path / "none.json")) == ""


def test_locked_page_says_what_to_do(login, monkeypatch):
    assert b"monitor_password" not in ask(login, "GET", "/")[1]
    monkeypatch.setattr(login, "_password", None)
    assert b"monitor_password" in ask(login, "GET", "/")[1]


@pytest.mark.parametrize("content", ["", "{broken", "[]", "null", "\x00\xff"])
def test_unreadable_options_lock_the_monitor(login, upd, monkeypatch, tmp_path, content):
    monkeypatch.delenv("PM_PASSWORD", raising=False)
    f = tmp_path / "options.json"
    f.write_bytes(content.encode("latin-1"))
    monkeypatch.setattr(login, "_password", login._load_password(str(f)))
    assert ask(login, "GET", "/api/status")[0] == 401
    assert ask(login, "GET", "/api/status", cookie="pm_login=")[0] == 401
    assert b"/api/login" in ask(login, "GET", "/")[1]
    for given in ("", "None", None, "s3cret-pässword"):
        code, j, extra = ask(login, "POST", "/api/login", {"password": given})
        assert code == 503 and "Set-Cookie" not in extra and "restart" in j["error"]
    assert ask(login, "GET", "/api/keepdry")[0] == 200


def test_unreadable_options_directory_locks(srv, monkeypatch, tmp_path):
    monkeypatch.delenv("PM_PASSWORD", raising=False)
    assert srv._load_password(str(tmp_path)) is None
