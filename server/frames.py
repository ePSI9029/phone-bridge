"""Время кадров игры от gamescope. Минимальный клиент Wayland: только протокол gamescope_control."""
import os
import socket
import struct
import threading

REGISTRY, SYNC, CONTROL = 2, 3, 4
REQUEST_STATS, APP_STATS = 6, 3  # номера запроса и события в gamescope-control.xml, версия 6


def text(s):
    b = s.encode() + b"\0"
    return struct.pack("<I", len(b)) + b + b"\0" * (-len(b) % 4)


class Frames:
    """Собирает время кадров одной игры, пока не вызван stop(). Если gamescope не отвечает, список пуст."""

    def __init__(self, appid):
        self.appid, self.times, self.sock = appid, [], None
        try:
            self.sock = socket.socket(socket.AF_UNIX)
            self.sock.settimeout(2)
            self.sock.connect(os.path.join(os.environ.get("XDG_RUNTIME_DIR", "/tmp"), "gamescope-0"))
            self.send(1, 1, struct.pack("<I", REGISTRY))
            self.send(1, 0, struct.pack("<I", SYNC))
            threading.Thread(target=self._run, daemon=True).start()
        except OSError:
            self.stop()

    def send(self, obj, op, data=b""):
        self.sock.sendall(struct.pack("<II", obj, (len(data) + 8) << 16 | op) + data)

    def ask(self):
        self.send(CONTROL, REQUEST_STATS, struct.pack("<I", self.appid & 0xFFFFFFFF))

    def _run(self):
        buf, bound = b"", False
        try:
            while True:
                part = self.sock.recv(65536)
                if not part:
                    return
                buf += part
                while len(buf) >= 8:
                    obj, head = struct.unpack_from("<II", buf)
                    size, op = head >> 16, head & 0xFFFF
                    if size < 8 or len(buf) < size:
                        break
                    data, buf = buf[8:size], buf[size:]
                    if obj == 1 and op == 0:  # ошибка протокола
                        return
                    if obj == REGISTRY and op == 0:
                        name, n = struct.unpack_from("<II", data)
                        iface = data[8:8 + n - 1].decode()
                        version = struct.unpack_from("<I", data, 8 + n + -n % 4)[0]
                        if iface == "gamescope_control" and version >= 6:
                            self.send(REGISTRY, 0, struct.pack("<I", name) + text(iface) + struct.pack("<II", 6, CONTROL))
                            self.sock.settimeout(None)
                            self.ask()
                            bound = True
                    elif obj == SYNC and not bound:
                        return
                    elif obj == CONTROL and op == APP_STATS:
                        _, lo, hi = struct.unpack("<III", data)
                        self.times.append((hi << 32 | lo) / 1e6)
                        self.ask()
        except (OSError, struct.error, AttributeError):
            pass

    def stop(self):
        s, self.sock = self.sock, None
        if s:
            try:
                s.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            s.close()
        return self.times


def summary(times, span):
    """Кадры в секунду, самые медленные кадры и число рывков."""
    times = [t for t in times if 0 < t < 5000]
    if len(times) < 5:
        return None
    order = sorted(times)
    mid = order[len(order) // 2]
    slow = order[-max(1, len(order) // 100):]
    return {"fps": len(times) / span, "low": 1000 / (sum(slow) / len(slow)), "jerks": sum(t > 40 and t > mid * 2.5 for t in times)}
