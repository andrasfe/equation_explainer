"""The phone link server: an HTTPS server on the local network that mirrors the board to paired phones and takes their input.

Mirrors macos/Sources/EquationExplainer/RemoteServer.swift (and RemoteProbe.swift), with the parts that are the
Mac's own done the Linux way: the TLS identity is a PEM key and certificate made with openssl, the listener is a plain
socket with Python's ssl, and Bonjour is published through Avahi on the system D-Bus.

Off until turned on (Board > Phone Link...). Only devices on the same local network as this computer's Wi-Fi/Ethernet get
a connection at all; everything but the hello and the pairing needs a paired phone's token.
  GET  /v1/hello                -> who this is (no secrets)
  POST /v1/pair {code, device}  -> {token}; also sets the ee_t cookie for a browser
  GET  /v1/events               -> server-sent events: the board's state, then patches as it changes
  POST /v1/cmd {name, args}     -> run a phone command here (the page does the work: model calls stay here)
  GET  /papers/<file>           -> a paper's PDF
  GET  /m, /js/..., /css/...    -> the phone page itself, for a browser

This module has no GTK in it: the app hands it a host (RemoteHost) that reaches the page and the boards.
"""
from __future__ import annotations

import errno
import hashlib
import http.client
import json
import os
import queue
import select
import socket
import ssl
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Optional, Protocol
from urllib.parse import quote, urlencode

from .remote import HTTPError, HTTPRequest, HTTPResponse, RemoteAccess, allows, interfaces

SERVICE = "_eeboard._tcp"
PREFERRED_PORT = 51791
MIME = {"html": "text/html; charset=utf-8", "js": "text/javascript; charset=utf-8", "css": "text/css; charset=utf-8",
        "png": "image/png", "svg": "image/svg+xml", "woff2": "font/woff2", "woff": "font/woff", "ttf": "font/ttf",
        "json": "application/json", "mjs": "text/javascript; charset=utf-8", "pdf": "application/pdf",
        "txt": "text/plain; charset=utf-8"}


def log(msg: str) -> None:
    sys.stderr.write(f"[phone link] {msg}\n")
    sys.stderr.flush()


class CommandError(Exception):
    """A phone command the host refused (the reply is 409 with this message)."""


class RemoteHost(Protocol):
    """What the server needs from the app. Every method may be called from any thread."""

    def snapshot(self) -> Optional[str]: ...                      # EE.remote.snapshot(): the board's whole state (JSON)
    def page_command(self, name: str, args: dict) -> dict: ...    # EE.remote.handle(...); raises CommandError
    def boards(self) -> dict: ...                                 # {"boards": [...], "current": id}
    def open_board(self, board_id: str) -> bool: ...              # True once the board is open; raises CommandError
    def new_board(self) -> None: ...
    def paper_path(self, file: str) -> Optional[Path]: ...
    def changed(self) -> None: ...                                # clients, devices, code or state changed (for the window and the page)


# ====================================================================== the TLS identity
class RemoteIdentity:
    """This computer's TLS identity for the phone link: a self-signed certificate made with the system's openssl and kept
    owner-only next to the boards' app data. Phones pin its SHA-256 fingerprint when they pair (it is in the QR code).
    iOS refuses a server certificate outright, even after "visit this website", unless it names the server in
    subjectAltName, is marked for TLS servers and lasts at most 825 days, so it has all three and is remade a month
    before it runs out (phones then pair again)."""

    def __init__(self, cert: Path, key: Path, fingerprint: str) -> None:
        self.cert, self.key, self.fingerprint = cert, key, fingerprint

    @staticmethod
    def load(directory: Path, names: list[str], ips: list[str]) -> "RemoteIdentity":
        directory.mkdir(parents=True, exist_ok=True)
        os.chmod(directory, 0o700)
        cert, key = directory / "tls.pem", directory / "tls.key"
        fresh = cert.exists() and key.exists() and _openssl(["x509", "-checkend", "2592000", "-noout", "-in", str(cert)], check=False) == 0
        if not fresh:
            RemoteIdentity._make(cert, key, names, ips)
        der = ssl.PEM_cert_to_DER_cert(cert.read_text(encoding="ascii"))
        return RemoteIdentity(cert, key, hashlib.sha256(der).hexdigest())

    @staticmethod
    def _make(cert: Path, key: Path, names: list[str], ips: list[str]) -> None:
        tmp = key.with_name("tls.key.new")
        alt = [f"DNS:{n}" for n in ["localhost"] + names] + [f"IP:{a}" for a in ["127.0.0.1"] + ips]
        old = os.umask(0o077)  # the key is owner-only from the moment it exists
        try:
            _openssl(["req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", str(tmp), "-out", str(cert) + ".new",
                      "-days", "825", "-subj", "/CN=Equation Explainer phone link",
                      "-addext", "subjectAltName=" + ",".join(alt),
                      "-addext", "extendedKeyUsage=serverAuth",
                      "-addext", "keyUsage=critical,digitalSignature,keyEncipherment",
                      "-addext", "basicConstraints=critical,CA:FALSE"])
        finally:
            os.umask(old)
        os.chmod(tmp, 0o600)
        os.replace(tmp, key)
        os.replace(str(cert) + ".new", cert)


def _openssl(args: list[str], check: bool = True) -> int:
    try:
        p = subprocess.run(["openssl", *args], stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=60)
    except (OSError, subprocess.TimeoutExpired) as e:
        if check:
            raise RuntimeError(f"openssl is needed for the phone link's certificate: {e}") from e
        return 1
    if check and p.returncode != 0:
        raise RuntimeError(f"openssl {args[0]} failed: {p.stderr.decode('utf-8', 'replace')[:300]}")
    return p.returncode


# ====================================================================== Bonjour (Avahi)
class AvahiService:
    """Publishes _eeboard._tcp through the Avahi daemon on the system bus, so the phone app finds this computer by name."""

    def __init__(self) -> None:
        self._group: Optional[str] = None
        self._bus = None

    def _proxy_call(self, path: str, iface: str, method: str, args, reply: Optional[str] = None):
        from gi.repository import Gio, GLib  # noqa: PLC0415 - only when the link is on
        if self._bus is None:
            self._bus = Gio.bus_get_sync(Gio.BusType.SYSTEM, None)
        return self._bus.call_sync("org.freedesktop.Avahi", path, iface, method, args,
                                   GLib.VariantType.new(reply) if reply else None, Gio.DBusCallFlags.NONE, 3000, None)

    def host_name(self) -> Optional[str]:
        try:
            return self._proxy_call("/", "org.freedesktop.Avahi.Server", "GetHostNameFqdn", None, "(s)").unpack()[0]
        except Exception:  # noqa: BLE001 - no Avahi: no Bonjour
            return None

    def publish(self, name: str, port: int) -> Optional[str]:
        """Publish the service; returns a problem, or None."""
        from gi.repository import GLib  # noqa: PLC0415
        self.withdraw()
        for attempt in range(4):
            label = name if attempt == 0 else f"{name} ({attempt + 1})"  # the name is taken (another copy): number it
            try:
                group = self._proxy_call("/", "org.freedesktop.Avahi.Server", "EntryGroupNew", None, "(o)").unpack()[0]
                self._group = group
                self._proxy_call(group, "org.freedesktop.Avahi.EntryGroup", "AddService",
                                 GLib.Variant("(iiussssqaay)", (-1, -1, 0, label[:63], SERVICE, "", "", port, [])))
                self._proxy_call(group, "org.freedesktop.Avahi.EntryGroup", "Commit", None)
                return None
            except Exception as e:  # noqa: BLE001
                self.withdraw()
                if "Collision" in str(e) and attempt < 3:
                    continue
                return f"Not announced on the network (Avahi): {getattr(e, 'message', e)}"
        return None

    def withdraw(self) -> None:
        if not self._group:
            return
        try:
            self._proxy_call(self._group, "org.freedesktop.Avahi.EntryGroup", "Free", None)
        except Exception:  # noqa: BLE001
            pass
        self._group = None


def computer_name() -> str:
    """The name people know this computer by: the pretty host name if one is set, else the host name."""
    try:
        for line in Path("/etc/machine-info").read_text(encoding="utf-8").splitlines():
            if line.startswith("PRETTY_HOSTNAME="):
                v = line.split("=", 1)[1].strip().strip('"').strip("'")
                if v:
                    return v
    except OSError:
        pass
    return socket.gethostname().split(".")[0] or "Linux"


# ====================================================================== the server
class RemoteServer:
    """The phone link. start()/stop() from any thread; the state the window shows is read off the properties."""

    def __init__(self, data_dir: Path, web_root: Path, host: Optional[RemoteHost] = None, bonjour: bool = True) -> None:
        self.data_dir = Path(data_dir)
        self.web_root = Path(web_root).resolve()
        self.host = host
        self.access = RemoteAccess(self.data_dir / "remote" / "devices.json")
        self.bonjour = bonjour
        self.running = False
        self.port: Optional[int] = None
        self.problem: Optional[str] = None
        self.fingerprint = ""
        self.code = ""
        self.computer_name = computer_name()
        self._local_host_name: Optional[str] = None
        self._lock = threading.RLock()
        self._sock: Optional[socket.socket] = None
        self._ctx: Optional[ssl.SSLContext] = None
        self._streams: dict[int, "_Connection"] = {}
        self._conns: dict[int, "_Connection"] = {}
        self._stop = threading.Event()
        self._avahi = AvahiService() if bonjour else None

    # ---- what the Phone Link window shows
    @property
    def clients(self) -> int:
        with self._lock:
            return len(self._streams)

    @property
    def devices(self):
        return list(self.access.devices)

    @property
    def local_host_name(self) -> str:
        """This computer's Bonjour host name (name.local), which a phone resolves on the local network whatever the IP is."""
        if self._local_host_name is None:
            n = (self._avahi.host_name() if self._avahi else None) or socket.gethostname()
            if not n.endswith(".local"):
                n = n.split(".")[0] + ".local"
            self._local_host_name = n
        return self._local_host_name

    @property
    def addresses(self) -> list[str]:
        """The IPv4 addresses on Wi-Fi/Ethernet."""
        return [".".join(str(b) for b in i.address) for i in interfaces() if len(i.address) == 4 and not i.name.startswith("lo")]

    @property
    def pairing_url(self) -> Optional[str]:
        """The link the phone's camera opens: the app pairs with this computer, pinning its certificate."""
        if not self.running or not self.port:
            return None
        q = [("host", self.local_host_name), ("ip", ",".join(self.addresses)), ("port", str(self.port)),
             ("fp", self.fingerprint), ("code", self.code), ("name", self.computer_name)]
        return "eeboard://pair?" + urlencode(q, quote_via=quote, safe=",")

    def refresh_code(self) -> str:
        self.code = self.access.current_code()
        return self.code

    def new_code(self) -> str:
        self.code = self.access.new_code()
        self._changed()
        return self.code

    def forget(self, device_id: str) -> None:
        self.access.forget(device_id)
        with self._lock:
            locked_out = [c for c in self._conns.values() if c.device_id == device_id]
        for c in locked_out:  # locked out at once
            c.close()
        self._changed()

    # ---- lifecycle
    def start(self) -> None:
        with self._lock:
            if self._sock is not None:
                return
            self.problem = None
            self._stop.clear()
            try:
                ident = RemoteIdentity.load(self.data_dir / "remote", [self.local_host_name], self.addresses)
                self.fingerprint = ident.fingerprint
                ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
                ctx.minimum_version = ssl.TLSVersion.TLSv1_2
                ctx.load_cert_chain(str(ident.cert), str(ident.key))
                self._ctx = ctx
                self._sock = self._listen()
                self.port = self._sock.getsockname()[1]
                self.running = True
                self.refresh_code()
            except Exception as e:  # noqa: BLE001
                self.problem = str(e) or e.__class__.__name__
                log(f"failed to start: {self.problem}")
                self._sock = None
                self._changed()
                return
        threading.Thread(target=self._accept_loop, name="phone-link", daemon=True).start()
        threading.Thread(target=self._heartbeat, name="phone-link-ping", daemon=True).start()
        if self._avahi:
            problem = self._avahi.publish(self.computer_name, self.port)
            if problem:
                log(problem)
        if os.environ.get("EE_REMOTE") == "1":
            log(f"listening on {self.port}, code {self.code}, fingerprint {self.fingerprint}")
        self._changed()

    def _listen(self) -> socket.socket:
        for port in (PREFERRED_PORT, 0):  # the usual port is taken (another copy of the app): any port will do
            try:
                if socket.has_dualstack_ipv6():
                    return socket.create_server(("::", port), family=socket.AF_INET6, dualstack_ipv6=True, backlog=16)
                return socket.create_server(("0.0.0.0", port), backlog=16)
            except OSError as e:
                if e.errno != errno.EADDRINUSE or port == 0:
                    raise
        raise OSError("no port")

    def stop(self) -> None:
        with self._lock:
            sock, self._sock = self._sock, None
            conns = list(self._conns.values())
            self._stop.set()
            self.running = False
            self.port = None
        if self._avahi:
            self._avahi.withdraw()
        if sock:
            try:
                sock.close()
            except OSError:
                pass
        for c in conns:
            c.close()
        self._changed()

    def _changed(self) -> None:
        if self.host:
            try:
                self.host.changed()
            except Exception:  # noqa: BLE001
                pass

    def _accept_loop(self) -> None:
        sock = self._sock
        while sock is not None and not self._stop.is_set():
            try:
                r, _, _ = select.select([sock], [], [], 0.5)
                if not r:
                    continue
                conn, addr = sock.accept()
            except (OSError, ValueError):
                break
            # same local network only: refuse before a single byte (or the TLS handshake) is exchanged
            if not self.allowed(addr):
                log(f"refused {addr[0]} (not on this local network)")
                conn.close()
                continue
            c = _Connection(self, conn)
            with self._lock:
                self._conns[id(c)] = c
            threading.Thread(target=c.run, name="phone-link-conn", daemon=True).start()

    @staticmethod
    def allowed(addr) -> bool:
        host = addr[0]
        scope = None
        if len(addr) >= 4 and addr[3]:  # an IPv6 peer with a scope: the interface it came in on
            try:
                scope = socket.if_indextoname(addr[3])
            except OSError:
                scope = None
        if scope and "%" not in host:
            host = f"{host}%{scope}"
        return allows(host, interfaces())

    def _closed(self, c: "_Connection") -> None:
        with self._lock:
            self._conns.pop(id(c), None)
            was = self._streams.pop(id(c), None)
        if was is not None:
            self._changed()

    def _heartbeat(self) -> None:
        while not self._stop.wait(15):
            with self._lock:
                streams = list(self._streams.values())
            for c in streams:
                c.send(HTTPResponse.chunk(b": ping\n\n"))

    def broadcast(self, json_text: str) -> None:
        """The page's state or a patch, to every phone watching."""
        with self._lock:
            streams = list(self._streams.values())
        if not streams:
            return
        data = HTTPResponse.event(json_text)
        for c in streams:
            c.send(data)

    # ---- routes
    def route(self, req: HTTPRequest, c: "_Connection") -> None:  # noqa: C901 - one switch, like the Swift version
        keep = req.keep_alive

        def reply(data: bytes) -> None:
            c.send(data, close=not keep)

        def fail(status: int, msg: str) -> None:
            reply(HTTPResponse.json({"error": msg}, status=status, keep_alive=keep))

        m, p = req.method, req.path
        if (m, p) == ("GET", "/v1/hello"):
            return reply(HTTPResponse.json({"app": "equation-explainer", "name": self.computer_name, "version": 1}, keep_alive=keep))
        if (m, p) == ("POST", "/v1/pair"):
            body = _json_obj(req.body)
            token = self.access.pair(str(body.get("code") or ""), str(body.get("device") or "Phone"))
            if not token:
                return fail(403, "That code is wrong or has expired. Open Board > Phone Link... on the computer for the current one.")
            self.code = self.access.current_code()  # the used code is gone: show the next
            self._changed()
            return reply(HTTPResponse.json({"token": token, "name": self.computer_name}, keep_alive=keep,
                                           extra=[("Set-Cookie", f"ee_t={token}; Path=/; Secure; HttpOnly; SameSite=Strict; Max-Age=31536000")]))
        if (m, p) == ("GET", "/"):
            return reply(HTTPResponse.make(302, "text/plain", b"", keep, [("Location", "/m")]))
        if m == "GET" and p in ("/m", "/mobile.html"):
            return self._static("mobile.html", reply, fail)
        if m == "GET" and p.startswith(("/js/", "/css/", "/vendor/", "/fonts/", "/img/")):
            return self._static(p[1:], reply, fail)

        # everything else: a paired phone only
        device = self.access.device(req.token)
        if device is None:
            return fail(401, "Not paired with this computer.")
        c.device_id = device.id
        if self.host is None:
            return fail(503, "The app is shutting down.")

        if (m, p) == ("GET", "/v1/events"):
            c.send(HTTPResponse.head(200, [("Content-Type", "text/event-stream"), ("Cache-Control", "no-store"),
                                           ("Transfer-Encoding", "chunked"), ("Connection", "keep-alive"), ("X-Accel-Buffering", "no")]))
            c.send(HTTPResponse.event(json.dumps({"type": "hello", "name": self.computer_name})))
            with self._lock:
                self._streams[id(c)] = c  # patches from now on...
            c.streaming = True
            self._changed()
            try:
                state = self.host.snapshot()
            except Exception as e:  # noqa: BLE001
                log(f"snapshot failed: {e}")
                state = None
            if state:
                c.send(HTTPResponse.event(state))  # ...after the whole state (a patch before it is simply newer or ignored)
            return None
        if (m, p) == ("POST", "/v1/cmd"):
            cmd = _json_obj(req.body)
            name = cmd.get("name")
            if not isinstance(name, str):
                return fail(400, "Malformed command.")
            args = cmd.get("args") if isinstance(cmd.get("args"), dict) else {}
            try:
                result = self._command(name, args)
            except Exception as e:  # noqa: BLE001
                return fail(409, str(e) or e.__class__.__name__)
            return reply(HTTPResponse.json(result if result is not None else {"ok": True}, keep_alive=keep))
        if m == "GET" and p.startswith("/papers/"):
            f = self.host.paper_path(p[len("/papers/"):])
            try:
                data = f.read_bytes() if f else None
            except OSError:
                data = None
            if data is None:
                return fail(404, "No such paper.")
            return reply(HTTPResponse.make(200, "application/pdf", data, keep))
        return fail(404, "Not found.")

    def _static(self, rel: str, reply, fail) -> None:
        f = (self.web_root / rel).resolve()
        if not str(f).startswith(str(self.web_root) + os.sep):
            return fail(404, "Not found.")
        try:
            data = f.read_bytes()
        except OSError:
            return fail(404, "Not found.")
        reply(HTTPResponse.make(200, MIME.get(f.suffix.lstrip(".").lower(), "application/octet-stream"), data, True))

    def _command(self, name: str, args: dict) -> Optional[dict]:
        """A phone command: the board list and switching boards are the app's; the rest is the page's (EE.remote.handle)."""
        if name == "boards":
            return self.host.boards()
        if name == "openBoard":
            return {"ok": self.host.open_board(str(args.get("id") or ""))}
        if name == "newBoard":
            self.host.new_board()
            return {"ok": True}
        return self.host.page_command(name, args)


def _json_obj(data: bytes) -> dict:
    try:
        v = json.loads(data or b"{}")
    except ValueError:
        return {}
    return v if isinstance(v, dict) else {}


class _Connection:
    """One TCP/TLS connection: reads HTTP/1.1 requests one at a time (keep-alive), or stays open as an event stream.
    Every TLS read and write happens on this connection's own thread (an SSL socket is not safe to use from two)."""

    def __init__(self, server: RemoteServer, sock: socket.socket) -> None:
        self.server = server
        self.raw = sock
        self.sock: Optional[ssl.SSLSocket] = None
        self.device_id: Optional[str] = None
        self.streaming = False
        self._out: "queue.Queue[tuple[bytes, bool]]" = queue.Queue()
        self._done = threading.Event()

    def send(self, data: bytes, close: bool = False) -> None:
        if not self._done.is_set():
            self._out.put((data, close))

    def close(self) -> None:
        if self._done.is_set():
            return
        self._done.set()
        self._out.put((b"", True))  # wake the thread

    def run(self) -> None:
        try:
            self.raw.settimeout(10)
            self.sock = self.server._ctx.wrap_socket(self.raw, server_side=True)  # noqa: SLF001
            self.sock.settimeout(None)
            self.sock.setblocking(False)
            self._loop()
        except (OSError, ssl.SSLError, ValueError):
            pass
        finally:
            self._done.set()
            for s in (self.sock, self.raw):
                try:
                    if s:
                        s.close()
                except OSError:
                    pass
            self.server._closed(self)  # noqa: SLF001

    def _flush(self) -> bool:
        """Write what is queued; False when the connection is to close."""
        while True:
            try:
                data, close = self._out.get_nowait()
            except queue.Empty:
                return True
            if data:
                self._write(data)
            if close:
                return False

    def _write(self, data: bytes) -> None:
        view = memoryview(data)
        deadline = time.monotonic() + 30
        while view:
            try:
                n = self.sock.send(view)
                view = view[n:]
            except (ssl.SSLWantWriteError, ssl.SSLWantReadError, BlockingIOError):
                if time.monotonic() > deadline:
                    raise OSError("the phone stopped reading")
                select.select([], [self.sock], [], 1)

    def _read(self) -> Optional[bytes]:
        """What has arrived (b"" when nothing yet), or None when the peer has gone."""
        try:
            data = self.sock.recv(65536)
            return data if data else None
        except (ssl.SSLWantReadError, ssl.SSLWantWriteError, BlockingIOError):
            return b""

    def _loop(self) -> None:
        buf = b""
        idle_since = time.monotonic()
        while not self._done.is_set():
            if not self._flush():
                return
            if self.streaming:  # an event stream: only send, but notice when the phone hangs up
                r, _, _ = select.select([self.sock], [], [], 0.2)
                if r and self._read() is None:
                    return
                try:
                    data, close = self._out.get(timeout=0.3)
                except queue.Empty:
                    continue
                if data:
                    self._write(data)
                if close:
                    return
                continue
            pending = self.sock.pending() if self.sock else 0
            if not pending:
                r, _, _ = select.select([self.sock], [], [], 0.25)
                if not r:
                    if not self._out.empty():
                        continue
                    if time.monotonic() - idle_since > 120:  # an idle keep-alive connection
                        return
                    continue
            data = self._read()
            if data is None:
                return
            buf += data
            while True:
                try:
                    parsed = HTTPRequest.parse(buf)
                except HTTPError:
                    self._write(HTTPResponse.json({"error": "Bad request."}, status=400, keep_alive=False))
                    return
                if parsed is None:
                    break
                req, n = parsed
                buf = buf[n:]
                idle_since = time.monotonic()
                try:
                    self.server.route(req, self)
                except Exception as e:  # noqa: BLE001
                    log(f"{req.method} {req.path} failed: {e}")
                    self.send(HTTPResponse.json({"error": "Internal error."}, status=500, keep_alive=False), close=True)
                if not self._flush():
                    return
                if self.streaming:
                    break


# ====================================================================== a stand-in phone (self test and tests)
class RemoteProbe:
    """Pairs over loopback, pinning the link's certificate as the iOS app does, keeps the event stream open and collects
    what arrives, and sends commands. Mirrors macos/Sources/EquationExplainer/RemoteProbe.swift."""

    def __init__(self, port: int, fingerprint: str, host: str = "127.0.0.1") -> None:
        self.host, self.port, self.fingerprint = host, port, fingerprint
        self.token = ""
        self.pinned_ok = False
        self._events: list[dict] = []
        self._lock = threading.Lock()
        self._stream: Optional[http.client.HTTPSConnection] = None
        self._ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        self._ctx.check_hostname = False
        self._ctx.verify_mode = ssl.CERT_NONE  # trust is the pinned fingerprint, checked before anything is sent

    def _connect(self, timeout: float = 30) -> http.client.HTTPSConnection:
        c = http.client.HTTPSConnection(self.host, self.port, context=self._ctx, timeout=timeout)
        c.connect()
        fp = hashlib.sha256(c.sock.getpeercert(binary_form=True)).hexdigest()
        if fp != self.fingerprint:
            c.close()
            raise ssl.SSLError("the link presented another certificate")
        self.pinned_ok = True
        return c

    def request(self, method: str, path: str, body: Optional[dict] = None, auth: bool = True) -> tuple[int, dict]:
        c = self._connect()
        try:
            headers = {"Content-Type": "application/json"} if body is not None else {}
            if auth and self.token:
                headers["Authorization"] = f"Bearer {self.token}"
            c.request(method, "/" + path.lstrip("/"), body=json.dumps(body).encode() if body is not None else None, headers=headers)
            r = c.getresponse()
            data = r.read()
            try:
                obj = json.loads(data or b"{}")
            except ValueError:
                obj = {}
            return r.status, obj if isinstance(obj, dict) else {}
        finally:
            c.close()

    def pair(self, code: str) -> dict:
        unauth, _ = self.request("POST", "v1/cmd", {"name": "snapshot"}, auth=False)
        wrong, _ = self.request("POST", "v1/pair", {"code": "111111" if code == "000000" else "000000", "device": "self test"})
        status, obj = self.request("POST", "v1/pair", {"code": code, "device": "self test"})
        self.token = str(obj.get("token") or "")
        return {"unauthorized": unauth, "wrongCode": wrong, "paired": status, "hasToken": bool(self.token), "pinned": self.pinned_ok}

    def open(self) -> None:
        c = self._connect(timeout=600)
        c.request("GET", "/v1/events", headers={"Authorization": f"Bearer {self.token}"})
        r = c.getresponse()
        self._stream = c
        threading.Thread(target=self._read_events, args=(r,), daemon=True).start()

    def _read_events(self, r: http.client.HTTPResponse) -> None:
        buf = ""
        try:
            while True:
                data = r.read1(65536)
                if not data:
                    return
                buf += data.decode("utf-8", "replace")
                while "\n\n" in buf:
                    block, buf = buf.split("\n\n", 1)
                    text = "\n".join(line[6:] for line in block.split("\n") if line.startswith("data: "))
                    try:
                        obj = json.loads(text)
                    except ValueError:
                        continue
                    if isinstance(obj, dict):
                        with self._lock:
                            self._events.append(obj)
        except (OSError, ValueError, http.client.HTTPException):
            return

    def take(self) -> list[dict]:
        with self._lock:
            out, self._events = self._events, []
        return out

    def close(self) -> None:
        if self._stream:
            try:
                self._stream.sock and self._stream.sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            self._stream.close()
            self._stream = None
