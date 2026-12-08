"""The phone link: the pieces of the link server that do not need the network stack, so they can be tested.
HTTP/1.1 request parsing and response framing, the "same local network only" rule, and pairing (one-time code -> token).

Mirrors macos/Sources/EECore/Remote.swift.
"""
from __future__ import annotations

import ctypes
import ctypes.util
import hashlib
import ipaddress
import json
import secrets
import socket
import threading
import uuid
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional
from urllib.parse import unquote

from .store import write_private


# ====================================================================== HTTP
class HTTPError(Exception):
    """A request that cannot be parsed (malformed) or is too large."""


@dataclass
class HTTPRequest:
    method: str
    path: str
    query: dict[str, str]
    headers: dict[str, str]  # names lowercased
    body: bytes

    @property
    def keep_alive(self) -> bool:
        return (self.headers.get("connection") or "").lower() != "close"

    def cookie(self, name: str) -> Optional[str]:
        """A cookie sent with the request."""
        for part in (self.headers.get("cookie") or "").split(";"):
            kv = [x.strip() for x in part.split("=", 1)]
            if len(kv) == 2 and kv[0] == name:
                return kv[1]
        return None

    @property
    def token(self) -> Optional[str]:
        """The bearer token, or the ee_t cookie a paired browser carries."""
        a = self.headers.get("authorization")
        if a and a.lower().startswith("bearer "):
            return a[7:].strip()
        return self.cookie("ee_t")

    @staticmethod
    def parse(buffer: bytes, max_header: int = 32 << 10, max_body: int = 32 << 20) -> Optional[tuple["HTTPRequest", int]]:
        """Parse one request from the front of buffer: the request and how many bytes it took, or None while incomplete."""
        end = buffer.find(b"\r\n\r\n")
        if end < 0:
            if len(buffer) > max_header:
                raise HTTPError("too large")
            return None
        try:
            head = buffer[:end].decode("utf-8")
        except UnicodeDecodeError as e:
            raise HTTPError("malformed") from e
        lines = head.split("\r\n")
        first = lines.pop(0).split(" ")
        if len(first) != 3 or not first[2].startswith("HTTP/1."):
            raise HTTPError("malformed")
        headers: dict[str, str] = {}
        for line in lines:
            if not line:
                continue
            if ":" not in line:
                raise HTTPError("malformed")
            k, v = line.split(":", 1)
            headers[k.strip().lower()] = v.strip()
        if "transfer-encoding" in headers:  # requests here are small: Content-Length only
            raise HTTPError("malformed")
        try:
            length = int(headers.get("content-length") or "0")
        except ValueError:
            length = -1
        if length < 0:
            raise HTTPError("malformed")
        if length > max_body:
            raise HTTPError("too large")
        start = end + 4
        if len(buffer) - start < length:
            return None
        target = first[1]
        path, query = target, {}
        if "?" in target:
            path, qs = target.split("?", 1)
            for pair in qs.split("&"):
                if not pair:
                    continue
                kv = [unquote(x) for x in pair.split("=", 1)]
                query[kv[0]] = kv[1] if len(kv) > 1 else ""
        return HTTPRequest(first[0], unquote(path), query, headers, bytes(buffer[start:start + length])), start + length


REASONS = {200: "OK", 204: "No Content", 302: "Found", 400: "Bad Request", 401: "Unauthorized", 403: "Forbidden",
           404: "Not Found", 405: "Method Not Allowed", 409: "Conflict", 413: "Payload Too Large", 429: "Too Many Requests",
           500: "Internal Server Error", 503: "Service Unavailable"}


class HTTPResponse:
    @staticmethod
    def head(status: int, headers: list[tuple[str, str]]) -> bytes:
        s = f"HTTP/1.1 {status} {REASONS.get(status, 'Status')}\r\n"
        for k, v in headers:
            s += f"{k}: {v}\r\n"
        return (s + "\r\n").encode("utf-8")

    @staticmethod
    def make(status: int, type: str, body: bytes, keep_alive: bool, extra: Optional[list[tuple[str, str]]] = None) -> bytes:  # noqa: A002
        h = [("Content-Type", type), ("Content-Length", str(len(body))), ("Cache-Control", "no-store"),
             ("Connection", "keep-alive" if keep_alive else "close"), ("X-Content-Type-Options", "nosniff")]
        h += extra or []
        return HTTPResponse.head(status, h) + body

    @staticmethod
    def json(obj, status: int = 200, keep_alive: bool = True, extra: Optional[list[tuple[str, str]]] = None) -> bytes:
        try:
            body = json.dumps(obj, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        except (TypeError, ValueError):
            body = b"{}"
        return HTTPResponse.make(status, "application/json; charset=utf-8", body, keep_alive, extra)

    @staticmethod
    def chunk(data: bytes) -> bytes:
        """One piece of a chunked body (the event stream)."""
        return f"{len(data):x}\r\n".encode("ascii") + data + b"\r\n"

    @staticmethod
    def event(json_text: str) -> bytes:
        """A server-sent event, as a chunk."""
        return HTTPResponse.chunk(("data: " + json_text.replace("\n", "\ndata: ") + "\n\n").encode("utf-8"))


# ====================================================================== same local network only
@dataclass(frozen=True)
class Interface:
    name: str
    address: bytes
    mask: bytes


# Wi-Fi and Ethernet are en*/eth*/wl* (enp1s0, eth0, wlp3s0, wlan0); loopback is lo. VPNs and tunnels (tun, wg, tailscale,
# ppp), containers and VMs (docker, br-, virbr, veth), and mobile broadband (ww*) are not.
LOCAL_PREFIXES = ("en", "eth", "wl", "lo")


def is_local_interface(name: str) -> bool:
    return name.startswith(LOCAL_PREFIXES)


class _Sockaddr(ctypes.Structure):
    _fields_ = [("sa_family", ctypes.c_ushort), ("sa_data", ctypes.c_ubyte * 14)]


class _Ifaddrs(ctypes.Structure):
    pass


_Ifaddrs._fields_ = [("ifa_next", ctypes.POINTER(_Ifaddrs)), ("ifa_name", ctypes.c_char_p), ("ifa_flags", ctypes.c_uint),
                     ("ifa_addr", ctypes.POINTER(_Sockaddr)), ("ifa_netmask", ctypes.POINTER(_Sockaddr)),
                     ("ifa_ifu", ctypes.c_void_p), ("ifa_data", ctypes.c_void_p)]
IFF_UP = 0x1


def _sockaddr_bytes(p) -> Optional[bytes]:
    if not p:
        return None
    family = p.contents.sa_family
    raw = ctypes.string_at(ctypes.addressof(p.contents), 28)
    if family == socket.AF_INET:
        return raw[4:8]
    if family == socket.AF_INET6:
        return raw[8:24]
    return None


def interfaces() -> list[Interface]:
    """This computer's addresses on its local interfaces, with their netmasks."""
    out: list[Interface] = []
    try:
        libc = ctypes.CDLL(ctypes.util.find_library("c") or "libc.so.6", use_errno=True)
    except OSError:
        return out
    head = ctypes.POINTER(_Ifaddrs)()
    if libc.getifaddrs(ctypes.byref(head)) != 0:
        return out
    try:
        p = head
        while p:
            i = p.contents
            name = (i.ifa_name or b"").decode("utf-8", "replace")
            if i.ifa_flags & IFF_UP and is_local_interface(name):
                a, m = _sockaddr_bytes(i.ifa_addr), _sockaddr_bytes(i.ifa_netmask)
                if a and m and len(a) == len(m):
                    out.append(Interface(name, a, m))
            p = i.ifa_next
    finally:
        libc.freeifaddrs(head)
    return out


def allows_address(raw: bytes, scope: Optional[str], ifs: list[Interface]) -> bool:
    """May a peer at this address connect? scope is the interface of an IPv6 link-local address (fe80::...%wlp3s0)."""
    a = bytes(raw)
    if len(a) == 16 and a[:10] == bytes(10) and a[10:12] == b"\xff\xff":  # ::ffff:v4
        a = a[12:]
    if len(a) == 4 and a[0] == 127:
        return True
    if len(a) == 16 and a == bytes(15) + b"\x01":
        return True
    if len(a) == 16 and a[0] == 0xFE and a[1] & 0xC0 == 0x80:  # link-local: on that link
        return is_local_interface(scope) if scope else False
    for i in ifs:
        if len(i.address) != len(a) or i.name.startswith("lo"):
            continue
        if all((x & m) == (y & m) for x, y, m in zip(a, i.address, i.mask)):
            return True
    return False


def allows(host: str, ifs: list[Interface]) -> bool:
    """The same, for an address written out ("192.168.1.7", "fe80::1%wlp3s0")."""
    addr, _, scope = host.partition("%")
    try:
        ip = ipaddress.ip_address(addr)
    except ValueError:
        return False
    return allows_address(ip.packed, scope or None, ifs)


# ====================================================================== pairing
def _iso(d: datetime) -> str:
    return d.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_iso(s: Optional[str]) -> Optional[datetime]:
    if not s:
        return None
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None


@dataclass
class Device:
    id: str
    name: str
    tokenHash: str  # noqa: N815 - the same keys as the Mac's devices.json
    pairedAt: datetime  # noqa: N815
    lastSeen: Optional[datetime] = None  # noqa: N815

    def to_json(self) -> dict:
        d = asdict(self)
        d["pairedAt"] = _iso(self.pairedAt)
        if self.lastSeen:
            d["lastSeen"] = _iso(self.lastSeen)
        else:
            d.pop("lastSeen")
        return d


class RemoteAccess:
    """Paired phones and the one-time code that pairs a new one. Only token hashes are kept on disk (owner-only)."""

    CODE_LIFETIME = 10 * 60
    MAX_FAILURES = 5

    def __init__(self, file: Path) -> None:
        self.file = Path(file)
        self.devices: list[Device] = []
        self.code: Optional[str] = None
        self._code_expires = 0.0
        self._failures = 0
        self._lock = threading.RLock()
        try:
            for d in json.loads(self.file.read_text(encoding="utf-8")):
                paired = _parse_iso(d.get("pairedAt"))
                if isinstance(d.get("id"), str) and isinstance(d.get("tokenHash"), str) and paired:
                    self.devices.append(Device(d["id"], str(d.get("name") or "Phone"), d["tokenHash"], paired, _parse_iso(d.get("lastSeen"))))
        except (OSError, ValueError, TypeError, AttributeError):
            pass

    @staticmethod
    def hash(token: str) -> str:
        return hashlib.sha256(token.encode("utf-8")).hexdigest()

    def new_code(self, now: Optional[float] = None) -> str:
        """A fresh 6-digit code, valid for 10 minutes or until it pairs a phone (or is guessed wrong 5 times)."""
        now = datetime.now().timestamp() if now is None else now
        with self._lock:
            self.code = f"{secrets.randbelow(1_000_000):06d}"
            self._code_expires = now + self.CODE_LIFETIME
            self._failures = 0
            return self.code

    def current_code(self, now: Optional[float] = None) -> str:
        """The current code, renewed when it has expired or been used."""
        now = datetime.now().timestamp() if now is None else now
        with self._lock:
            if self.code and now < self._code_expires:
                return self.code
            return self.new_code(now)

    def pair(self, code: str, device: str, now: Optional[float] = None) -> Optional[str]:
        """Trade the code for a token (returned once, never stored); None when the code is wrong or spent."""
        now = datetime.now().timestamp() if now is None else now
        with self._lock:
            if not self.code or now >= self._code_expires:
                return None
            if not secrets.compare_digest(self.hash(str(code).strip()), self.hash(self.code)):
                self._failures += 1
                if self._failures >= self.MAX_FAILURES:  # a guessing phone burns the code
                    self.code = None
                return None
            self.code = None
            token = secrets.token_hex(32)
            clean = str(device).strip()[:60]
            self.devices.append(Device(str(uuid.uuid4()).upper(), clean or "Phone", self.hash(token),
                                       datetime.fromtimestamp(now, timezone.utc)))
            self._save()
            return token

    def device(self, token: Optional[str], now: Optional[float] = None) -> Optional[Device]:
        """The paired device a token belongs to (and note that it was seen)."""
        if not token:
            return None
        now = datetime.now().timestamp() if now is None else now
        h = self.hash(token)
        with self._lock:
            for d in self.devices:
                if secrets.compare_digest(d.tokenHash, h):
                    if d.lastSeen is None or now - d.lastSeen.timestamp() > 60:
                        d.lastSeen = datetime.fromtimestamp(now, timezone.utc)
                        self._save()
                    return d
        return None

    def forget(self, device_id: str) -> None:
        with self._lock:
            self.devices = [d for d in self.devices if d.id != device_id]
            self._save()

    def forget_all(self) -> None:
        with self._lock:
            self.devices = []
            self._save()

    def _save(self) -> None:
        data = json.dumps([d.to_json() for d in self.devices], indent=2, sort_keys=True).encode("utf-8")
        try:
            self.file.parent.mkdir(parents=True, exist_ok=True)
            write_private(data, self.file)
        except OSError:
            pass
