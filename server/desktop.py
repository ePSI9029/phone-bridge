"""Буфер обмена и ввод текста: KDE (Klipper + uinput) и игровой режим (gamescope, X11)."""
import fcntl
import os
import re
import struct
import subprocess
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
X11 = [sys.executable, "-I", os.path.join(HERE, "x11.py")]


class DesktopError(Exception):
    pass


def bus_call(service, path, iface, method, *args):
    """Новое соединение на каждый вызов: сеанс меняется при переходе между режимами."""
    import dbus
    import dbus.bus
    addr = os.environ.get("DBUS_SESSION_BUS_ADDRESS") or f"unix:path=/run/user/{os.getuid()}/bus"
    bus = dbus.bus.BusConnection(addr)
    try:
        if not bus.name_has_owner(service):
            raise DesktopError(f"{service} не запущен")
        return bus.get_object(service, path, introspect=False).get_dbus_method(method, iface)(*args, timeout=3)
    finally:
        bus.close()


def klipper(method, *args):
    return bus_call("org.kde.klipper", "/klipper", "org.kde.klipper.klipper", method, *args)


def kde():
    if os.environ.get("PHONE_BRIDGE_GAMESCOPE"):
        return False
    try:
        klipper("getClipboardContents")
        return True
    except Exception:
        return False


def gamescope_display():
    names = os.environ.get("PHONE_BRIDGE_DISPLAYS", "").split()
    if not names:
        try:
            names = sorted(":" + n[1:] for n in os.listdir("/tmp/.X11-unix") if n[1:].isdigit())
        except FileNotFoundError:
            names = []
    out = subprocess.run(X11 + ["focus", *names], capture_output=True, text=True, timeout=5).stdout.strip()
    if not out:
        raise DesktopError("Не найден ни рабочий стол KDE, ни игровой режим")
    return out


def x_env(display):
    return {**os.environ, "DISPLAY": display}


def get_clipboard():
    if kde():
        return str(klipper("getClipboardContents"))
    r = subprocess.run(X11 + ["get"], env=x_env(gamescope_display()), capture_output=True, timeout=15)
    return r.stdout.decode("utf-8", "replace")


def set_clipboard(text):
    if "\0" in text:
        text = text.replace("\0", "")
    if kde():
        klipper("setClipboardContents", text)
        return
    p = subprocess.Popen(X11 + ["set"], env=x_env(gamescope_display()), stdin=subprocess.PIPE,
                         stdout=subprocess.PIPE, start_new_session=True)
    p.stdin.write(text.encode())
    p.stdin.close()
    if p.stdout.readline().strip() != b"ok":
        raise DesktopError("Не удалось записать буфер обмена")
    p.stdout.close()
    threading.Thread(target=p.wait, daemon=True).start()


# ---- клавиатура ----

ROWS = [(2, "1234567890-=", "!@#$%^&*()_+", "1234567890-=", '!"№;%:?*()_+'),
        (16, "qwertyuiop[]", "QWERTYUIOP{}", "йцукенгшщзхъ", "ЙЦУКЕНГШЩЗХЪ"),
        (30, "asdfghjkl;'`", 'ASDFGHJKL:"~', "фывапролджэё", "ФЫВАПРОЛДЖЭЁ"),
        (43, "\\zxcvbnm,./", "|ZXCVBNM<>?", "\\ячсмитьбю.", "/ЯЧСМИТЬБЮ,")]
MAPS = {"us": {" ": (57, False)}, "ru": {" ": (57, False)}}
for start, us, us_shift, ru, ru_shift in ROWS:
    for i in range(len(us)):
        MAPS["us"][us[i]], MAPS["us"][us_shift[i]] = (start + i, False), (start + i, True)
        MAPS["ru"][ru[i]], MAPS["ru"][ru_shift[i]] = (start + i, False), (start + i, True)

KEYS = {  # имя: (код evdev, имя X11)
    "Enter": (28, "Return"), "Backspace": (14, "BackSpace"), "Tab": (15, "Tab"), "Escape": (1, "Escape"),
    "Left": (105, "Left"), "Right": (106, "Right"), "Up": (103, "Up"), "Down": (108, "Down"),
    "Delete": (111, "Delete"), "Home": (102, "Home"), "End": (107, "End"),
}
KEYS.update({f"F{i}": (58 + i, f"F{i}") for i in range(1, 11)})
KEYS.update({"F11": (87, "F11"), "F12": (88, "F12"), "PageUp": (104, "Prior"), "PageDown": (109, "Next"),
             "Space": (57, "space")})
CTRL, SHIFT, KEY_V, PLAY_PAUSE, KEY_F24 = 29, 42, 47, 164, 194
MODS = {"ctrl": CTRL, "shift": SHIFT, "alt": 56, "meta": 125}


class Uinput:
    def __init__(self):
        try:
            self.fd = os.open("/dev/uinput", os.O_WRONLY | os.O_NONBLOCK)
        except OSError as e:
            raise DesktopError(f"Нет доступа к виртуальной клавиатуре: {e.strerror}")
        fcntl.ioctl(self.fd, 0x40045564, 1)  # UI_SET_EVBIT EV_KEY
        for code in (*range(1, 128), PLAY_PAUSE, KEY_F24):
            fcntl.ioctl(self.fd, 0x40045565, code)  # UI_SET_KEYBIT
        fcntl.ioctl(self.fd, 0x405C5503,  # UI_DEV_SETUP
                    struct.pack("<HHHH80sI", 3, 0x1209, 0x5042, 1, b"Phone Bridge Keyboard", 0))
        fcntl.ioctl(self.fd, 0x5501)  # UI_DEV_CREATE
        time.sleep(0.7)  # пока KWin заметит новое устройство

    def emit(self, code, value):
        os.write(self.fd, struct.pack("llHHi", 0, 0, 1, code, value) + struct.pack("llHHi", 0, 0, 0, 0, 0))

    def tap(self, code, *mods):
        for m in mods:
            self.emit(m, 1)
        self.emit(code, 1)
        self.emit(code, 0)
        for m in reversed(mods):
            self.emit(m, 0)
        time.sleep(0.004)


def layouts(method, *args):
    return bus_call("org.kde.keyboard", "/Layouts", "org.kde.KeyboardLayouts", method, *args)


class Keyboard:
    def __init__(self):
        self.lock = threading.Lock()
        self.dev = None
        self.original = None  # раскладка, которую надо вернуть
        self.timer = None

    def _device(self):
        if self.dev is None:
            self.dev = Uinput()
        return self.dev

    def type(self, text, back=0):
        with self.lock:
            if kde():
                self._kde_type(text, back)
            else:
                env = x_env(gamescope_display())
                if back:
                    self._xdotool(env, ["key", "--delay", "8", "--repeat", str(back), "BackSpace"])
                if text:
                    self._xdotool(env, ["type", "--delay", "12", "--file", "-"], text)

    def key(self, name):
        if name not in KEYS:
            raise DesktopError("Неизвестная клавиша")
        code, xname = KEYS[name]
        with self.lock:
            if kde():
                self._device().tap(code)
            else:
                self._xdotool(x_env(gamescope_display()), ["key", xname])

    def combo(self, name, mods):
        """Сочетание клавиш: в обоих режимах через uinput, буква определяется по физической клавише."""
        if name in KEYS:
            code = KEYS[name][0]
        else:
            ch = str(name).lower()
            code = next((m[ch][0] for m in MAPS.values() if ch in m), None)
        if code is None or any(m not in MODS for m in mods):
            raise DesktopError("Неизвестная клавиша")
        with self.lock:
            dev = self._device()
            codes = [MODS[m] for m in MODS if m in mods]
            for c in codes:
                dev.emit(c, 1)
                time.sleep(0.01)
            dev.tap(code)
            time.sleep(0.03)
            for c in reversed(codes):
                dev.emit(c, 0)

    def nudge(self):
        """Незаметное нажатие F24: система считает его активностью и не засыпает."""
        with self.lock:
            self._device().tap(KEY_F24)

    def play_pause(self):
        with self.lock:
            self._device().tap(PLAY_PAUSE)

    def _xdotool(self, env, args, text=None):
        r = subprocess.run(["xdotool", *args], env=env, input=text, capture_output=True, text=True, timeout=120)
        if r.returncode:
            raise DesktopError("Ошибка ввода: " + r.stderr.strip()[:200])

    def _kde_type(self, text, back):
        dev = self._device()
        for _ in range(back):
            dev.tap(14)
        if not text:
            return
        if self.timer:
            self.timer.cancel()
        try:
            names = [(str(x[0]), str(x[1])) for x in layouts("getLayoutsList")]
            current = int(layouts("getLayout"))
        except Exception:
            names, current = [("us", "")], 0
        usable = {i: MAPS[n] for i, (n, variant) in enumerate(names) if n in MAPS and not variant}
        if self.original is None:
            self.original = current
        odd = ""
        try:
            for ch in text.replace("\r\n", "\n").replace("\r", "\n"):
                special = {"\n": 28, "\t": 15}.get(ch)
                target = None
                if special is None:
                    order = [current] + [i for i in usable if i != current]
                    target = next((i for i in order if ch in usable.get(i, ())), None)
                    if target is None:
                        odd += ch  # эмодзи, тире и т. п. есть только через вставку
                        continue
                if odd:
                    self._paste(odd)
                    odd = ""
                if special is not None:
                    dev.tap(special)
                    continue
                if target != current:
                    time.sleep(0.04)  # дать дойти уже отправленным нажатиям
                    layouts("setLayout", __import__("dbus").UInt32(target))
                    time.sleep(0.02)
                    current = target
                code, shift = usable[target][ch]
                dev.tap(code, *([SHIFT] if shift else []))
            if odd:
                self._paste(odd)
        finally:
            # Возвращаем раскладку после паузы, чтобы она не мигала на каждой букве.
            self.timer = threading.Timer(2.0, self._restore)
            self.timer.daemon = True
            self.timer.start()

    def _restore(self):
        with self.lock:
            if self.timer is not threading.current_thread() or self.original is None:
                return
            try:
                if int(layouts("getLayout")) != self.original:
                    layouts("setLayout", __import__("dbus").UInt32(self.original))
            except Exception:
                pass
            self.original = None

    def _paste(self, text):
        old = str(klipper("getClipboardContents"))
        klipper("setClipboardContents", text)
        time.sleep(0.08)
        self.dev.tap(KEY_V, CTRL)
        time.sleep(0.25)
        if old:
            klipper("setClipboardContents", old)


# ---- тачпад ----

EV_SYN, EV_KEY, EV_REL = 0, 1, 2
REL_X, REL_Y, REL_HWHEEL, REL_WHEEL, REL_WHEEL_HI, REL_HWHEEL_HI = 0, 1, 6, 8, 11, 12
BUTTONS = {"left": 0x110, "right": 0x111}
HOLD_LIMIT = 3.0  # отпустить кнопку, если телефон пропал с зажатой


class Mouse:
    """Виртуальная мышь uinput: одинаково работает в KDE и в игровом режиме."""

    def __init__(self):
        self.lock = threading.Lock()
        self.fd = None
        self.held = set()
        self.last = 0.0
        self.rest = {REL_X: 0.0, REL_Y: 0.0, REL_WHEEL_HI: 0.0, REL_HWHEEL_HI: 0.0}
        self.notch = {REL_WHEEL: 0, REL_HWHEEL: 0}

    def _open(self):
        if self.fd is not None:
            return
        try:
            fd = os.open("/dev/uinput", os.O_WRONLY | os.O_NONBLOCK)
        except OSError as e:
            raise DesktopError(f"Нет доступа к виртуальной мыши: {e.strerror}")
        try:
            for ev in (EV_KEY, EV_REL):
                fcntl.ioctl(fd, 0x40045564, ev)
            for code in (*BUTTONS.values(), 0x112):
                fcntl.ioctl(fd, 0x40045565, code)
            for code in (REL_X, REL_Y, REL_HWHEEL, REL_WHEEL, REL_WHEEL_HI, REL_HWHEEL_HI):
                fcntl.ioctl(fd, 0x40045566, code)  # UI_SET_RELBIT
            fcntl.ioctl(fd, 0x405C5503, struct.pack("<HHHH80sI", 3, 0x1209, 0x5043, 1, b"Phone Bridge Touchpad", 0))
            fcntl.ioctl(fd, 0x5501)
        except OSError:
            os.close(fd)
            raise
        self.fd = fd
        time.sleep(0.7)

    def _send(self, events):
        if events:
            os.write(self.fd, b"".join(struct.pack("llHHi", 0, 0, *e) for e in (*events, (EV_SYN, 0, 0))))

    def _whole(self, code, value):
        """Дробная часть движения копится, чтобы медленные жесты не терялись."""
        total = self.rest[code] + value
        self.rest[code] = total - int(total)
        return int(total)

    def handle(self, actions):
        with self.lock:
            self._open()
            self.last = time.monotonic()
            for a in actions:
                kind = a["do"]
                if kind == "move":
                    pairs = [(c, self._whole(c, clamp(a[k], 4000))) for c, k in ((REL_X, "x"), (REL_Y, "y"))]
                    self._send([(EV_REL, c, v) for c, v in pairs if v])
                elif kind == "scroll":
                    out = []
                    for hi, low, k in ((REL_WHEEL_HI, REL_WHEEL, "y"), (REL_HWHEEL_HI, REL_HWHEEL, "x")):
                        v = self._whole(hi, clamp(a[k], 12000))
                        if v:
                            out.append((EV_REL, hi, v))
                            self.notch[low] += v
                            steps = int(self.notch[low] / 120)
                            if steps:
                                self.notch[low] -= steps * 120
                                out.append((EV_REL, low, steps))
                    self._send(out)
                elif kind == "down":
                    self._press(a["button"])
                elif kind == "up":
                    self._release(a["button"])
                elif kind == "click":
                    self._press(a["button"], watch=False)
                    time.sleep(0.02)
                    self._release(a["button"])
                elif kind != "hold":
                    raise ValueError("Неизвестное действие")

    def _press(self, name, watch=True):
        code = BUTTONS[name]
        if name not in self.held:
            self.held.add(name)
            self._send([(EV_KEY, code, 1)])
            if watch:
                threading.Thread(target=self._watch, daemon=True).start()

    def _release(self, name):
        if name in self.held:
            self.held.discard(name)
            self._send([(EV_KEY, BUTTONS[name], 0)])

    def _watch(self):
        while True:
            time.sleep(0.5)
            with self.lock:
                if not self.held:
                    return
                if time.monotonic() - self.last > HOLD_LIMIT:
                    for name in list(self.held):
                        self._release(name)
                    return


def clamp(value, limit):
    value = float(value)
    if value != value:
        raise ValueError("Неверное число")
    return max(-limit, min(limit, value))


# ---- звук и плеер ----

SINK = "@DEFAULT_AUDIO_SINK@"


def wpctl(*args):
    r = subprocess.run(["wpctl", *args], capture_output=True, text=True, timeout=5)
    if r.returncode:
        raise DesktopError("Не удалось изменить громкость")
    return r.stdout


def volume(action):
    if action == "mute":
        wpctl("set-mute", SINK, "toggle")
    elif action in ("up", "down"):
        if action == "up":
            wpctl("set-mute", SINK, "0")
        wpctl("set-volume", "-l", "1.0", SINK, "5%+" if action == "up" else "5%-")
    else:
        raise ValueError("Неизвестное действие")
    out = wpctl("get-volume", SINK)
    m = re.search(r"[\d.]+", out)
    return {"volume": round(float(m.group()) * 100) if m else 0, "muted": "MUTED" in out}


def play_pause(keyboard):
    """Плееры с MPRIS (браузер, Spotify) управляются напрямую, остальным уходит медиаклавиша."""
    import dbus
    import dbus.bus
    prefix, path, iface = "org.mpris.MediaPlayer2.", "/org/mpris/MediaPlayer2", "org.mpris.MediaPlayer2.Player"
    players = {}
    try:
        addr = os.environ.get("DBUS_SESSION_BUS_ADDRESS") or f"unix:path=/run/user/{os.getuid()}/bus"
        bus = dbus.bus.BusConnection(addr)
        try:
            for name in map(str, bus.list_names()):
                if name.startswith(prefix):
                    obj = bus.get_object(name, path, introspect=False)
                    try:
                        status = obj.Get(iface, "PlaybackStatus", dbus_interface="org.freedesktop.DBus.Properties",
                                         timeout=2)
                    except dbus.DBusException:
                        continue
                    players.setdefault(str(status), obj)
            for status, method in (("Playing", "Pause"), ("Paused", "Play")):
                if status in players:
                    players[status].get_dbus_method(method, iface)(timeout=2)
                    return {"state": "paused" if status == "Playing" else "playing"}
        finally:
            bus.close()
    except dbus.DBusException:
        pass
    keyboard.play_pause()
    return {"state": "key"}
