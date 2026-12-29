"""Проверка стиков, курков и кнопок по отчётам встроенного геймпада."""
import glob
import math
import os
import select
import struct
import threading
import time

# STEAM и «...» открывают меню Steam поверх проверки, поэтому в списке их нет.
BUTTONS = {
    "A": (8, 7), "B": (8, 5), "X": (8, 6), "Y": (8, 4), "↑": (9, 0), "↓": (9, 3), "←": (9, 2), "→": (9, 1),
    "L1": (8, 3), "R1": (8, 2), "L2": (8, 1), "R2": (8, 0), "L3": (10, 6), "R3": (11, 2), "L4": (13, 1), "R4": (13, 2), "L5": (9, 7), "R5": (10, 0),
    "View": (9, 4), "Menu": (9, 6), "PadL": (10, 1), "PadR": (10, 2),
}
SECTORS = 12
REST = 3.0  # секунд покоя


def parse(d):
    if len(d) < 56 or d[2] != 0x09:
        return None
    lt, rt, lx, ly, rx, ry = struct.unpack_from("<HHhhhh", d, 44)
    return {"b": [k for k, (byte, bit) in BUTTONS.items() if d[byte] >> bit & 1], "t": (lt / 32767, rt / 32767),
            "s": ((lx / 32767, ly / 32767), (rx / 32767, ry / 32767))}


class Stick:
    def __init__(self):
        self.rest, self.reach = [], [0.0] * SECTORS

    def turn(self, x, y):
        r = math.hypot(x, y)
        if r > 0.3:
            i = int((math.atan2(y, x) / math.tau % 1) * SECTORS) % SECTORS
            self.reach[i] = max(self.reach[i], r)

    def result(self):
        out = {"rest": None, "reach": None, "level": "info"}
        if self.rest:
            n = len(self.rest)
            cx, cy = sum(p[0] for p in self.rest) / n, sum(p[1] for p in self.rest) / n
            out["rest"] = round(100 * math.hypot(cx, cy))
            out["shake"] = round(100 * max(math.hypot(x - cx, y - cy) for x, y in self.rest))
        if all(self.reach):
            out["reach"] = min(100, round(100 * min(self.reach)))
        if out["rest"] is not None:
            bad = out["rest"] > 25 or out["shake"] > 10 or out["reach"] is not None and out["reach"] < 60
            warn = out["rest"] > 15 or out["shake"] > 4 or out["reach"] is not None and out["reach"] < 75
            out["level"] = "bad" if bad else "warn" if warn else "ok" if out["reach"] is not None else "info"
        return out


class Test:
    """Шаг rest: стики отпущены. Шаг move: круги стиками, курки и кнопки."""

    def __init__(self):
        self.sticks, self.trig, self.seen = (Stick(), Stick()), [0.0, 0.0], set()
        self.step, self.since, self.moved = "rest", None, False
        self.start = None

    def feed(self, s, now):
        if self.step == "rest":
            # Пока палец на стике, отсчёт начинается заново.
            if self.start is None or any(math.dist(a, b) > 0.12 for a, b in zip(s["s"], self.start)) or s["b"]:
                self.start, self.since = s["s"], now
                for st in self.sticks:
                    st.rest = []
            for st, p in zip(self.sticks, s["s"]):
                st.rest.append(p)
            if now - self.since >= REST:
                self.step = "move"
            return
        for st, p in zip(self.sticks, s["s"]):
            st.turn(*p)
        self.trig = [max(a, b) for a, b in zip(self.trig, s["t"])]
        self.seen |= set(s["b"])

    def view(self, s, now):
        return {"step": self.step, "wait": round(max(0, REST - (now - (self.since or now))), 1), "now": s["b"], "seen": sorted(self.seen), "all": list(BUTTONS),
                "sticks": [[round(v, 3) for v in p] for p in s["s"]], "reach": [[round(r, 2) for r in st.reach] for st in self.sticks],
                "trig": [round(min(1, t), 2) for t in s["t"]], "top": [round(min(1, t), 2) for t in self.trig]}

    def result(self):
        missed = [b for b in BUTTONS if b not in self.seen]
        weak = [n for n, t in zip(("L2", "R2"), self.trig) if t < 0.9]
        level = "ok" if not missed and not weak else "info" if len(missed) == len(BUTTONS) else "warn"
        return {"left": self.sticks[0].result(), "right": self.sticks[1].result(), "buttons": {"level": level, "missed": missed, "weak": weak}}


class Reader:
    """Читает геймпад в отдельном потоке. Если телефон перестал спрашивать, проверка заканчивается сама."""

    def __init__(self, ping, closed):
        self.ping, self.closed = ping, closed
        self.stop, self.test, self.view, self.asked = threading.Event(), Test(), {"step": "rest", "wait": REST}, time.monotonic()
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()

    def get(self):
        self.asked = time.monotonic()
        return self.view

    def _run(self):
        fds, pinged = [], time.monotonic()
        try:
            for p in glob.glob("/sys/class/hidraw/hidraw*"):
                with open(p + "/device/uevent") as f:
                    if "000028DE:00001205" in f.read():
                        fds.append(os.open("/dev/" + os.path.basename(p), os.O_RDONLY | os.O_NONBLOCK))
            got = time.monotonic()
            while not self.stop.is_set():
                for fd in select.select(fds, [], [], 0.2)[0] if fds else ():
                    s = parse(os.read(fd, 64))
                    if s:
                        got = time.monotonic()
                        self.test.feed(s, got)
                        self.view = self.test.view(s, got)
                now = time.monotonic()
                if not fds or now - got > 2:
                    raise OSError("no reports")
                if now - self.asked > 6:
                    break
                if now - pinged > 4:
                    pinged = now
                    self.ping()
        except OSError:
            self.view = {"step": "error"}
        finally:
            for fd in fds:
                os.close(fd)
            self.closed()
            self.stop.set()
