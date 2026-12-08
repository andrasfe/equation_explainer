"""The phone link's core: mirrors macos/Tests/EECoreTests/RemoteTests.swift."""
import os
import stat

import pytest

from equation_explainer.remote import (HTTPError, HTTPRequest, HTTPResponse, Interface, RemoteAccess, allows,
                                       interfaces, is_local_interface)


def test_parses_requests_one_at_a_time_and_waits_for_the_body():
    raw = (b"POST /v1/cmd?x=1&y=a%20b HTTP/1.1\r\nHost: m\r\nAuthorization: Bearer abc\r\nContent-Length: 5\r\n\r\nhello"
           b"GET /v1/hello HTTP/1.1\r\nConnection: close\r\n\r\n")
    assert HTTPRequest.parse(raw[:40]) is None  # an incomplete head is not a request yet
    cut = raw.index(b"hello") + 2
    assert HTTPRequest.parse(raw[:cut]) is None  # nor is a request whose body has not all arrived
    a, n = HTTPRequest.parse(raw)
    assert (a.method, a.path, a.query, a.body, a.token, a.keep_alive) == ("POST", "/v1/cmd", {"x": "1", "y": "a b"}, b"hello", "abc", True)
    b, _ = HTTPRequest.parse(raw[n:])
    assert b.path == "/v1/hello" and not b.keep_alive and b.token is None
    cookie, _ = HTTPRequest.parse(b"GET /papers/p.pdf HTTP/1.1\r\nCookie: a=1; ee_t=tok\r\n\r\n")
    assert cookie.token == "tok"  # a paired browser sends its token as a cookie
    with pytest.raises(HTTPError):
        HTTPRequest.parse(b"garbage\r\n\r\n")
    with pytest.raises(HTTPError):
        HTTPRequest.parse(b"POST / HTTP/1.1\r\nContent-Length: 99999999999\r\n\r\n")
    with pytest.raises(HTTPError):
        HTTPRequest.parse(b"POST / HTTP/1.1\r\nTransfer-Encoding: chunked\r\n\r\n")
    with pytest.raises(HTTPError):
        HTTPRequest.parse(b"x" * (40 << 10))  # a head that never ends


def test_frames_chunks_and_events():
    assert HTTPResponse.chunk(b"hello world, 16b") == b"10\r\nhello world, 16b\r\n"
    assert HTTPResponse.event('{"a":1}') == b'f\r\ndata: {"a":1}\n\n\r\n'
    r = HTTPResponse.json({"ok": True}, keep_alive=False).decode()
    assert r.startswith("HTTP/1.1 200 OK\r\n") and "Connection: close" in r and r.endswith('\r\n\r\n{"ok":true}')


def test_only_the_same_local_network_may_connect():
    ifs = [Interface("wlp3s0", bytes([192, 168, 1, 20]), bytes([255, 255, 255, 0])),
           Interface("wlp3s0", bytes([0xfd, 0, 0, 0, 0, 0, 0, 1]) + bytes(7) + bytes([9]), b"\xff" * 8 + bytes(8)),
           Interface("lo", bytes([127, 0, 0, 1]), bytes([255, 0, 0, 0]))]
    assert allows("192.168.1.57", ifs)  # a phone on the same Wi-Fi
    assert allows("127.0.0.1", ifs) and allows("::1", ifs)  # this computer
    assert allows("::ffff:192.168.1.57", ifs)
    assert allows("fd00:0:0:1::42", ifs)  # an IPv6 address in the Wi-Fi's prefix
    assert allows("fe80::1c2:3%wlp3s0", ifs) and allows("fe80::1c2:3%enp1s0", ifs)  # link-local on Wi-Fi or Ethernet
    assert not allows("fe80::1c2:3%tun0", ifs)  # link-local on a VPN tunnel
    assert not allows("fe80::1c2:3", ifs)  # link-local, but on which link?
    assert not allows("192.168.2.57", ifs)  # another network
    assert not allows("100.101.102.103", ifs)  # a tailnet / VPN peer
    assert not allows("8.8.8.8", ifs) and not allows("2001:db8::1", ifs)  # the internet
    assert not allows("not-an-ip", ifs)
    assert all(is_local_interface(n) for n in ("enp1s0", "eth0", "wlp3s0", "wlan0", "lo"))
    assert not any(is_local_interface(n) for n in ("tun0", "wg0", "tailscale0", "docker0", "br-1a2b", "virbr0", "veth12", "wwan0"))


def test_this_computers_interfaces_are_read():
    ifs = interfaces()
    assert any(i.name == "lo" and i.address == bytes([127, 0, 0, 1]) and i.mask == bytes([255, 0, 0, 0]) for i in ifs)
    assert all(is_local_interface(i.name) and len(i.address) in (4, 16) for i in ifs)


def test_pairing_trades_a_one_time_code_for_a_token(tmp_path):
    file = tmp_path / "remote" / "devices.json"
    access = RemoteAccess(file)
    t0 = 1_700_000_000.0
    code = access.new_code(now=t0)
    assert len(code) == 6 and code.isdigit()
    assert access.pair("x", "iPhone", now=t0) is None
    token = access.pair(code, "iPhone", now=t0)
    assert token
    assert access.pair(code, "Another", now=t0) is None  # a code pairs one phone only
    assert access.device(token, now=t0).name == "iPhone"
    assert access.device("nope", now=t0) is None and access.device(None, now=t0) is None
    # only the hash is on disk, owner-only
    disk = file.read_text()
    assert token not in disk and RemoteAccess.hash(token) in disk
    assert stat.S_IMODE(os.stat(file).st_mode) == 0o600
    assert RemoteAccess(file).device(token, now=t0).name == "iPhone"  # pairings survive a restart
    # expiry and guessing
    c2 = access.new_code(now=t0)
    assert access.pair(c2, "late", now=t0 + RemoteAccess.CODE_LIFETIME + 1) is None
    c3 = access.new_code(now=t0)
    for _ in range(RemoteAccess.MAX_FAILURES):
        access.pair("111111" if c3 == "000000" else "000000", "g", now=t0)
    assert access.pair(c3, "g", now=t0) is None  # too many wrong guesses burn the code
    assert access.current_code(now=t0) != ""  # a new code is issued after that
    access.forget(access.devices[0].id)
    assert access.device(token, now=t0) is None  # a forgotten phone is locked out


def test_reads_the_macs_devices_file(tmp_path):
    # the same file format as the Mac's (ISO dates, sorted keys), so the two read each other's
    f = tmp_path / "devices.json"
    f.write_text('[{"id":"A","name":"iPhone","pairedAt":"2026-12-01T10:00:00Z","tokenHash":"%s"}]' % RemoteAccess.hash("t"))
    d = RemoteAccess(f).device("t", now=1_800_000_000.0)
    assert d and d.id == "A" and d.lastSeen is not None


# ------------------------------------------------------------------ the server, end to end over loopback TLS
import calendar
import json
import subprocess
import threading
import time
from pathlib import Path

from equation_explainer.remote_server import CommandError, RemoteProbe, RemoteServer

REPO = Path(__file__).resolve().parents[2]


class FakeHost:
    def __init__(self, papers: Path):
        self.papers = papers
        self.commands = []
        self.changes = 0
        self.current = "b1"

    def snapshot(self):
        return json.dumps({"type": "state", "seq": 1, "board": {"id": self.current}})

    def page_command(self, name, args):
        self.commands.append((name, args))
        if name == "send" and args.get("boardId") not in (None, self.current):
            raise CommandError("The Mac has moved to another board; the phone is following it.")
        return {"ok": True, "echo": name}

    def boards(self):
        return {"boards": [{"id": "b1", "title": "Grover", "updatedAt": 1, "confidential": False}], "current": self.current}

    def open_board(self, board_id):
        if board_id != "b1":
            raise CommandError("No such board.")
        return True

    def new_board(self):
        self.commands.append(("newBoard", {}))

    def paper_path(self, file):
        return self.papers / file if file.startswith("p_") and file.endswith(".pdf") and "/" not in file else None

    def changed(self):
        self.changes += 1


def wait(pred, seconds=5.0):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if pred():
            return True
        time.sleep(0.05)
    return False


@pytest.fixture
def server(tmp_path):
    papers = tmp_path / "papers"
    papers.mkdir()
    (papers / "p_abc.pdf").write_bytes(b"%PDF-1.4 test")
    host = FakeHost(papers)
    srv = RemoteServer(tmp_path / "data", REPO / "shared" / "web", host, bonjour=False)
    srv.start()
    assert srv.running and srv.port, srv.problem
    yield srv, host
    srv.stop()


def test_a_phone_pairs_watches_and_sends_commands(server):
    srv, host = server
    probe = RemoteProbe(srv.port, srv.fingerprint)
    status, hello = probe.request("GET", "v1/hello", auth=False)
    assert status == 200 and hello["app"] == "equation-explainer" and hello["version"] == 1
    p = probe.pair(srv.code)
    assert p == {"unauthorized": 401, "wrongCode": 403, "paired": 200, "hasToken": True, "pinned": True}
    assert [d.name for d in srv.devices] == ["self test"] and srv.code  # a new code is shown after pairing

    # the QR code's link: everything the app needs to find and trust this computer
    url = srv.pairing_url
    assert url.startswith("eeboard://pair?host=") and f"port={srv.port}" in url and f"fp={srv.fingerprint}" in url
    assert f"code={srv.code}" in url and "&name=" in url

    probe.open()
    assert wait(lambda: srv.clients == 1)
    srv.broadcast(json.dumps({"type": "patch", "seq": 2}))
    events = []
    assert wait(lambda: events.extend(probe.take()) or any(e.get("type") == "patch" for e in events))
    assert [e["type"] for e in events][:3] == ["hello", "state", "patch"]  # the whole state first, then patches

    assert probe.request("POST", "v1/cmd", {"name": "draft", "args": {"text": "hi"}}) == (200, {"ok": True, "echo": "draft"})
    assert probe.request("POST", "v1/cmd", {"name": "boards"})[1]["current"] == "b1"
    assert probe.request("POST", "v1/cmd", {"name": "openBoard", "args": {"id": "nope"}}) == (409, {"error": "No such board."})
    assert probe.request("POST", "v1/cmd", {"name": "send", "args": {"boardId": "elsewhere"}})[0] == 409
    assert probe.request("POST", "v1/cmd", {"args": {}})[0] == 400

    # papers and the phone page for a browser
    c = probe._connect()
    c.request("GET", "/papers/p_abc.pdf", headers={"Authorization": f"Bearer {probe.token}"})
    r = c.getresponse()
    assert r.status == 200 and r.getheader("Content-Type") == "application/pdf" and r.read() == b"%PDF-1.4 test"
    c.request("GET", "/papers/../../devices.json", headers={"Authorization": f"Bearer {probe.token}"})
    r = c.getresponse()
    assert r.status == 404 and r.read()
    c.request("GET", "/m")
    r = c.getresponse()
    assert r.status == 200 and b"<html" in r.read().lower()
    c.request("GET", "/js/../../../linux/equation_explainer/remote.py")
    r = c.getresponse()
    assert r.status == 404 and r.read()
    c.close()

    # a forgotten phone is locked out at once: its stream closes and its token stops working
    srv.forget(srv.devices[0].id)
    assert wait(lambda: srv.clients == 0)
    assert probe.request("POST", "v1/cmd", {"name": "boards"})[0] == 401
    probe.close()


def test_a_second_copy_takes_another_port_and_the_certificate_suits_ios(server, tmp_path):
    srv, host = server
    other = RemoteServer(tmp_path / "data2", REPO / "shared" / "web", host, bonjour=False)
    other.start()
    try:
        assert other.running and other.port and other.port != srv.port
    finally:
        other.stop()
    pem = tmp_path / "data" / "remote" / "tls.pem"
    text = subprocess.run(["openssl", "x509", "-in", str(pem), "-noout", "-text"], capture_output=True, text=True).stdout
    assert "TLS Web Server Authentication" in text and "DNS:localhost" in text and "IP Address:127.0.0.1" in text
    assert "CA:FALSE" in text
    end = subprocess.run(["openssl", "x509", "-in", str(pem), "-noout", "-enddate"], capture_output=True, text=True).stdout
    days = (calendar.timegm(time.strptime(end.strip().split("=", 1)[1], "%b %d %H:%M:%S %Y %Z")) - time.time()) / 86400  # GMT
    assert 800 < days <= 825
    key = tmp_path / "data" / "remote" / "tls.key"
    assert stat.S_IMODE(os.stat(key).st_mode) == 0o600 and stat.S_IMODE(os.stat(key.parent).st_mode) == 0o700
    # restarting keeps the identity (paired phones keep trusting it)
    fp = srv.fingerprint
    srv.stop()
    srv.start()
    assert srv.fingerprint == fp


def test_peers_off_the_local_network_are_refused():
    assert RemoteServer.allowed(("127.0.0.1", 5000))
    assert RemoteServer.allowed(("::1", 5000, 0, 0))
    assert not RemoteServer.allowed(("8.8.8.8", 5000))
    assert not RemoteServer.allowed(("fe80::1", 5000, 0, 0))  # link-local without a scope
