"""Отвечает в домашней сети на имя вроде steamdeck.local (в SteamOS avahi имя не публикует)."""
import json
import os
import re
import socket
import struct
import subprocess
import threading
import time

GROUP, PORT = "224.0.0.251", 5353
A, NSEC, AAAA, ANY = 1, 47, 28, 255


def host_name():
    name = re.sub(r"[^a-z0-9-]", "", os.uname().nodename.split(".")[0].lower()).strip("-")
    return (name if name and name != "localhost" else "steamdeck") + ".local"


def local_ip():
    try:
        out = subprocess.run(["ip", "-j", "-4", "addr", "show", "up", "scope", "global"], capture_output=True, timeout=3).stdout
        for link in json.loads(out):
            if link.get("ifname", "").startswith(("wl", "en", "eth")):
                for a in link.get("addr_info", []):
                    return a["local"]
    except (OSError, ValueError, KeyError, subprocess.SubprocessError):
        pass
    return None


def encode(name):
    return b"".join(bytes([len(p)]) + p.encode() for p in name.split(".")) + b"\0"


def read_name(data, pos):
    parts, end, hops = [], None, 0
    while True:
        n = data[pos]
        if n & 0xC0 == 0xC0:
            end = end or pos + 2
            pos = (n & 0x3F) << 8 | data[pos + 1]
            hops += 1
            if hops > 20:
                raise ValueError("цикл в имени")
        elif n:
            parts.append(data[pos + 1:pos + 1 + n].decode("ascii", "replace").lower())
            pos += 1 + n
        else:
            return ".".join(parts), end or pos + 1


def record(name, kind, data, ttl=120, flush=True):
    return encode(name) + struct.pack("!HHIH", kind, 0x8001 if flush else 1, ttl, len(data)) + data


def answer(packet, name, ip, legacy):
    """(ответ, просили ли прислать его лично) или None."""
    ident, flags, count = struct.unpack_from("!HHH", packet)
    if flags & 0x8000:
        return None
    pos, wanted, unicast, questions = 12, set(), True, b""
    for _ in range(min(count, 50)):
        start = pos
        q, pos = read_name(packet, pos)
        kind, cls = struct.unpack_from("!HH", packet, pos)
        pos += 4
        if q == name and cls & 0x7FFF in (1, 255) and kind in (A, AAAA, ANY):
            wanted.add(kind)
            unicast = unicast and bool(cls & 0x8000)
            questions += encode(name) + struct.pack("!HH", kind, 1)
    if not wanted:
        return None
    ttl = 10 if legacy else 120
    addr = record(name, A, socket.inet_aton(ip), ttl, not legacy)
    only_v4 = record(name, NSEC, encode(name) + b"\0\1\x40", ttl, not legacy)  # «адреса IPv6 нет», чтобы iPhone не ждал
    main, more = (addr, only_v4) if wanted & {A, ANY} else (only_v4, addr)
    head = struct.pack("!HHHHHH", ident if legacy else 0, 0x8400, len(wanted) if legacy else 0, 1, 0, 1)
    return head + (questions if legacy else b"") + main + more, unicast


class Responder:
    def __init__(self, name):
        self.name, self.ip, self.sock = name, None, None
        threading.Thread(target=self._watch, daemon=True).start()

    def _open(self, ip):
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
        s.bind((GROUP, PORT))  # только групповые запросы: личные пакеты остаются avahi
        s.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, socket.inet_aton(GROUP) + socket.inet_aton(ip))
        s.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_IF, socket.inet_aton(ip))
        s.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 255)
        return s

    def _watch(self):
        """Адрес может смениться после сна или в другой сети."""
        while True:
            ip = local_ip()
            if ip != self.ip:
                if self.sock:
                    self.sock.close()
                    self.sock = None
                self.ip = None
                if ip:
                    try:
                        self.sock, self.ip = self._open(ip), ip
                        threading.Thread(target=self._serve, args=(self.sock, ip), daemon=True).start()
                        self.sock.sendto(struct.pack("!HHHHHH", 0, 0x8400, 0, 1, 0, 0)
                                         + record(self.name, A, socket.inet_aton(ip)), (GROUP, PORT))
                    except OSError:
                        self.ip = None
            time.sleep(15)

    def _serve(self, sock, ip):
        while True:
            try:
                packet, src = sock.recvfrom(9000)
            except OSError:
                return
            try:
                legacy = src[1] != PORT
                res = answer(packet, self.name, ip, legacy)
                if res:
                    sock.sendto(res[0], src if legacy or res[1] else (GROUP, PORT))
            except (ValueError, IndexError, struct.error, OSError):
                continue
