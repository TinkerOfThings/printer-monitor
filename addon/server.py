#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""3D printer monitor for Echo Show 5: Qidi Q2 (Moonraker) + Bambu Lab H3C (LAN MQTT)."""
import hashlib
import hmac
import ipaddress
import json
import os
import re
import select
import socket
import ssl
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(BASE_DIR, "vendor"))
DATA_DIR = os.environ.get("PM_DATA_DIR") or BASE_DIR
os.makedirs(DATA_DIR, exist_ok=True)
CONFIG_PATH = os.path.join(DATA_DIR, "config.json")
if not os.path.exists(CONFIG_PATH):
    CONFIG_PATH = os.path.join(BASE_DIR, "config.json")
STATIC_PATH = os.path.join(BASE_DIR, "static")
PORT = int(os.environ.get("PM_PORT", "8099"))

CONFIG = {
    "qidi": {"ip": "", "port": 7125, "webcam": True,
             "hostnames": ["linaro-alip.local"]},  # other names the Fluidd card is opened by
    "h3c": {"ip": "", "serial": "", "access_code": ""},
    "alerts": {"enabled": True, "ha_url": "http://homeassistant.local:8123",
               "notify_services": [], "persistent": True,
               "qidi_max_humidity": 60, "h3c_low_filament": 10},
    "night": {"enabled": True, "start": "22:30", "end": "07:00"},
}
try:
    with open(CONFIG_PATH) as f:
        loaded = json.load(f)
    for k, v in loaded.items():
        if isinstance(v, dict) and isinstance(CONFIG.get(k), dict):
            CONFIG[k].update(v)
        else:
            CONFIG[k] = v
except Exception:
    pass

_lock = threading.Lock()
_h3c_state = {"online": False, "print": {}, "error": "no access code",
              "last": 0.0}
_h3c_client = None
_h3c_frame = None
_h3c_frame_time = 0.0
_h3c_frame_seq = 0
_h3c_cam_proc = None
_h3c_hi_proc = None
_h3c_hi_lock = threading.Lock()
_frame_cond = threading.Condition()

_alert_lock = threading.Lock()
_alerts = []
_prev_states = {"qidi": None, "h3c": None}
_last_alert_at = {}
_qidi_alert_state = {}
_h3c_alert_state = {}
_alert_seq = 0
_hist_lock = threading.Lock()
_temp_hist = {
    "qidi": {k: [] for k in ("nozzle", "bed", "chamber")},
    "h3c": {k: [] for k in ("nozzle", "bed", "chamber")},
}
HIST_MAX = 90
SNAPSHOTS_DIR = os.path.join(DATA_DIR, "snapshots")
HISTORY_PATH = os.path.join(DATA_DIR, "history.json")
_history_lock = threading.Lock()
_history = []
_active_jobs = {}
_h3c_seq = 100
_ha_token = None
_status_lock = threading.Lock()
_collect_lock = threading.Lock()
_status_cache = None
_status_time = 0.0
KEEPDRY_PATH = os.path.join(DATA_DIR, "keepdry.json")
_keep_lock = threading.Lock()
# Keep-dry follows the box humidity: heat on at hum_on, off at hum_off.
#   own_run / own_since   the running dryer was started here, and when (a run the
#                         user started always gets its full time)
#   last_off_at           when the dryer last stopped
_keep = {"enabled": False, "armed": False, "temp": 45, "hours": 12, "hum_on": 40, "hum_off": 15,
         "own_run": False, "own_since": 0.0, "last_off_at": 0.0,
         "last_restart_at": 0.0, "last_msg": "", "boot_check": False}
_KEEP_SAVED = ("enabled", "armed", "temp", "hours", "hum_on", "hum_off", "own_run", "own_since",
               "last_off_at", "last_restart_at", "last_msg", "saw_dry")
# Reset whenever keep-dry is switched on or off:
#   saw_dry      the dryer was running at the last look
#   starting     None, "sent" or "unknown" (START timed out, may be queued)
#   stopping     we sent STOP and wait for it to take effect
#   own_stop_at  when we last sent STOP (its log line is not the user's)
#   misses       runs in a row that did not get down to hum_off
_KEEP_CYCLE = {"saw_dry": False, "busy_until": 0.0, "end_time_last": 0.0, "dry_seen_at": 0.0,
               "fail_count": 0, "starting": None, "stopping": False, "own_stop_at": 0.0,
               "hum_last": None, "misses": 0}
_keep.update(_KEEP_CYCLE)
KEEP_MIN_RUN = 3600.0      # heating time before humidity may end a run: warm air reads dry at once
KEEP_MIN_REST = 1800.0     # pause between runs
KEEP_UNKNOWN_WAIT = 300.0  # how long a timed-out START may take to show an effect
_box_busy = False
_box_busy_time = 0.0


# ---------------------------------------------------------------- Qidi Q2
def qidi_status():
    q = CONFIG["qidi"]
    base = "http://%s:%s" % (q["ip"], q.get("port", 7125))
    objs = ["print_stats", "virtual_sdcard", "display_status", "heater_bed", "extruder",
            "heater_generic chamber", "webhooks", "print_stats_manager",
            "fan_generic cooling_fan", "controller_fan chamber_fan",
            "box_extras", "heater_generic heater_box1", "save_variables",
            "multi_color_controller", "filament_switch_sensor filament_switch_sensor"]
    qs = "&".join(urllib.parse.quote(k, safe="") + "=" for k in objs)
    url = base + "/printer/objects/query?" + qs
    t0 = time.time()
    out = {"name": "Qidi Q2", "online": False, "state": "offline",
           "stateLabel": "Offline", "filename": "", "progress": 0.0,
           "nozzle": None, "nozzleTarget": None, "bed": None, "bedTarget": None,
           "chamber": None, "chamberTarget": None, "elapsed": None,
           "remaining": None, "layer": None, "totalLayers": None,
           "camera": "/cam/qidi/snap", "ams": None, "box": None, "runout": None,
           "klipperReady": False, "klipperState": "offline"}
    try:
        with urllib.request.urlopen(url, timeout=3) as r:
            data = json.load(r)
        st = data.get("result", {}).get("status", {})
        ps = st.get("print_stats", {})
        vs = st.get("virtual_sdcard", {})
        ds = st.get("display_status", {})
        wh = st.get("webhooks", {})
        ex = st.get("extruder", {})
        bed = st.get("heater_bed", {})
        ch = st.get("heater_generic chamber", {})
        pstate = (ps.get("state") or "standby").lower()
        if wh.get("state") == "error":
            state, label = "error", "Klipper error"
        elif pstate == "printing":
            state, label = "printing", "Printing"
        elif pstate == "paused":
            state, label = "paused", "Paused"
        elif pstate == "complete":
            state, label = "done", "Complete"
        elif pstate == "cancelled":
            state, label = "idle", "Cancelled"
        elif pstate == "error":
            state, label = "error", "Error"
        else:
            state, label = "idle", "Idle"
        prog = vs.get("progress")
        if prog is None:
            prog = ds.get("progress", 0.0)
        prog = max(0.0, min(1.0, float(prog or 0.0)))
        elapsed = float(ps.get("print_duration") or 0.0)
        remaining = None
        if state in ("printing", "paused") and prog > 0.005:
            remaining = max(0.0, elapsed * (1.0 - prog) / prog)
        info = ps.get("info") or {}
        fn = (ps.get("filename") or "").strip()
        if fn:
            fn = os.path.basename(fn)
        out.update({
            "online": True, "state": state, "stateLabel": label,
            "filename": fn, "progress": round(prog * 100.0, 1),
            "nozzle": ex.get("temperature"), "nozzleTarget": ex.get("target"),
            "bed": bed.get("temperature"), "bedTarget": bed.get("target"),
            "chamber": ch.get("temperature"), "chamberTarget": ch.get("target"),
            "elapsed": elapsed if elapsed > 0 else None,
            "remaining": remaining,
            "layer": info.get("current_layer"), "totalLayers": info.get("total_layer"),
            "latencyMs": round((time.time() - t0) * 1000),
            "klipperState": wh.get("state"),
            "klipperReady": wh.get("state") == "ready",
        })
        out.update(_qidi_box_extras(st))
        mcc = st.get("multi_color_controller") or {}
        task = mcc.get("task") or {}
        op = mcc.get("operation") or {}
        global _box_busy, _box_busy_time
        _box_busy = bool(task.get("current_queue") or task.get("current_step")
                         or op.get("box_button_state") or op.get("operate_state"))
        _box_busy_time = time.time()
    except Exception as e:
        out["error"] = str(e)[:120]
    return out


def _qidi_box_extras(st):
    """QIDI Box (4-spool dryer/changer) info from box_extras, heater_box1, save_variables."""
    res = {"ams": None, "box": None, "runout": None}
    sv = st.get("save_variables") or {}
    v = sv.get("variables") if isinstance(sv, dict) else None
    if not isinstance(v, dict):
        v = sv if isinstance(sv, dict) else {}
    runout = []
    for i in range(4):
        try:
            runout.append(int(v.get("runout_%d" % i) or 0))
        except Exception:
            runout.append(0)
    res["runout"] = runout
    be = st.get("box_extras") or {}
    boxes = be.get("boxes") or []
    if not boxes:
        return res
    b = boxes[0] or {}
    hb = st.get("heater_generic heater_box1") or {}
    loaded = str(be.get("loaded_slot") or b.get("loaded_slot") or "")
    fs = st.get("filament_switch_sensor filament_switch_sensor")
    slots = []
    for si, fi in enumerate(b.get("filament_info") or []):
        if not isinstance(fi, dict):
            continue
        cols = fi.get("color_rgb_str") or []
        color = _rgba_hex(cols[0]) if cols else None
        mat = fi.get("filament_type") or fi.get("filament_str") or "—"
        remain = fi.get("filament_per")
        try:
            remain = float(remain) if remain is not None else None
        except Exception:
            remain = None
        ins = b.get("box_inserted_%d" % si)
        if ins is None:
            present = True
        else:
            try:
                present = int(ins or 0) == 1
            except Exception:
                present = True
        if loaded == "slot%d" % si:
            present = True
        slots.append({"color": color or "#334155", "material": str(mat), "active": False,
                      "remain": remain, "empty": not present})
    active = None
    if loaded.startswith("slot"):
        try:
            idx = int(loaded[4:])
            if 0 <= idx < len(slots):
                slots[idx]["active"] = True
                active = {"color": slots[idx]["color"], "material": slots[idx]["material"],
                          "slot": idx + 1, "remain": slots[idx].get("remain")}
        except Exception:
            pass
    if slots:
        res["ams"] = {"slots": slots, "active": active}
    res["box"] = {
        "online": bool(b.get("is_online")),
        "temp": b.get("aht20_temp") if b.get("aht20_temp") is not None else hb.get("temperature"),
        "humidity": b.get("aht20_humidity"),
        "target": hb.get("target", b.get("box_target_temp")),
        "dry_state": b.get("dry_state"),
        "end_time": b.get("end_time"),
        "runout": runout,
        "filament_inserted": [int(b.get("filament_inserted_%d" % i) or 0) for i in range(4)],
        "box_inserted": [None if b.get("box_inserted_%d" % i) is None else int(b.get("box_inserted_%d" % i))
                         for i in range(4)],
        # filament in a box feeder path or the print head; None = not known
        "loaded": (None if not loaded or not isinstance(fs, dict) or "filament_detected" not in fs
                   else loaded in ("slot0", "slot1", "slot2", "slot3") or bool(fs["filament_detected"])),
        "drying_roll": (None if v.get("box_drying_roll_enable") is None
                        else bool(int(v.get("box_drying_roll_enable") or 0))),
    }
    return res


# ---------------------------------------------------------------- Bambu H3C
# The access code is only sent to a printer whose certificate comes from Bambu
# (root certificates as shipped with Bambu Studio) and carries our serial number.
H3C_CA = os.path.join(BASE_DIR, "vendor", "bambu", "printer.cer")
H3C_CAM_PORT = 322
H3C_ID_ERROR = "identity check failed: this is not your H3C, or its certificate changed"
_h3c_cert = None  # certificate of the checked printer; the camera must show the same one


class _H3CSocket(ssl.SSLSocket):
    """Checks the serial number as part of the handshake, before anything is sent."""

    def do_handshake(self, *args, **kwargs):
        global _h3c_cert
        try:
            super().do_handshake(*args, **kwargs)
            subject = dict(x[0] for x in (self.getpeercert() or {}).get("subject", ()))
            serial = str(CONFIG.get("h3c", {}).get("serial") or "").strip()
            if not serial or subject.get("commonName") != serial:
                raise ssl.SSLCertVerificationError("wrong serial number")
        except ssl.SSLCertVerificationError:
            with _lock:
                _h3c_state["error"] = H3C_ID_ERROR
                _h3c_state["online"] = False
            raise
        _h3c_cert = self.getpeercert(binary_form=True)


def _h3c_tls_context():
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname = False  # the certificate names the serial, not the address
    ctx.load_verify_locations(H3C_CA)
    ctx.sslsocket_class = _H3CSocket
    return ctx


def _h3c_tunnel():
    """Connect to the camera, check it is the same printer, and return a local port that
    passes one connection through. (ffmpeg ignores its certificate options for RTSP.)"""
    want = _h3c_cert
    if want is None:
        raise ConnectionError("printer not checked yet")
    # The camera leaves out part of its certificate chain, so compare the certificate itself.
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    raw = socket.create_connection((CONFIG["h3c"]["ip"], H3C_CAM_PORT), 8)
    try:
        cam = ctx.wrap_socket(raw)
    except Exception:
        raw.close()
        raise
    if cam.getpeercert(binary_form=True) != want:
        cam.close()
        raise ssl.SSLCertVerificationError("camera certificate differs from the printer's")
    try:
        listener = socket.create_server(("127.0.0.1", 0), backlog=1)
    except Exception:
        cam.close()
        raise
    listener.settimeout(10)
    port = listener.getsockname()[1]
    threading.Thread(target=_h3c_pump, args=(listener, cam), daemon=True).start()
    return port


def _h3c_pump(listener, cam):
    # The camera redirects requests that don't name its own rtsps address.
    asked = re.compile(rb"([A-Z_]{4,13}) rtsp://127\.0\.0\.1:%d/(\S*) RTSP/" % listener.getsockname()[1])
    real = ("rtsps://%s:%d/" % (CONFIG["h3c"]["ip"], H3C_CAM_PORT)).encode()
    local = None
    try:
        local, _ = listener.accept()
        listener.close()
        local.settimeout(STREAM_STALL)
        cam.settimeout(STREAM_STALL)
        while True:
            ready = [cam] if cam.pending() else select.select([local, cam], [], [], STREAM_STALL)[0]
            if not ready:
                break
            if cam in ready:
                # Readable can also mean TLS housekeeping with no data in it: don't wait for more.
                cam.settimeout(0)
                try:
                    data = cam.recv(65536)
                except ssl.SSLWantReadError:
                    data = None
                finally:
                    cam.settimeout(STREAM_STALL)
                if data == b"":
                    break
                if data:
                    local.sendall(data)
            if local in ready:
                data = local.recv(65536)
                if not data:
                    break
                cam.sendall(asked.sub(lambda m: m[1] + b" " + real + m[2] + b" RTSP/", data))
    except OSError:
        pass
    finally:
        for x in (listener, local, cam):
            if x is not None:
                x.close()


def _open_h3c_video(vf, quality):
    """ffmpeg turning the camera into JPEG pictures, through a checked connection."""
    code = str(CONFIG.get("h3c", {}).get("access_code") or "").strip()
    url = "rtsp://bblp:%s@127.0.0.1:%d/streaming/live/1" % (
        urllib.parse.quote(code, safe=""), _h3c_tunnel())
    return subprocess.Popen(
        ["ffmpeg", "-hide_banner", "-loglevel", "error", "-rtsp_transport", "tcp",
         # no "tls": ffmpeg must not follow a redirect to an unchecked secure connection
         "-protocol_whitelist", "rtsp,rtp,tcp", "-i", url, "-an", "-vf", vf, "-f", "image2pipe", "-vcodec", "mjpeg", "-q:v", quality,
         "pipe:1"], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, bufsize=0)


def _bambu_connect():
    global _h3c_client
    h = CONFIG.get("h3c", {})
    code = str(h.get("access_code") or "").strip()
    serial = str(h.get("serial") or "").strip()
    if not code or not serial:
        with _lock:
            _h3c_state["error"] = "no access code"
            _h3c_state["online"] = False
        return
    try:
        import paho.mqtt.client as mqtt
    except Exception as e:
        with _lock:
            _h3c_state["error"] = "paho-mqtt missing: %s" % e
        return

    def on_connect(client, userdata, flags, rc, properties=None):
        if rc == 0:
            client.subscribe("device/%s/report" % serial)
            client.publish("device/%s/request" % serial,
                           json.dumps({"pushing": {"sequence_id": "0", "command": "pushall",
                                                   "version": 1, "push_target": 1}}))
            with _lock:
                _h3c_state["error"] = None
        else:
            with _lock:
                _h3c_state["error"] = "MQTT connect rc=%s (check LAN access code)" % rc
                _h3c_state["online"] = False

    def on_disconnect(client, userdata, rc, properties=None):
        with _lock:
            _h3c_state["online"] = False

    def on_message(client, userdata, msg):
        try:
            data = json.loads(msg.payload.decode("utf-8", "replace"))
        except Exception:
            return
        with _lock:
            _h3c_state["online"] = True
            _h3c_state["last"] = time.time()
            if isinstance(data.get("print"), dict):
                _h3c_state["print"].update(data["print"])

    c = mqtt.Client(client_id="show5-monitor-%d" % os.getpid(), protocol=mqtt.MQTTv311)
    c.username_pw_set("bblp", code)
    try:
        c.tls_set_context(_h3c_tls_context())
    except Exception as e:
        with _lock:
            _h3c_state["error"] = "identity check unavailable: %s" % type(e).__name__
        return
    c.tls_insecure_set(True)  # only skips the address check; _H3CSocket checks the serial
    c.on_connect = on_connect
    c.on_disconnect = on_disconnect
    c.on_message = on_message
    c.reconnect_delay_set(2, 10)
    _h3c_client = c
    try:
        c.connect_async(h["ip"], 8883, keepalive=30)
        c.loop_start()
    except Exception as e:
        with _lock:
            _h3c_state["error"] = str(e)[:120]


STREAM_STALL = 15.0


def _read_stream(stdout, size, timeout=STREAM_STALL):
    """Read from an unbuffered pipe; b"" on end of stream or if nothing arrives in time
    (ffmpeg waits forever on a stalled RTSP connection)."""
    if not select.select([stdout], [], [], timeout)[0]:
        return b""
    return stdout.read(size)


def _h3c_camera_loop():
    """Keep one ffmpeg RTSPS session running; cache the latest small JPEG frame (card view)."""
    global _h3c_frame, _h3c_frame_time, _h3c_frame_seq, _h3c_cam_proc
    while True:
        h = CONFIG.get("h3c", {})
        code = str(h.get("access_code") or "").strip()
        if not code:
            time.sleep(5)
            continue
        p = None
        try:
            p = _open_h3c_video("fps=8,scale=480:-2:flags=fast_bilinear", "4")
            _h3c_cam_proc = p
            buf = b""
            stdout = p.stdout
            if stdout is None:
                raise RuntimeError("ffmpeg stdout unavailable")
            while True:
                chunk = _read_stream(stdout, 8192)
                if not chunk:
                    break
                buf += chunk
                while True:
                    s = buf.find(b"\xff\xd8")
                    if s < 0:
                        if len(buf) > 65536:
                            buf = buf[-4096:]
                        break
                    e = buf.find(b"\xff\xd9", s + 2)
                    if e < 0:
                        if s > 0:
                            buf = buf[s:]
                        if len(buf) > 2000000:
                            buf = buf[-4096:]
                        break
                    frame = buf[s:e + 2]
                    buf = buf[e + 2:]
                    with _frame_cond:
                        _h3c_frame = frame
                        _h3c_frame_time = time.time()
                        _h3c_frame_seq += 1
                        _frame_cond.notify_all()
        except Exception:
            pass
        finally:
            if p is not None:
                try:
                    p.kill()
                    p.wait(timeout=2)
                except Exception:
                    pass
            _h3c_cam_proc = None
        time.sleep(2)


_CTYPE = {0: "PLA", 1: "PETG", 2: "ABS", 3: "ASA", 4: "TPU", 5: "PC", 6: "PA", 7: "PVA"}


def _rgba_hex(c):
    s = str(c or "").strip().lstrip("#")
    if len(s) >= 6 and all(ch in "0123456789abcdefABCDEF" for ch in s[:6]):
        return "#" + s[:6]
    return None


def _h3c_extras(p):
    """Parsed AMS / tool / speed / fan info for the rich H3C card."""
    extra = {"tool": None, "speed": None, "fan": None, "ams": None, "stage": None}
    ti = p.get("print_nozzle_list_cur_idx")
    if ti is not None:
        try:
            extra["tool"] = "T%d" % int(ti)
        except Exception:
            pass
    spd = p.get("spd_mag")
    if spd is not None:
        try:
            extra["speed"] = int(round(float(spd)))
        except Exception:
            pass
    fan = p.get("cooling_fan_speed")
    if fan is not None:
        try:
            extra["fan"] = int(round(float(fan) / 15.0 * 100.0))
        except Exception:
            pass
    ams_raw = p.get("ams") or {}
    if isinstance(ams_raw, dict):
        slots = []
        units = ams_raw.get("ams") or []
        if isinstance(units, list):
            for u in units:
                if not isinstance(u, dict):
                    continue
                for t in (u.get("tray") or []):
                    if not isinstance(t, dict):
                        continue
                    mat = t.get("tray_type") or t.get("filament_type")
                    if not mat and t.get("ctype") is not None:
                        try:
                            mat = _CTYPE.get(int(t.get("ctype")))
                        except Exception:
                            mat = None
                    cols = t.get("cols") or []
                    color = _rgba_hex(cols[0]) if cols else _rgba_hex(t.get("tray_color"))
                    remain = t.get("remain")
                    try:
                        remain = float(remain) if remain is not None else None
                    except Exception:
                        remain = None
                    # H3C AMS reports -1 when the remaining amount is unknown;
                    # treat that as unknown instead of a "<10% low" condition.
                    if remain is not None and remain < 0:
                        remain = None
                    slots.append({"color": color or "#334155",
                                  "material": str(mat or "—"),
                                  "active": False,
                                  "remain": remain,
                                  "empty": not bool(mat)})
        tray_now = p.get("tray_now", ams_raw.get("tray_now"))
        try:
            tn = int(tray_now)
            if 0 <= tn < len(slots):
                slots[tn]["active"] = True
        except Exception:
            pass
        if slots:
            active = None
            for i, s in enumerate(slots):
                if s.get("active"):
                    active = {"color": s["color"], "material": s["material"], "slot": i + 1,
                              "remain": s.get("remain"), "empty": s.get("empty", False)}
                    break
            extra["ams"] = {"slots": slots, "active": active}
    if p.get("mc_print_stage") is not None:
        extra["stage"] = p.get("mc_print_stage")
    return extra


def h3c_status():
    with _lock:
        s = dict(_h3c_state)
        p = dict(s.get("print") or {})
        online = s.get("online") and (time.time() - s.get("last", 0) < 90)
        err = s.get("error")
    out = {"name": "Bambu H3C", "online": False, "state": "offline",
           "stateLabel": "Offline", "filename": "", "progress": 0.0,
           "nozzle": None, "nozzleTarget": None, "bed": None, "bedTarget": None,
           "chamber": None, "chamberTarget": None, "elapsed": None,
           "remaining": None, "layer": None, "totalLayers": None,
           "camera": None, "serial": CONFIG.get("h3c", {}).get("serial", ""),
           "cameras": None,
           "tool": None, "speed": None, "fan": None, "ams": None, "stage": None}
    cam_ok = _h3c_frame is not None and (time.time() - _h3c_frame_time) < 8
    out["camera"] = "/cam/h3c.mjpg" if cam_ok else None
    if not online:
        code = str(CONFIG.get("h3c", {}).get("access_code") or "").strip()
        out["state"] = "nocode" if not code else "offline"
        out["stateLabel"] = "Awaiting LAN code" if not code else "Offline"
        if err:
            out["error"] = err
        return out
    gs = str(p.get("gcode_state", "")).upper()
    mapst = {"RUNNING": ("printing", "Printing"), "PAUSE": ("paused", "Paused"),
             "FINISH": ("done", "Complete"), "FAILED": ("error", "Error"),
             "IDLE": ("idle", "Idle"), "PREPARE": ("idle", "Preparing")}
    state, label = mapst.get(gs, ("idle", gs.title() or "Ready"))
    rem_min = p.get("mc_remaining_time")
    try:
        rem = float(rem_min) * 60.0 if rem_min is not None else None
    except Exception:
        rem = None
    if rem == 0:
        rem = None
    prog = p.get("mc_percent")
    try:
        prog = float(prog) if prog is not None else 0.0
    except Exception:
        prog = 0.0
    fn = (p.get("subtask_name") or p.get("gcode_file") or "").strip()
    if fn:
        fn = os.path.basename(fn)
    # H-series reports chamber temp under print.info.temp (mirrored in device.ctc.info.temp).
    # Some H3C firmware packs (target<<16)|current as a uint32 here (e.g. 0x003C003B =
    # target 60 C / current 59 C), which previously rendered as "3932219 C". Accept
    # plain plausible numbers or unpack the 16-bit pair; otherwise leave unknown.
    chamber = p.get("chamber_temper")
    chamber_target = p.get("chamber_target_temper")
    if chamber is None:
        raw = (p.get("info") or {}).get("temp")
        try:
            rv = float(raw) if raw is not None else None
        except Exception:
            rv = None
        if rv is not None:
            if 0 <= rv <= 200:
                chamber = rv
            elif 0 <= rv <= 0xFFFFFFFF:
                n = int(rv)
                lo, hi = n & 0xFFFF, (n >> 16) & 0xFFFF
                if lo <= 200 and hi <= 200:
                    chamber = float(lo)
                    if chamber_target is None:
                        chamber_target = float(hi)
    out.update(_h3c_extras(p))
    ipc = p.get("ipcam") or {}
    sup = []
    for cam in (ipc.get("support_liveview_cams") or []):
        try:
            sup.append(int(cam))
        except Exception:
            pass
    cur_cam = ipc.get("current_liveview")
    try:
        cur_cam = int(cur_cam) if cur_cam is not None else None
    except Exception:
        cur_cam = None
    out["cameras"] = {"supported": sup, "current": cur_cam}
    out.update({
        "online": True, "state": state, "stateLabel": label,
        "filename": fn, "progress": max(0.0, min(100.0, prog)),
        "nozzle": p.get("nozzle_temper"), "nozzleTarget": p.get("nozzle_target_temper"),
        "bed": p.get("bed_temper"), "bedTarget": p.get("bed_target_temper"),
        "chamber": chamber, "chamberTarget": chamber_target,
        "remaining": rem,
        "layer": p.get("layer_num"), "totalLayers": p.get("total_layer_num"),
    })
    return out


# ---------------------------------------------------------------- Alerts
# ---------------------------------------------------------------- Login
# One password (add-on option monitor_password) for everything except keep-dry,
# which the Fluidd card uses. None = not set or unreadable: stay locked.
# "" = no login, only with the option allow_no_password.
_password = ""
_login_fails = {}            # ip -> (wrong attempts, time of the last one)
_login_lock = threading.Lock()
LOGIN_TRIES, LOGIN_WAIT = 5, 60.0
LOGIN_COOKIE = "pm_login"
OPEN_PATHS = ("/api/keepdry", "/api/login")
LOCKED_MSG = "Locked: set monitor_password in the add-on options, then restart the add-on"


def _load_password(path="/data/options.json"):
    """The password, "" for no login (only if allowed), None to stay locked."""
    pw = os.environ.get("PM_PASSWORD", "").strip()
    open_ok = os.environ.get("PM_ALLOW_NO_PASSWORD") == "1"
    if not pw:
        try:
            with open(path, encoding="utf-8") as f:
                options = json.load(f)
            pw = str(options.get("monitor_password") or "").strip()
            open_ok = open_ok or options.get("allow_no_password") is True
        except FileNotFoundError:
            pass
        except Exception as e:
            print("cannot read the login password: %s" % type(e).__name__, flush=True)
            return None
    return pw or ("" if open_ok else None)


def _login_token():
    """Cookie value: depends only on the password, so changing it signs everyone out."""
    return hmac.new(_password.encode("utf-8"), b"printer-monitor login v1", hashlib.sha256).hexdigest()


def _login(ip, given):
    """200 right, 401 wrong, 429 too many wrong attempts from this device, 503 locked."""
    if _password is None:
        return 503
    now = time.time()
    with _login_lock:
        for k in [k for k, v in _login_fails.items() if now - v[1] >= LOGIN_WAIT]:
            del _login_fails[k]
        n = _login_fails.get(ip, (0, 0))[0]
        if n >= LOGIN_TRIES:
            return 429
        if isinstance(given, str) and hmac.compare_digest(given.strip().encode("utf-8", "replace"),
                                                          _password.encode("utf-8")):
            _login_fails.pop(ip, None)
            return 200
        _login_fails[ip] = (n + 1, now)
        return 401


def _token():
    global _ha_token
    if _ha_token is None:
        _ha_token = os.environ.get("HASS_TOKEN", "").strip()
        if not _ha_token:
            try:
                with open("/data/options.json") as f:
                    _ha_token = (json.load(f).get("ha_token") or "").strip()
            except Exception:
                pass
    return _ha_token


def _ha_post(path, payload):
    tok = _token()
    if not tok:
        return False, "no HASS_TOKEN"
    base = CONFIG.get("alerts", {}).get("ha_url", "http://homeassistant.local:8123").rstrip("/")
    req = urllib.request.Request(base + path, data=json.dumps(payload).encode("utf-8"),
                                 headers={"Authorization": "Bearer " + tok,
                                          "Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            return True, r.status
    except Exception as e:
        return False, str(e)[:120]


def _deliver_alert(alert):
    cfg = CONFIG.get("alerts", {})
    if not cfg.get("enabled", True):
        return
    title = alert["title"]
    msg = alert["detail"]
    for svc in cfg.get("notify_services", []):
        ok, info = _ha_post("/api/services/notify/" + svc,
                            {"title": title, "message": msg,
                             "data": {"tag": "printer-monitor", "group": "printer-monitor",
                                      "priority": "high"}})
        if ok:
            break
    if cfg.get("persistent", True):
        _ha_post("/api/services/persistent_notification/create",
                 {"title": title, "message": msg,
                  "notification_id": "printer-monitor-" + alert["key"]})


def _emit_alert(key, printer, kind, title, detail):
    """Record an alert and deliver it asynchronously (deduped by key+title for 15 s)."""
    now = time.time()
    lk = ("emit", key, title)
    if now - _last_alert_at.get(lk, 0) < 15:
        return None
    _last_alert_at[lk] = now
    alert = {"id": int(now * 1000), "time": now, "key": key, "printer": printer,
             "kind": kind, "title": title, "detail": detail}
    with _alert_lock:
        _alerts.append(alert)
        del _alerts[:-20]
    threading.Thread(target=_deliver_alert, args=(alert,), daemon=True).start()
    return alert


def _check_qidi_box_alerts(qidi):
    if not qidi or not qidi.get("online"):
        return
    st = _qidi_alert_state
    name = qidi.get("name") or "Qidi Q2"
    box = qidi.get("box") or {}
    runout = qidi.get("runout") or box.get("runout")
    if isinstance(runout, list) and runout:
        prev = st.get("runout")
        if prev is not None:
            for i, (a, b) in enumerate(zip(prev, runout)):
                if not a and b:
                    detail = "Qidi Box slot %d" % (i + 1)
                    if qidi.get("filename"):
                        detail += " · " + str(qidi["filename"])
                    _emit_alert("qidi", name, "filament", "Qidi Q2 filament runout", detail)
        st["runout"] = [1 if x else 0 for x in runout]
    fis = box.get("filament_inserted")
    if isinstance(fis, list) and fis:
        prev = st.get("filament_inserted")
        if prev is not None:
            for i, (a, b) in enumerate(zip(prev, fis)):
                if a and not b:
                    _emit_alert("qidi", name, "filament", "Qidi Q2 filament runout",
                                "Qidi Box slot %d filament sensor empty" % (i + 1))
        st["filament_inserted"] = [1 if x else 0 for x in fis]
    hum = box.get("humidity")
    try:
        lim = float(CONFIG.get("alerts", {}).get("qidi_max_humidity", 60))
    except Exception:
        lim = 60.0
    if hum is not None:
        try:
            hv = float(hum)
        except Exception:
            hv = None
        if hv is not None:
            if hv >= lim and not st.get("hum_high"):
                st["hum_high"] = True
                t = box.get("temp")
                temp_txt = ("%.0f°C" % float(t)) if t is not None else "—"
                _emit_alert("qidi", name, "warning", "Qidi Box humidity high",
                            "Humidity %.0f%% · box %s (limit %.0f%%)" % (hv, temp_txt, lim))
            elif hv <= lim - 5 and st.get("hum_high"):
                st["hum_high"] = False
    if box:
        try:
            target = float(box.get("target") or 0)
        except Exception:
            target = 0.0
        try:
            dry_state = int(box.get("dry_state") or 0)
        except Exception:
            dry_state = 0
        active = dry_state != 0 or target > 0
        prev_active = st.get("drying")
        with _keep_lock:
            keep_will_restart = bool(_keep.get("enabled") and _keep.get("armed"))
        if prev_active is True and not active and not keep_will_restart:
            t = box.get("temp")
            temp_txt = ("%.0f°C" % float(t)) if t is not None else "—"
            hum_txt = ("%.0f%%" % float(box.get("humidity"))) if box.get("humidity") is not None else "—"
            _emit_alert("qidi", name, "dryer", "Qidi Box drying finished",
                        "Box %s · humidity %s" % (temp_txt, hum_txt))
        st["drying"] = active


def _check_h3c_ams_alerts(h3c):
    if not h3c or not h3c.get("online"):
        return
    st = _h3c_alert_state
    name = h3c.get("name") or "Bambu H3C"
    ams = h3c.get("ams") or {}
    active = ams.get("active")
    try:
        limit = float(CONFIG.get("alerts", {}).get("h3c_low_filament", 10))
    except Exception:
        limit = 10.0
    if not active or not active.get("slot"):
        st["low_alerted"] = False
        st["low_slot"] = None
        st["runout_alerted"] = False
        st["runout_slot"] = None
        return
    slot = active.get("slot")
    remain = active.get("remain")
    empty = bool(active.get("empty"))
    state = h3c.get("state")
    if st.get("low_slot") != slot:
        st["low_alerted"] = False
        st["low_slot"] = slot
    if remain is not None and not empty:
        try:
            rv = float(remain)
        except Exception:
            rv = None
        if rv is not None and rv >= 0:
            if rv <= limit and not st.get("low_alerted"):
                st["low_alerted"] = True
                _emit_alert("h3c", name, "warning", "Bambu H3C filament low",
                            "%s · %.0f%% left · AMS S%d" % (active.get("material") or "Filament", rv, slot))
            elif rv > limit + 5 and st.get("low_alerted"):
                st["low_alerted"] = False
    if state in ("printing", "paused") and empty:
        if not (st.get("runout_alerted") and st.get("runout_slot") == slot):
            st["runout_alerted"] = True
            st["runout_slot"] = slot
            _emit_alert("h3c", name, "filament", "Bambu H3C filament runout",
                        "AMS S%d empty · print %s" % (slot, state))
    elif st.get("runout_slot") == slot and (not empty or state not in ("printing", "paused")):
        st["runout_alerted"] = False


def _check_alerts(qidi, h3c):
    now = time.time()
    for key, p in (("qidi", qidi), ("h3c", h3c)):
        cur = p.get("state") if p.get("online") else "offline"
        prev = _prev_states.get(key)
        _prev_states[key] = cur
        if prev in (None, "offline") or cur == prev:
            continue
        kind = None
        word = ""
        if cur == "done" and prev in ("printing", "paused"):
            kind, word = "finished", "finished printing"
        elif cur == "error" and prev != "error":
            kind, word = "error", "hit an error"
        elif cur == "paused" and prev == "printing":
            kind, word = "paused", "paused"
        if not kind:
            continue
        if key == "qidi" and kind == "paused" and any(qidi.get("runout") or []):
            continue
        lk = (key, kind)
        if now - _last_alert_at.get(lk, 0) < 10:
            continue
        _last_alert_at[lk] = now
        name = p.get("name") or key
        bits = []
        if p.get("filename"):
            bits.append(str(p["filename"]))
        if p.get("progress") is not None and kind == "finished":
            bits.append("%d%%" % int(round(float(p["progress"]))))
        if p.get("layer") and p.get("totalLayers"):
            bits.append("layer %s/%s" % (p["layer"], p["totalLayers"]))
        detail = " · ".join(bits) if bits else p.get("stateLabel", "")
        _emit_alert(key, name, kind, "%s %s" % (name, word), detail)
    try:
        _check_qidi_box_alerts(qidi)
    except Exception:
        pass
    try:
        _check_h3c_ams_alerts(h3c)
    except Exception:
        pass


def _update_temp_history(d):
    with _hist_lock:
        for key in ("qidi", "h3c"):
            p = d.get(key) or {}
            if not p.get("online"):
                continue
            for ch in ("nozzle", "bed", "chamber"):
                v = p.get(ch)
                if v is None:
                    continue
                try:
                    val = round(float(v), 1)
                except Exception:
                    continue
                arr = _temp_hist[key][ch]
                arr.append(val)
                if len(arr) > HIST_MAX:
                    del arr[:len(arr) - HIST_MAX]


def _collect_status():
    asked = time.time()
    with _collect_lock:
        with _status_lock:
            if _status_cache is not None and _status_time > asked:
                return _status_cache  # collected while we waited for the lock
        return _collect_status_unlocked()


def _collect_status_unlocked():
    global _status_cache, _status_time
    d = {"time": time.time(), "qidi": qidi_status(), "h3c": h3c_status()}
    try:
        _update_temp_history(d)
    except Exception:
        pass
    try:
        _track_history(d)
    except Exception:
        pass
    try:
        _check_alerts(d["qidi"], d["h3c"])
    except Exception:
        pass
    with _status_lock:
        _status_cache = d
        _status_time = time.time()
    return d


def _monitor_loop():
    while True:
        try:
            _collect_status()
        except Exception:
            pass
        time.sleep(2.0)


# ---------------------------------------------------------------- RFID log watch
# The QIDI box only reports "did not recognize the filament" in klippy.log, so
# tail the log through Moonraker and raise an alert for those lines.
_klog_off = None
_rfid_last = {}
_rfid_re = None


def _klog_url():
    q = CONFIG.get("qidi", {})
    return "http://%s:%s/server/files/logs/klippy.log" % (q.get("ip", ""), q.get("port", 7125))


def _box_busy_now():
    """True while a box flow/task is active (load/eject/heat etc.)."""
    global _box_busy, _box_busy_time
    if time.time() - _box_busy_time < 6.0:
        return _box_busy
    q = CONFIG.get("qidi", {})
    url = "http://%s:%s/printer/objects/query?multi_color_controller=" % (q.get("ip", ""), q.get("port", 7125))
    try:
        with urllib.request.urlopen(url, timeout=3) as r:
            st = json.load(r).get("result", {}).get("status", {}).get("multi_color_controller", {})
        task = st.get("task") or {}
        op = st.get("operation") or {}
        busy = bool(task.get("current_queue") or task.get("current_step")
                    or op.get("box_button_state") or op.get("operate_state"))
        _box_busy = busy
        _box_busy_time = time.time()
        return busy
    except Exception:
        # klippy can be blocked while a flow runs: fall back to the last
        # cached busy flag if it is recent enough
        if time.time() - _box_busy_time < 30.0:
            return _box_busy
        return False


def _check_klippy_log():
    global _klog_off, _rfid_re
    url = _klog_url()
    req = urllib.request.Request(url, method="HEAD")
    with urllib.request.urlopen(req, timeout=5) as r:
        size = int(r.headers.get("Content-Length") or 0)
    if _klog_off is None:
        _klog_off = size
        return
    if size < _klog_off:
        _klog_off = 0
    if size == _klog_off:
        return
    req = urllib.request.Request(url, headers={"Range": "bytes=%d-" % _klog_off})
    with urllib.request.urlopen(req, timeout=6) as r:
        if getattr(r, "status", None) != 206:
            return
        chunk = r.read(262144)
    _klog_off = min(size, _klog_off + len(chunk))
    txt = chunk.decode("utf-8", "replace")
    if _rfid_re is None:
        import re as _re
        _rfid_re = _re.compile(r"([0-9]{1,2}[A-D])\s+did not recognize the filament")
    if "DISABLE_BOX_DRY for BOX" in txt:
        _keep_log_stop()
    for slot in _rfid_re.findall(txt):
        now = time.time()
        if now - _rfid_last.get(slot, 0) < 30:
            continue
        # Only alert for recognition failures during a box operation (load,
        # eject, RFID read triggered by the load path). Idle/insertion/metadata
        # events also log this line and would be noise.
        if not _box_busy_now():
            print("rfid alert suppressed (box idle): slot %s" % slot, flush=True)
            continue
        _rfid_last[slot] = now
        _emit_alert("qidi", "Qidi Q2", "warning", "QIDI Box filament not recognized",
                    "Slot %s: did not recognize the filament (RFID/ID read)" % slot)


def _klog_loop():
    while True:
        try:
            _check_klippy_log()
        except Exception:
            pass
        time.sleep(4.0)


def status():
    with _status_lock:
        d = _status_cache
        age = time.time() - _status_time
    if d is None or age > 3.0:
        d = _collect_status()
    out = dict(d)
    with _alert_lock:
        if _alerts and (time.time() - _alerts[-1]["time"]) < 600:
            out["alert"] = _alerts[-1]
        else:
            out["alert"] = None
    out["night"] = CONFIG.get("night", {})
    with _hist_lock:
        out["history"] = {k: {ch: list(arr) for ch, arr in v.items()}
                          for k, v in _temp_hist.items()}
    return out


# ---------------------------------------------------------------- Print history

# ---------------------------------------------------------------- one-time import
def _import_seed():
    """Import history.json + snapshots/ from /share/printer-monitor-import once."""
    src = os.environ.get("PM_SEED_DIR") or os.path.join(BASE_DIR, "seed")
    print("[import] share=%s src=%s exists=%s" % (os.path.isdir("/share"), src, os.path.isdir(src)), flush=True)
    if not os.path.isdir(src):
        return
    marker = os.path.join(DATA_DIR, ".imported-share")
    if os.path.exists(marker):
        return
    try:
        sh = os.path.join(src, "history.json")
        if os.path.exists(sh):
            with open(sh) as f:
                old = json.load(f)
            cur = []
            if os.path.exists(HISTORY_PATH):
                try:
                    with open(HISTORY_PATH) as f:
                        cur = json.load(f)
                except Exception:
                    cur = []
            ids = set()
            merged = []
            for r in (old if isinstance(old, list) else []) + (cur if isinstance(cur, list) else []):
                if not isinstance(r, dict):
                    continue
                key = r.get("id")
                if key is not None and key in ids:
                    continue
                if key is not None:
                    ids.add(key)
                merged.append(r)
            merged.sort(key=lambda r: (r.get("ended_at") or r.get("started_at") or 0))
            tmp = HISTORY_PATH + ".tmp"
            with open(tmp, "w") as f:
                json.dump(merged[-100:], f, indent=1)
            os.replace(tmp, HISTORY_PATH)
        sd = os.path.join(src, "snapshots")
        if os.path.isdir(sd):
            os.makedirs(SNAPSHOTS_DIR, exist_ok=True)
            for fn in os.listdir(sd):
                sp = os.path.join(sd, fn)
                dp = os.path.join(SNAPSHOTS_DIR, fn)
                if os.path.isfile(sp) and not os.path.exists(dp):
                    with open(sp, "rb") as rf, open(dp, "wb") as wf:
                        wf.write(rf.read())
        with open(marker, "w") as f:
            f.write("ok\n")
    except Exception as e:
        print("[import] error: %r" % (e,), flush=True)


def _load_history():
    global _history
    try:
        with open(HISTORY_PATH) as f:
            data = json.load(f)
        if isinstance(data, list):
            with _history_lock:
                _history = data[-100:]
    except Exception:
        pass


def _save_history():
    with _history_lock:
        data = list(_history)
    try:
        tmp = HISTORY_PATH + ".tmp"
        with open(tmp, "w") as f:
            json.dump(data, f, indent=1)
        os.replace(tmp, HISTORY_PATH)
    except Exception:
        pass


def _capture_history_snapshot(key, rec):
    try:
        data = None
        if key == "h3c":
            with _frame_cond:
                frame = _h3c_frame
                ftime = _h3c_frame_time
            if frame and (time.time() - ftime) < 8:
                data = frame
        else:
            q = CONFIG.get("qidi", {})
            req = urllib.request.Request("http://%s/webcam/?action=snapshot" % q.get("ip"))
            with urllib.request.urlopen(req, timeout=3) as r:
                data = r.read()
        if not data or data[:2] != b"\xff\xd8":
            return
        os.makedirs(SNAPSHOTS_DIR, exist_ok=True)
        ended = rec.get("ended_at") or time.time()
        rid = int(rec.get("id") or 0) % 10000
        fname = "%s-%s-%04d.jpg" % (time.strftime("%Y%m%d-%H%M%S", time.localtime(ended)), key, rid)
        with open(os.path.join(SNAPSHOTS_DIR, fname), "wb") as f:
            f.write(data)
        with _history_lock:
            rec["snapshot"] = "/snapshots/" + fname
        _save_history()
    except Exception:
        pass


def _finalize_job(key, p, result, now):
    job = _active_jobs.pop(key, None)
    if not job:
        return
    prog = p.get("progress")
    if prog is None:
        prog = job.get("progress")
    rec = {
        "id": int(now * 1000),
        "printer": key,
        "name": job.get("printer") or p.get("name") or key,
        "filename": job.get("filename") or p.get("filename") or "",
        "result": result,
        "started_at": job.get("started_at", now),
        "ended_at": now,
        "duration": round(max(0.0, now - float(job.get("started_at", now))), 1),
        "progress": prog,
        "layer": p.get("layer") if p.get("layer") is not None else job.get("layer"),
        "totalLayers": p.get("totalLayers") if p.get("totalLayers") is not None else job.get("totalLayers"),
        "snapshot": None,
    }
    with _history_lock:
        _history.append(rec)
        del _history[:-100]
    _save_history()
    threading.Thread(target=_capture_history_snapshot, args=(key, rec), daemon=True).start()


def _track_history(d):
    now = time.time()
    for key in ("qidi", "h3c"):
        p = d.get(key) or {}
        if not p.get("online"):
            continue
        state = p.get("state") or "idle"
        fn = (p.get("filename") or "").strip()
        job = _active_jobs.get(key)
        if state in ("printing", "paused"):
            if job is None:
                _active_jobs[key] = {
                    "key": key, "printer": p.get("name") or key, "filename": fn,
                    "started_at": now, "last_seen": now, "last_state": state,
                    "progress": p.get("progress"), "layer": p.get("layer"),
                    "totalLayers": p.get("totalLayers"),
                }
            elif fn and job.get("filename") and fn != job.get("filename") and state == "printing":
                _finalize_job(key, p, "cancelled", now)
                _active_jobs[key] = {
                    "key": key, "printer": p.get("name") or key, "filename": fn,
                    "started_at": now, "last_seen": now, "last_state": state,
                    "progress": p.get("progress"), "layer": p.get("layer"),
                    "totalLayers": p.get("totalLayers"),
                }
            else:
                job["last_seen"] = now
                job["last_state"] = state
                if fn:
                    job["filename"] = fn
                job["progress"] = p.get("progress")
                job["layer"] = p.get("layer")
                job["totalLayers"] = p.get("totalLayers")
        elif job is not None:
            if state == "done":
                result = "finished"
            elif state == "error":
                result = "error"
            else:
                prog = p.get("progress")
                try:
                    result = "finished" if (prog is not None and float(prog) >= 99.0) else "cancelled"
                except Exception:
                    result = "cancelled"
            _finalize_job(key, p, result, now)


def _set_h3c_camera(camera_id):
    """Switch the H3C liveview camera (only one RTSP stream is active at a time)."""
    global _h3c_seq
    with _lock:
        client = _h3c_client
    serial = CONFIG.get("h3c", {}).get("serial", "")
    if client is None or not client.is_connected():
        return False, "MQTT not connected"
    _h3c_seq += 1
    payload = {"camera": {
        "camera_id": int(camera_id),
        "command": "change_liveview_cam_idx",
        "peer_name": "studio",
        "sequence_id": str(_h3c_seq),
        "version": 1,
    }}
    info = client.publish("device/%s/request" % serial, json.dumps(payload), qos=0)
    try:
        info.wait_for_publish(timeout=3)
    except Exception:
        pass
    if getattr(info, "rc", 1) != 0:
        return False, "publish rc=%s" % getattr(info, "rc", "?")
    for proc in (_h3c_cam_proc, _h3c_hi_proc):
        if proc is not None:
            try:
                proc.kill()
            except Exception:
                pass
    return True, "camera %s requested (seq %s)" % (camera_id, _h3c_seq)


# ---------------------------------------------------------------- Printer control
def _control(printer, action):
    if printer == "qidi":
        q = CONFIG.get("qidi", {})
        url = "http://%s:%s/printer/print/%s" % (q.get("ip"), q.get("port", 7125), action)
        req = urllib.request.Request(url, data=b"{}",
                                     headers={"Content-Type": "application/json"}, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=4) as r:
                body = r.read().decode("utf-8", "replace")[:200]
                return 200 <= r.status < 300, body or ("HTTP %s" % r.status)
        except urllib.error.HTTPError as e:
            try:
                msg = e.read().decode("utf-8", "replace")[:160]
            except Exception:
                msg = ""
            return False, ("HTTP %s %s" % (e.code, msg)).strip()
        except Exception as e:
            return False, str(e)[:160]
    if printer == "h3c":
        global _h3c_seq
        with _lock:
            client = _h3c_client
        serial = CONFIG.get("h3c", {}).get("serial", "")
        if client is None or not client.is_connected():
            return False, "MQTT not connected"
        cmd = {"pause": "pause", "resume": "resume", "cancel": "stop"}.get(action)
        if not cmd:
            return False, "bad action"
        _h3c_seq += 1
        payload = {"print": {"sequence_id": str(_h3c_seq), "command": cmd}}
        info = client.publish("device/%s/request" % serial, json.dumps(payload), qos=0)
        try:
            info.wait_for_publish(timeout=3)
        except Exception:
            pass
        if getattr(info, "rc", 1) == 0:
            return True, "sent %s (seq %s)" % (cmd, _h3c_seq)
        return False, "publish rc=%s" % getattr(info, "rc", "?")
    return False, "unknown printer"


# ---------------------------------------------------------------- HTTP server
# ---------------------------------------------------------------- Keep-dry (NUC timer)
def _keep_load():
    try:
        with open(KEEPDRY_PATH, "r", encoding="utf-8") as f:
            data = json.load(f) or {}
    except Exception:
        return
    with _keep_lock:
        _keep.update(_KEEP_CYCLE)
        for k in _KEEP_SAVED:
            if k in data:
                _keep[k] = data[k]
        try:
            _keep["temp"] = max(45, min(65, int(_keep["temp"])))
            _keep["hours"] = max(1, min(24, int(_keep["hours"])))
        except Exception:
            _keep["temp"], _keep["hours"] = 45, 12
        try:
            _keep_levels(_keep["hum_on"], _keep["hum_off"])
        except ValueError:
            _keep["hum_on"], _keep["hum_off"] = 40, 15
        _keep["enabled"] = bool(_keep["enabled"])
        _keep["armed"] = bool(_keep["armed"]) and _keep["enabled"]
        _keep["boot_check"] = True


def _keep_levels(on, off):
    for v in (on, off):
        if isinstance(v, bool) or not isinstance(v, int):
            raise ValueError("humidity levels must be whole numbers")
    if not (20 <= on <= 80 and 5 <= off <= on - 10):
        raise ValueError("humidity: on must be 20-80 %, off at least 5 % and 10 below on")


def _keep_save_locked():
    try:
        data = {k: _keep[k] for k in _KEEP_SAVED}
        tmp = KEEPDRY_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, KEEPDRY_PATH)
        return True
    except Exception:
        return False


def _keep_public():
    with _keep_lock:
        return {
            "enabled": bool(_keep["enabled"]),
            "armed": bool(_keep["armed"]),
            "temp": int(_keep["temp"]),
            "hours": int(_keep["hours"]),
            "hum_on": int(_keep["hum_on"]),
            "hum_off": int(_keep["hum_off"]),
            "heating": bool(_keep["armed"] and _keep["saw_dry"]),
            "last_msg": _keep.get("last_msg") or "",
            "last_restart_at": _keep.get("last_restart_at") or 0,
        }


def _keep_update(body):
    nt = nh = None
    if "temp" in body:
        v = body.get("temp")
        if isinstance(v, bool):
            raise ValueError("temp must be an integer 45-65")
        try:
            nt = int(v)
        except Exception:
            raise ValueError("temp must be an integer 45-65")
        if nt < 45 or nt > 65:
            raise ValueError("temp must be 45-65")
    if "hours" in body:
        v = body.get("hours")
        if isinstance(v, bool):
            raise ValueError("hours must be an integer 1-24")
        try:
            nh = int(v)
        except Exception:
            raise ValueError("hours must be an integer 1-24")
        if nh < 1 or nh > 24:
            raise ValueError("hours must be 1-24")
    for k in ("enabled", "armed"):
        if k in body and not isinstance(body.get(k), bool):
            raise ValueError("%s must be true/false" % k)
    if body.get("armed") and body.get("enabled") is False:
        raise ValueError("cannot arm and disable at the same time")
    with _keep_lock:
        snap = dict(_keep)
        on, off = body.get("hum_on", _keep["hum_on"]), body.get("hum_off", _keep["hum_off"])
        _keep_levels(on, off)
        try:
            _keep["hum_on"], _keep["hum_off"] = on, off
            if nt is not None:
                _keep["temp"] = nt
            if nh is not None:
                _keep["hours"] = nh
            if "enabled" in body:
                _keep["enabled"] = body["enabled"]
                if not _keep["enabled"]:
                    _keep["armed"] = False
                    _keep["last_msg"] = "off"
            if "armed" in body:
                if body["armed"]:
                    _keep["enabled"] = True
                    _keep["armed"] = True
                    _keep["boot_check"] = False
                    _keep.update(_KEEP_CYCLE)
                    _keep["own_run"] = False
                    _keep["last_off_at"] = 0.0
                    _keep["last_msg"] = _keep_watch_msg(_keep)
                else:
                    _keep["armed"] = False
                    _keep["enabled"] = body.get("enabled", False)
                    _keep["last_msg"] = "disarmed"
            if not _keep_save_locked():
                raise RuntimeError("failed to persist keepdry state")
        except Exception:
            _keep.clear()
            _keep.update(snap)
            raise
    return _keep_public()


def _qidi_gcode(script):
    """(True, reply), (False, error) if refused or not delivered, or (None, error)
    if there was no answer: the command may be queued in Klipper and still run."""
    q = CONFIG.get("qidi", {})
    url = "http://%s:%s/printer/gcode/script" % (q.get("ip"), q.get("port", 7125))
    data = json.dumps({"script": script}).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return 200 <= r.status < 300, r.read().decode("utf-8", "replace")[:120]
    except urllib.error.URLError as e:  # includes HTTPError; not raised once sent
        return False, str(e)[:120]
    except Exception as e:
        return None, str(e)[:120]


def _box_busy_fresh():
    """Fail-closed fresh query: True if a box task is active or unknown."""
    q = CONFIG.get("qidi", {})
    url = "http://%s:%s/printer/objects/query?multi_color_controller=" % (q.get("ip", ""), q.get("port", 7125))
    try:
        with urllib.request.urlopen(url, timeout=3) as r:
            st = json.load(r).get("result", {}).get("status", {}).get("multi_color_controller", {})
        task = st.get("task") or {}
        op = st.get("operation") or {}
        return bool(task.get("current_queue") or task.get("current_step")
                    or op.get("box_button_state") or op.get("operate_state"))
    except Exception:
        return True


def _keep_watch_msg(st):
    return "watching humidity: heat on at %d%%, off at %d%% (%d C)" % (st["hum_on"], st["hum_off"], st["temp"])


def _keep_say(msg):
    with _keep_lock:
        if _keep.get("armed") and _keep.get("last_msg") != msg:
            _keep["last_msg"] = msg
            _keep_save_locked()


def _keep_disarm(msg, alert=True):
    """Switch keep-dry off; alert unless the user did it on purpose."""
    with _keep_lock:
        if not _keep.get("armed"):
            return
        _keep["armed"] = _keep["enabled"] = _keep["own_run"] = False
        _keep.update(_KEEP_CYCLE)
        _keep["last_msg"] = "disarmed: " + msg
        _keep_save_locked()
    print("keep-dry disarmed: %s" % msg, flush=True)
    if alert:
        try:
            _emit_alert("qidi", "Qidi Q2", "warning", "Keep-dry stopped", msg)
        except Exception:
            pass


def _keep_log_stop():
    """The printer logged a STOP: ours once per STOP sent, otherwise the user's."""
    with _keep_lock:
        ours = time.time() - float(_keep.get("own_stop_at") or 0.0) < 60.0
        _keep["own_stop_at"] = 0.0
    if not ours:
        _keep_disarm("drying stopped", alert=False)


def _keep_humidity(box):
    try:
        h = float(box.get("humidity"))
    except (TypeError, ValueError):
        return None
    return h if 0 < h <= 100 else None


def _keep_blocker(q, box):
    """Why heating may not start now, or None. Slots only matter with rotation."""
    if q.get("state") in ("printing", "paused"):
        return "printer is printing"
    if not box.get("online"):
        return "box offline"
    roll = box.get("drying_roll")
    if roll is None:
        return "spool rotation state unknown"
    if roll:
        ins = box.get("box_inserted") or []
        if len(ins) < 4 or any(x is None or int(x) != 0 for x in ins) or box.get("loaded") is not False:
            return "spool rotation is on with filament loaded"
    return None


def _keep_tick():
    with _keep_lock:
        st = dict(_keep)
    if not st["enabled"] or not st["armed"]:
        return
    with _status_lock:
        d = _status_cache
        age = time.time() - _status_time
    if not d or age > 15.0:
        return
    q = d.get("qidi") or {}
    box = q.get("box") or {}
    if not q.get("online") or not box:
        return
    if not q.get("klipperReady"):
        if st["saw_dry"]:
            _keep_disarm("klipper not ready (%s)" % (q.get("klipperState") or "?"))
        return
    now = time.time()
    if str(box.get("dry_state")) == "1":
        _keep_running(st, box, now)
    else:
        _keep_idle(st, q, box, now)


def _keep_running(st, box, now):
    hum = _keep_humidity(box)
    try:
        et = float(box.get("end_time") or 0)
    except Exception:
        et = 0.0
    with _keep_lock:
        if not _keep["armed"]:
            return
        if not _keep["saw_dry"]:
            _keep["saw_dry"] = True
            _keep["own_run"] = bool(_keep["starting"])
            _keep["fail_count"] = 0
            _keep["last_msg"] = ("heating until %d%% humidity" % _keep["hum_off"] if _keep["own_run"]
                                 else "your drying run finishes first, then humidity decides")
            _keep_save_locked()
        own = _keep["own_run"]
        _keep["starting"] = None
        _keep["boot_check"] = False
        _keep["end_time_last"], _keep["dry_seen_at"], _keep["hum_last"] = et, now, hum
        if (not own or hum is None or hum > _keep["hum_off"] or now - _keep["own_since"] < KEEP_MIN_RUN
                or (_keep["stopping"] and now < _keep["busy_until"])):
            return
        _keep["stopping"] = True
        _keep["own_stop_at"] = now
        _keep["busy_until"] = now + 30.0   # repeated if it has no effect by then
    ok, detail = _qidi_gcode("BOX_STOP_DRYING BOX=1")
    print("keep-dry stop at %.0f%%: %s %s" % (hum, ok, detail), flush=True)


def _keep_idle(st, q, box, now):
    if st["saw_dry"]:                      # a run just ended: by us, its timer, or somebody
        if not st["stopping"]:
            if st.get("boot_check"):
                _keep_disarm("the dryer stopped while the monitor was restarting")
                return
            if st["end_time_last"] > 2.0:
                if now - st["dry_seen_at"] > 30.0:
                    _keep_disarm("lost contact with the printer while drying; the dryer is off")
                else:
                    _keep_disarm("drying stopped before timer end (%.0f min left)" % st["end_time_last"], alert=False)
                return
        missed = st["own_run"] and not st["stopping"] and not (
            st["hum_last"] is not None and st["hum_last"] <= st["hum_off"])
        misses = st["misses"] + 1 if missed else 0
        if misses >= 2:
            _keep_disarm("two drying runs did not get the humidity down to %d%%; is the lid open?" % st["hum_off"])
            return
        with _keep_lock:
            if not _keep["armed"]:
                return
            _keep.update({"saw_dry": False, "stopping": False, "own_run": False, "misses": misses,
                          "last_off_at": now, "busy_until": 0.0, "last_msg": _keep_watch_msg(_keep)})
            _keep_save_locked()
        return
    with _keep_lock:
        _keep["boot_check"] = False
    if now < st["busy_until"]:
        return
    if st["starting"]:                     # START had no effect
        if st["starting"] == "unknown":
            _keep_disarm("no answer to the drying start; it may still run later, check the printer")
            return
        if st["fail_count"] + 1 >= 3:
            _keep_disarm("drying did not start after 3 attempts")
            return
        with _keep_lock:
            _keep["fail_count"] += 1
            _keep["starting"] = None

    hum = _keep_humidity(box)
    if hum is None:
        _keep_say("paused: no humidity reading")
        return
    if hum < st["hum_on"] or now - st["last_off_at"] < KEEP_MIN_REST:
        _keep_say(_keep_watch_msg(st))
        return
    why = _keep_blocker(q, box)
    if not why:
        # Fresh look immediately before sending.
        try:
            q2 = qidi_status()
        except Exception:
            return
        box2 = q2.get("box") or {}
        hum2 = _keep_humidity(box2)
        if (not q2.get("online") or not q2.get("klipperReady") or str(box2.get("dry_state")) != "0"
                or hum2 is None or hum2 < st["hum_on"]):
            return
        why = _keep_blocker(q2, box2) or ("box task active" if _box_busy_fresh() else None)
    if why:
        _keep_say("paused: " + why)
        return

    with _keep_lock:
        if not (_keep["enabled"] and _keep["armed"]):
            return
        t = max(45, min(65, int(_keep["temp"])))
        h = max(1, min(24, int(_keep["hours"])))
        _keep.update({"starting": "sent", "busy_until": now + 30.0, "own_since": now, "last_restart_at": now,
                      "last_msg": "humidity %.0f%%: starting to heat (%d C)" % (hum2, t)})
        _keep_save_locked()
    ok, detail = _qidi_gcode("BOX_START_DRYING BOX=1 TIME=%d TEMP=%d" % (h, t))
    print("keep-dry start %s: %s" % ({True: "ok", False: "FAILED"}.get(ok, "UNKNOWN"), detail), flush=True)
    with _keep_lock:
        if ok is None and _keep["armed"]:
            _keep["starting"] = "unknown"
            _keep["busy_until"] = now + KEEP_UNKNOWN_WAIT


def _keep_loop():
    while True:
        try:
            _keep_tick()
        except Exception:
            pass
        time.sleep(2.0)


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass

    def _host_ok(self):
        """Refuse public DNS names: a website could point its own name at this
        machine (DNS rebinding) and read the monitor through a visitor's browser."""
        raw = self.headers.get("Host")
        if raw is None:
            return True     # browsers always send one
        try:
            u = urllib.parse.urlsplit("//" + raw.strip())
            host = u.hostname or ""
        except ValueError:
            return False
        if not host or u.netloc != raw.strip() or "@" in raw:
            return False
        try:
            ipaddress.ip_address(host)
            return True
        except ValueError:
            return "." not in host or host.endswith(".local")

    def _signed_in(self):
        if _password is None:
            return False
        if not _password:
            return True
        want = _login_token().encode()
        for part in (self.headers.get("Cookie") or "").split(";"):
            k, _, v = part.strip().partition("=")
            if k == LOGIN_COOKIE and hmac.compare_digest(v.encode("utf-8", "replace"), want):
                return True
        return False

    def _origin_allowed(self, origin):
        if not origin:
            return False
        q = CONFIG.get("qidi", {}) or {}
        hosts = [str(h).lower() for h in [q.get("ip")] + list(q.get("hostnames") or []) if h]
        allowed = {"http://" + h + port for h in hosts for port in ("", ":80", ":10088")}
        return origin.rstrip("/").lower() in allowed

    def _send(self, code, ctype, body, extra=None):
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        origin = self.headers.get("Origin")
        if origin and self._origin_allowed(origin):
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Vary", "Origin")
        if extra:
            for k, v in extra.items():
                self.send_header(k, v)
        self.end_headers()
        try:
            self.wfile.write(body)
        except Exception:
            pass

    def _serve_h3c_hi(self):
        global _h3c_hi_proc
        if not _h3c_hi_lock.acquire(blocking=False):
            self._send(503, "text/plain", b"busy")
            return
        p = None
        try:
            h = CONFIG.get("h3c", {})
            code = str(h.get("access_code") or "").strip()
            if not code:
                self._send(503, "text/plain", b"no code")
                return
            try:
                p = _open_h3c_video("fps=4,scale=960:-2:flags=fast_bilinear", "3")
            except Exception:
                self._send(503, "text/plain", b"camera unavailable")
                return
            _h3c_hi_proc = p
            self.send_response(200)
            self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=frame")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            buf = b""
            stdout = p.stdout
            if stdout is None:
                return
            while True:
                chunk = _read_stream(stdout, 16384)
                if not chunk:
                    break
                buf += chunk
                while True:
                    s = buf.find(b"\xff\xd8")
                    if s < 0:
                        if len(buf) > 131072:
                            buf = buf[-8192:]
                        break
                    e = buf.find(b"\xff\xd9", s + 2)
                    if e < 0:
                        if s > 0:
                            buf = buf[s:]
                        if len(buf) > 4000000:
                            buf = buf[-8192:]
                        break
                    frame = buf[s:e + 2]
                    buf = buf[e + 2:]
                    self.wfile.write(b"--frame\r\nContent-Type: image/jpeg\r\nContent-Length: "
                                     + str(len(frame)).encode() + b"\r\n\r\n")
                    self.wfile.write(frame)
                    self.wfile.write(b"\r\n")
                    self.wfile.flush()
        except Exception:
            pass
        finally:
            if p is not None:
                try:
                    p.kill()
                    p.wait(timeout=2)
                except Exception:
                    pass
            _h3c_hi_proc = None
            _h3c_hi_lock.release()

    def do_OPTIONS(self):
        if not self._host_ok():
            self._send(403, "text/plain", "host not allowed")
            return
        origin = self.headers.get("Origin")
        if origin and self._origin_allowed(origin):
            self.send_response(204)
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Access-Control-Allow-Methods", "GET,POST,OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Content-Type")
            self.send_header("Access-Control-Max-Age", "600")
            self.send_header("Vary", "Origin")
            self.end_headers()
        else:
            self._send(403, "text/plain", "forbidden")

    def do_GET(self):
        if not self._host_ok():
            self._send(403, "text/plain", "host not allowed")
            return
        path = urllib.parse.urlparse(self.path).path
        if path == "/api/keepdry":
            self._send(200, "application/json", json.dumps(_keep_public()))
            return
        signed_in = self._signed_in()
        if path == "/" or path == "/index.html":
            try:
                with open(os.path.join(STATIC_PATH, "index.html" if signed_in else "login.html"), "rb") as f:
                    page = f.read()
                if _password is None:
                    page = page.replace(b'role="alert"></p>', b'role="alert">' + LOCKED_MSG.encode() + b"</p>")
                self._send(200, "text/html; charset=utf-8", page)
            except Exception as e:
                self._send(500, "text/plain", "missing index.html: %s" % e)
            return
        if not signed_in:
            self._send(401, "application/json", json.dumps({"ok": False, "error": "login required"}))
            return
        if path == "/api/history":
            with _history_lock:
                hist = list(reversed(_history))
            self._send(200, "application/json", json.dumps({"history": hist}))
            return
        if path.startswith("/snapshots/"):
            name = os.path.basename(path)
            fp = os.path.join(SNAPSHOTS_DIR, name)
            if name and os.path.isfile(fp):
                try:
                    with open(fp, "rb") as f:
                        self._send(200, "image/jpeg", f.read())
                except Exception:
                    self._send(404, "text/plain", "not found")
            else:
                self._send(404, "text/plain", "not found")
            return
        if path == "/api/status":
            self._send(200, "application/json", json.dumps(status()))
            return
        if path == "/cam/h3c.mjpg":
            self.send_response(200)
            self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=frame")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            last = 0
            idle = 0
            try:
                while True:
                    with _frame_cond:
                        if _h3c_frame_seq == last:
                            _frame_cond.wait(timeout=2.0)
                        seq = _h3c_frame_seq
                        frame = _h3c_frame
                    if frame is None or seq == last:
                        idle += 1
                        if idle > 30:
                            break
                        continue
                    idle = 0
                    last = seq
                    self.wfile.write(b"--frame\r\nContent-Type: image/jpeg\r\nContent-Length: "
                                     + str(len(frame)).encode() + b"\r\n\r\n")
                    self.wfile.write(frame)
                    self.wfile.write(b"\r\n")
                    self.wfile.flush()
            except Exception:
                pass
            return
        if path == "/cam/h3c-hi.mjpg":
            self._serve_h3c_hi()
            return
        if path == "/cam/h3c/snap":
            frame = _h3c_frame
            if frame is None or (time.time() - _h3c_frame_time) > 8:
                self._send(503, "image/jpeg", b"")
            else:
                self._send(200, "image/jpeg", frame)
            return
        if path == "/cam/qidi/snap":
            q = CONFIG["qidi"]
            try:
                req = urllib.request.Request("http://%s/webcam/?action=snapshot" % q["ip"])
                with urllib.request.urlopen(req, timeout=4) as r:
                    self._send(200, "image/jpeg", r.read())
            except Exception:
                self._send(502, "image/jpeg", b"")
            return
        if path == "/cam/qidi/stream":
            q = CONFIG["qidi"]
            try:
                r = urllib.request.urlopen("http://%s/webcam/?action=stream" % q["ip"], timeout=5)
                self.send_response(200)
                self.send_header("Content-Type", r.headers.get("Content-Type", "multipart/x-mixed-replace"))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                while True:
                    chunk = r.read(8192)
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    self.wfile.flush()
            except Exception:
                pass
            return
        self._send(404, "text/plain", "not found")

    def _post_origin_ok(self):
        origin = self.headers.get("Origin")
        if not origin:
            return True
        if self._origin_allowed(origin):
            return True
        # allow same-origin IP/localhost dashboard (DNS-rebinding-safe)
        try:
            host = (self.headers.get("Host") or "").split(":")[0]
            o = urllib.parse.urlparse(origin)
            oh = (o.hostname or "")
            try:
                ipaddress.ip_address(oh)
                is_ip = True
            except Exception:
                is_ip = oh == "localhost"
            if is_ip and oh == host:
                return True
        except Exception:
            pass
        return False

    def do_POST(self):
        if not self._host_ok():
            self._send(403, "application/json", json.dumps({"ok": False, "error": "host not allowed"}))
            return
        path = urllib.parse.urlparse(self.path).path
        try:
            ctype = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
            if ctype != "application/json":
                self._send(415, "application/json", json.dumps({"ok": False, "error": "Content-Type must be application/json"}))
                return
            if not self._post_origin_ok():
                self._send(403, "application/json", json.dumps({"ok": False, "error": "origin not allowed"}))
                return
            if path not in OPEN_PATHS and not self._signed_in():
                self._send(401, "application/json", json.dumps({"ok": False, "error": "login required"}))
                return
            length = int(self.headers.get("Content-Length") or 0)
            if length < 0 or length > 8192:
                raise ValueError("bad length")
            raw = self.rfile.read(length) if length else b"{}"
            body = json.loads(raw.decode("utf-8"))
            if not isinstance(body, dict):
                raise ValueError("bad body")
            if path == "/api/login":
                code = _login(self.client_address[0], body.get("password"))
                err = {401: "Wrong password", 429: "Too many attempts, wait a minute",
                       503: LOCKED_MSG}.get(code)
                self._send(code, "application/json", json.dumps({"ok": code == 200, "error": err}),
                           {"Set-Cookie": "%s=%s; Path=/; Max-Age=31536000; HttpOnly; SameSite=Lax"
                                          % (LOGIN_COOKIE, _login_token())} if code == 200 else None)
                return
            if path == "/api/keepdry":
                try:
                    pub = _keep_update(body)
                except ValueError as e:
                    self._send(400, "application/json", json.dumps({"ok": False, "error": str(e)}))
                    return
                except Exception as e:
                    self._send(500, "application/json", json.dumps({"ok": False, "error": str(e)[:160]}))
                    return
                self._send(200, "application/json", json.dumps({"ok": True, "keepdry": pub}))
                return
            if path == "/api/h3c/camera":
                cid = int(body.get("camera_id"))
                if cid < 1 or cid > 16:
                    raise ValueError("bad camera_id")
                ok, detail = _set_h3c_camera(cid)
                self._send(200 if ok else 502, "application/json",
                           json.dumps({"ok": ok, "detail": detail}))
                return
            if path != "/api/control":
                self._send(404, "application/json", json.dumps({"ok": False, "error": "not found"}))
                return
            if not body.get("confirm"):
                self._send(400, "application/json",
                           json.dumps({"ok": False, "error": "hold-to-confirm required"}))
                return
            printer = str(body.get("printer") or "").lower()
            action = str(body.get("action") or "").lower()
            if printer not in ("qidi", "h3c") or action not in ("pause", "resume", "cancel"):
                self._send(400, "application/json",
                           json.dumps({"ok": False, "error": "bad printer/action"}))
                return
            ok, detail = _control(printer, action)
            self._send(200 if ok else 502, "application/json",
                       json.dumps({"ok": ok, "detail": detail}))
        except Exception as e:
            self._send(400, "application/json", json.dumps({"ok": False, "error": str(e)[:160]}))


def main():
    global _password
    _password = _load_password()
    print("login: %s" % ("locked, set monitor_password in the add-on options" if _password is None else "on" if _password
                         else "off (allow_no_password is on)"), flush=True)
    _import_seed()
    _load_history()
    _keep_load()
    _bambu_connect()
    threading.Thread(target=_h3c_camera_loop, daemon=True).start()
    threading.Thread(target=_monitor_loop, daemon=True).start()
    threading.Thread(target=_klog_loop, daemon=True).start()
    threading.Thread(target=_keep_loop, daemon=True).start()
    srv = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    print("printer-monitor listening on :%d" % PORT, flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    main()
