"""The monitor sends the H3C access code only to the real printer (fake printers here)."""
from __future__ import annotations

import importlib.util
import os
import shutil
import socket
import ssl
import subprocess
import tempfile
import threading
import time

import pytest

ADDON = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "addon", "server.py")
pytestmark = pytest.mark.skipif(not os.path.isfile(ADDON) or not shutil.which("openssl"),
                                reason="printer-monitor addon or openssl not present")
SERIAL, CODE = "TESTSERIAL001", "c0de1234"


def _run(*args):
    subprocess.run(["openssl", *args], check=True, capture_output=True)


@pytest.fixture(scope="module")
def pki(tmp_path_factory):
    """Two makers, each root -> device CA -> printer, plus one printer with another serial."""
    d = tmp_path_factory.mktemp("pki")
    ext = d / "ca.ext"
    ext.write_text("basicConstraints=critical,CA:TRUE\n")
    leaf_ext = d / "leaf.ext"
    leaf_ext.write_text("basicConstraints=critical,CA:FALSE\n")

    def signed(name, cn, ca, extfile):
        _run("req", "-newkey", "rsa:2048", "-nodes", "-keyout", f"{d}/{name}.key",
             "-out", f"{d}/{name}.csr", "-subj", f"/CN={cn}")
        _run("x509", "-req", "-in", f"{d}/{name}.csr", "-CA", f"{d}/{ca}.pem", "-CAkey",
             f"{d}/{ca}.key", "-CAcreateserial", "-days", "2", "-extfile", str(extfile),
             "-out", f"{d}/{name}.pem")

    for maker in ("real", "fake"):
        _run("req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", f"{d}/{maker}.key",
             "-out", f"{d}/{maker}.pem", "-days", "2", "-subj", f"/CN={maker} root")
        signed(maker + "-dev", maker + " device CA", maker, ext)
    for name, cn, maker in (("good", SERIAL, "real"), ("renewed", SERIAL, "real"),
                            ("other", "OTHERSERIAL", "real"), ("forged", SERIAL, "fake")):
        signed(name, cn, maker + "-dev", leaf_ext)
        (d / f"{name}-chain.pem").write_text(
            (d / f"{name}.pem").read_text() + (d / f"{maker}-dev.pem").read_text())
    return d


class Printer:
    """TLS server that records what it is sent once the connection is up."""

    def __init__(self, pki, name, chain=True, reply=b""):
        self.got, self.reply = b"", reply
        self.ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self.ctx.load_cert_chain(pki / f"{name}{'-chain' if chain else ''}.pem", pki / f"{name}.key")
        self.sock = socket.create_server(("127.0.0.1", 0))
        self.port = self.sock.getsockname()[1]
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self):
        while True:
            try:
                raw, _ = self.sock.accept()
            except OSError:
                return
            try:
                raw.settimeout(3)
                with self.ctx.wrap_socket(raw, server_side=True) as s:
                    while True:
                        data = s.recv(4096)
                        if not data:
                            break
                        self.got += data
                        if self.reply:
                            s.sendall(self.reply)
            except OSError:
                pass

    def close(self):
        self.sock.close()


@pytest.fixture()
def srv(pki, monkeypatch):
    monkeypatch.setenv("PM_DATA_DIR", tempfile.mkdtemp(prefix="pmid-"))
    spec = importlib.util.spec_from_file_location("pm_server_identity", ADDON)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    mod.CONFIG["h3c"] = {"ip": "127.0.0.1", "serial": SERIAL, "access_code": CODE}
    monkeypatch.setattr(mod, "H3C_CA", str(pki / "real.pem"), raising=False)
    yield mod
    if mod._h3c_client is not None:
        mod._h3c_client.loop_stop()


def _wait(cond, seconds=6):
    end = time.time() + seconds
    while time.time() < end and not cond():
        time.sleep(0.02)
    return cond()


def _mqtt(srv, monkeypatch, printer):
    import paho.mqtt.client as mqtt
    real = mqtt.Client.connect_async
    monkeypatch.setattr(mqtt.Client, "connect_async",
                        lambda self, host, port, **kw: real(self, host, printer.port, **kw))
    srv._bambu_connect()


def test_code_goes_to_the_real_printer(srv, pki, monkeypatch):
    p = Printer(pki, "good")
    _mqtt(srv, monkeypatch, p)
    assert _wait(lambda: CODE.encode() in p.got)
    assert srv._h3c_state["error"] != srv.H3C_ID_ERROR
    p.close()


@pytest.mark.parametrize("name", ["forged", "other"])
def test_fake_printer_gets_nothing(srv, pki, monkeypatch, name):
    p = Printer(pki, name)
    _mqtt(srv, monkeypatch, p)
    assert _wait(lambda: srv._h3c_state["error"] == srv.H3C_ID_ERROR)
    time.sleep(0.2)
    assert p.got == b""
    assert srv._h3c_state["online"] is False and srv._h3c_cert is None
    p.close()


def test_missing_ca_file_sends_nothing(srv, pki, monkeypatch, tmp_path):
    p = Printer(pki, "good")
    monkeypatch.setattr(srv, "H3C_CA", str(tmp_path / "none.pem"))
    _mqtt(srv, monkeypatch, p)
    time.sleep(0.3)
    assert p.got == b"" and srv._h3c_state["error"]
    p.close()


def _der(pki, name):
    return ssl.PEM_cert_to_DER_cert((pki / f"{name}.pem").read_text())


def test_camera_waits_for_the_printer_check(srv, pki, monkeypatch):
    p = Printer(pki, "good", chain=False)
    monkeypatch.setattr(srv, "H3C_CAM_PORT", p.port)
    with pytest.raises(OSError):
        srv._h3c_tunnel()
    assert p.got == b""
    p.close()


@pytest.mark.parametrize("name", ["forged", "other", "renewed"])
def test_camera_refuses_another_certificate(srv, pki, monkeypatch, name):
    p = Printer(pki, name, chain=False)
    monkeypatch.setattr(srv, "H3C_CAM_PORT", p.port)
    srv._h3c_cert = _der(pki, "good")
    with pytest.raises(OSError):
        srv._h3c_tunnel()
    assert p.got == b""
    p.close()


def test_camera_tunnel_carries_data_both_ways(srv, pki, monkeypatch):
    big = os.urandom(300000)
    p = Printer(pki, "good", chain=False, reply=big)
    monkeypatch.setattr(srv, "H3C_CAM_PORT", p.port)
    srv._h3c_cert = _der(pki, "good")
    port = srv._h3c_tunnel()
    with socket.create_connection(("127.0.0.1", port), 3) as c:
        c.sendall(b"DESCRIBE")
        c.settimeout(5)
        got = b""
        while len(got) < len(big):
            got += c.recv(65536)
    assert got == big and p.got == b"DESCRIBE"
    # one use only
    with pytest.raises(OSError):
        socket.create_connection(("127.0.0.1", port), 1)
    p.close()


def test_ffmpeg_only_talks_to_the_tunnel(srv, monkeypatch):
    seen = []
    monkeypatch.setattr(srv, "_h3c_tunnel", lambda: 4567)
    monkeypatch.setattr(srv.subprocess, "Popen", lambda cmd, **kw: seen.append(cmd))
    srv._open_h3c_video("fps=1", "4")
    url = seen[0][seen[0].index("-i") + 1]
    assert url == "rtsp://bblp:%s@127.0.0.1:4567/streaming/live/1" % CODE


def test_tunnel_asks_for_the_cameras_own_address(srv, pki, monkeypatch):
    p = Printer(pki, "good", chain=False)
    monkeypatch.setattr(srv, "H3C_CAM_PORT", p.port)
    srv._h3c_cert = _der(pki, "good")
    port = srv._h3c_tunnel()
    here = b"rtsp://127.0.0.1:%d/streaming/live/1" % port
    login = b'\r\nAuthorization: Digest uri="' + here + b'"\r\n\r\n'
    with socket.create_connection(("127.0.0.1", port), 3) as c:
        c.sendall(b"DESCRIBE " + here + b" RTSP/1.0" + login)
        want = b"DESCRIBE rtsps://127.0.0.1:%d/streaming/live/1 RTSP/1.0" % p.port + login
        assert _wait(lambda: len(p.got) >= len(want))
    assert p.got == want  # the signed login line must stay as ffmpeg wrote it
    p.close()


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg not present")
def test_ffmpeg_does_not_follow_a_redirect_past_the_check(srv, monkeypatch):
    front, target = (socket.create_server(("127.0.0.1", 0)) for _ in range(2))
    target.settimeout(1.5)

    def redirect():
        c, _ = front.accept()
        with c:
            seq = 1
            while c.recv(4096):
                c.sendall(b"RTSP/1.0 301 Moved\r\nCSeq: %d\r\nLocation: rtsps://127.0.0.1:%d/1\r\n\r\n"
                          % (seq, target.getsockname()[1]))
                seq += 1
    threading.Thread(target=redirect, daemon=True).start()
    monkeypatch.setattr(srv, "_h3c_tunnel", lambda: front.getsockname()[1])
    v = srv._open_h3c_video("fps=1", "4")
    try:
        with pytest.raises(TimeoutError):
            target.accept()
    finally:
        v.kill()
        v.wait()
        v.stdout.close()
        front.close()
        target.close()


def test_bundled_ca_is_bambus_and_loads():
    ca = os.path.join(os.path.dirname(ADDON), "vendor", "bambu", "printer.cer")
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.load_verify_locations(ca)
    names = {dict(x[0] for x in c["subject"])["commonName"] for c in ctx.get_ca_certs()}
    assert {"BBL CA", "BBL CA2 RSA", "BBL CA2 ECC"} <= names
