"""Сохранения, запущенные игры, плеер, звук, яркость, сон и список телефонов."""
import glob
import hashlib
import json
import os
import re
import shutil
import signal
import stat
import subprocess
import threading
import time
import zipfile

import deck
import desktop
from desktop import DesktopError

HOME = os.path.expanduser("~")
BACKUPS = os.path.join(HOME, "Documents", "Phone Bridge Saves")
CACHE = os.path.join(HOME, ".cache", "phone-bridge")


# ---- запущенные игры ----

def running():
    """Игры ищем по процессу reaper, которым Steam оборачивает каждый запуск."""
    out = {}
    btime = int(re.search(r"^btime (\d+)", deck.read("/proc/stat"), re.M)[1])
    for pid in filter(str.isdigit, os.listdir("/proc")):
        try:
            with open(f"/proc/{pid}/cmdline", "rb") as f:
                argv = f.read().split(b"\0")
            if not argv[0].endswith(b"/reaper") or b"SteamLaunch" not in argv:
                continue
            appid = next(int(a[6:]) for a in argv if a.startswith(b"AppId=") and a[6:].isdigit())
            ticks = int(deck.read(f"/proc/{pid}/stat").rsplit(")", 1)[1].split()[19])
        except (OSError, StopIteration, IndexError):
            continue
        out.setdefault(appid, {"pid": int(pid), "started": btime + ticks // os.sysconf("SC_CLK_TCK")})
    if not out:
        return []
    known = deck.games()
    res = []
    for appid, info in out.items():
        gid = str(appid) if str(appid) in known else str(appid << 32 | 0x02000000)
        if gid not in known:
            gid = str(appid) if appid < 1 << 31 else gid
        res.append({"id": gid, "appid": appid, "name": known.get(gid, {}).get("name", f"Приложение {appid}"),
                    "seconds": max(0, int(time.time()) - info["started"]), "pid": info["pid"]})
    return res


def kill_game(game):
    """Принудительное завершение: только потомки reaper этой игры."""
    item = next((r for r in running() if r["id"] == game), None)
    if not item:
        raise DesktopError("Игра уже закрыта")
    children = {}
    for pid in filter(str.isdigit, os.listdir("/proc")):
        try:
            parent = int(deck.read(f"/proc/{pid}/stat").rsplit(")", 1)[1].split()[1])
        except IndexError:
            continue
        children.setdefault(parent, []).append(int(pid))
    queue = list(children.get(item["pid"], []))
    while queue:
        pid = queue.pop()
        queue += children.get(pid, [])
        try:
            os.kill(pid, signal.SIGKILL)
        except OSError:
            pass


# ---- сохранения ----

SKIP_TOP = {"microsoft", "downloads", "music", "pictures", "templates", "videos", "packages"}
SKIP_ANY = {"temp", "dxvk", "cef", "crashdumps", "gpucache", "cache", "code cache", "shadercache", "logs", "crash", "workshopmods"}
NATIVE = {"427520": [".factorio/saves"], "602960": [".local/share/Daedalic Entertainment GmbH/Barotrauma"]}
WIN = ("Documents", "Saved Games", "AppData/Local", "AppData/LocalLow", "AppData/Roaming")


def save_roots(game):
    """{имя в архиве: папка} для игры."""
    n = int(game)
    appid = str(n >> 32) if n >> 32 else game
    out = {}
    libs = re.findall(r'"path"\s+"([^"]+)"', deck.read(deck.STEAM + "/steamapps/libraryfolders.vdf")) or [deck.STEAM]
    for lib in libs:
        users = f"{lib}/steamapps/compatdata/{appid}/pfx/drive_c/users"
        if os.path.isdir(users):
            for d in WIN:
                out["windows/" + d] = f"{users}/steamuser/{d}"
            out["public"] = f"{users}/Public/Documents"
            break
    account = deck.account_dir()
    if account:
        out["cloud"] = f"{account}/{appid}/remote"
    for i, p in enumerate(NATIVE.get(appid, [])):
        out[f"native{i}"] = os.path.join(HOME, p)
    return {k: v for k, v in out.items() if os.path.isdir(v) and not os.path.islink(v)}


def save_files(game):
    """[(имя в архиве, путь, stat)] без кэшей и ссылок."""
    out = []
    for label, root in save_roots(game).items():
        for folder, dirs, names in os.walk(root):
            skip = SKIP_ANY | (SKIP_TOP if folder == root else set())
            dirs[:] = sorted(d for d in dirs if d.lower() not in skip and not os.path.islink(os.path.join(folder, d)))
            for name in names:
                path = os.path.join(folder, name)
                try:
                    st = os.lstat(path)
                except OSError:
                    continue
                if stat.S_ISREG(st.st_mode) and name.lower() != "desktop.ini":
                    out.append((f"{label}/{os.path.relpath(path, root)}", path, st))
    return out


def saves():
    out = []
    for gid, g in deck.games().items():
        files = save_files(gid)
        if files:
            out.append({"id": gid, "name": g["name"], "size": sum(f[2].st_size for f in files),
                        "time": int(max(f[2].st_mtime for f in files))})
    return sorted(out, key=lambda x: -x["time"])


def file_name(name):
    return re.sub(r'[\x00-\x1f\\/:*?"<>|]', "_", name).strip(". ")[:80] or "game"


def pack_saves(game, name, folder):
    files = save_files(game)
    if not files:
        raise DesktopError("Сохранения не найдены")
    os.makedirs(folder, exist_ok=True)
    if sum(f[2].st_size for f in files) > shutil.disk_usage(folder).free - 500_000_000:
        raise DesktopError("На Steam Deck мало места")
    final = os.path.join(folder, f"{file_name(name)} {time.strftime('%Y-%m-%d %H-%M-%S')}.zip")
    tmp = final + ".part"
    try:
        with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED, compresslevel=1, strict_timestamps=False) as z:
            z.writestr("phone-bridge.json", json.dumps({"id": game, "name": name}, ensure_ascii=False))
            for arc, path, _ in files:
                z.write(path, arc)
        os.replace(tmp, final)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)
    return final


def restore_saves(game, name, archive):
    """Проверяет архив целиком, сохраняет текущие файлы и только потом заменяет."""
    if any(r["id"] == game for r in running()):
        raise DesktopError("Сначала закройте игру")
    roots = save_roots(game)
    if not roots:
        raise DesktopError("Сначала запустите игру хотя бы один раз")
    try:
        z = zipfile.ZipFile(archive)
        info = json.loads(z.read("phone-bridge.json"))
    except (zipfile.BadZipFile, KeyError, ValueError):
        raise ValueError("Это не архив сохранений Phone Bridge")
    with z:
        if info.get("id") != game:
            raise ValueError(f"Это сохранения другой игры: {info.get('name', '?')}")
        plan, total = [], 0
        for m in z.infolist():
            if m.filename == "phone-bridge.json" or m.is_dir():
                continue
            label = next((k for k in roots if m.filename.startswith(k + "/")), None)
            if label is None:
                raise ValueError("В архиве есть папка, которой нет у этой игры на Deck")
            root = os.path.realpath(roots[label])
            rel = m.filename[len(label) + 1:]
            path = os.path.join(root, rel)
            if ".." in rel.split("/") or rel.startswith("/") or not os.path.realpath(path).startswith(root + "/") \
                    or os.path.islink(path) or os.path.isdir(path):
                raise ValueError("Архив повреждён или небезопасен")
            plan.append((m, path))
            total += m.file_size
        if not plan:
            raise ValueError("Архив пуст")
        if total > shutil.disk_usage(HOME).free - 500_000_000:
            raise DesktopError("На Steam Deck мало места")
        if z.testzip():
            raise ValueError("Архив повреждён")
        backup = pack_saves(game, name, BACKUPS) if save_files(game) else None
        for m, path in plan:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            tmp = path + ".phone-bridge"
            with z.open(m) as src, open(tmp, "wb") as dst:
                shutil.copyfileobj(src, dst, 1 << 20)
            if os.path.exists(path):
                shutil.copymode(path, tmp)
            os.replace(tmp, path)
    return {"files": len(plan), "backup": os.path.basename(backup) if backup else None}


# ---- живой экран ----

_screen_lock = threading.Lock()
_screen = (0.0, b"")


def screen():
    global _screen
    with _screen_lock:
        if time.monotonic() - _screen[0] < 0.4:
            return _screen[1]
        path = os.path.join(os.environ.get("XDG_RUNTIME_DIR", "/tmp"), f"phone-bridge-{os.getpid()}.png")
        try:
            deck.capture(path)
            r = subprocess.run(["ffmpeg", "-v", "error", "-i", path, "-vf", "scale='min(960,iw)':-2", "-frames:v", "1",
                                "-q:v", "6", "-f", "mjpeg", "-"], capture_output=True, timeout=10)
        finally:
            if os.path.exists(path):
                os.unlink(path)
        if not r.stdout:
            raise DesktopError("Не удалось получить картинку экрана")
        _screen = (time.monotonic(), r.stdout)
        return r.stdout


# ---- плеер ----

def player(action=None, value=0):
    import dbus
    import dbus.bus
    path, iface, props = "/org/mpris/MediaPlayer2", "org.mpris.MediaPlayer2.Player", "org.freedesktop.DBus.Properties"
    bus = dbus.bus.BusConnection(os.environ["DBUS_SESSION_BUS_ADDRESS"])
    try:
        found = []
        for name in map(str, bus.list_names()):
            if name.startswith("org.mpris.MediaPlayer2."):
                obj = bus.get_object(name, path, introspect=False)
                try:
                    p = obj.GetAll(iface, dbus_interface=props, timeout=2)
                except dbus.DBusException:
                    continue
                if str(p.get("PlaybackStatus", "")) in ("Playing", "Paused"):
                    found.append((str(p["PlaybackStatus"]) != "Playing", obj, p))
        if not found:
            if action:
                raise DesktopError("Сейчас ничего не играет")
            return None
        found.sort(key=lambda f: f[0])
        paused, obj, p = found[0]
        try:
            pos = int(obj.Get(iface, "Position", dbus_interface=props, timeout=2))
        except dbus.DBusException:
            pos = 0
        if action in ("next", "prev"):
            obj.get_dbus_method("Next" if action == "next" else "Previous", iface)(timeout=2)
        elif action == "seek":
            obj.get_dbus_method("Seek", iface)(dbus.Int64(int(float(value) * 1e6) - pos), timeout=2)
        elif action:
            raise ValueError("Неизвестное действие")
        meta = p.get("Metadata", {})
        return {"title": str(meta.get("xesam:title", "")) or "Без названия",
                "artist": ", ".join(map(str, meta.get("xesam:artist", []))), "playing": not paused,
                "length": int(meta.get("mpris:length", 0)) / 1e6, "position": pos / 1e6,
                "seek": bool(p.get("CanSeek", False))}
    except dbus.DBusException as e:
        raise DesktopError(f"Плеер не отвечает: {e.get_dbus_name()}")
    finally:
        bus.close()


# ---- звук и яркость ----

def pactl(*args):
    r = subprocess.run(["pactl", *args], capture_output=True, text=True, timeout=5, env={**os.environ, "LC_ALL": "C.UTF-8"})
    if r.returncode:
        raise DesktopError("Не удалось переключить звук")
    return r.stdout


def outputs():
    current = pactl("get-default-sink").strip()
    out = []
    for s in json.loads(pactl("-f", "json", "list", "sinks")):
        ports = s.get("ports") or []
        if ports and all(p.get("availability") == "not available" for p in ports) and s["name"] != current:
            continue
        kind = " ".join([s["name"], s.get("active_port") or ""]).lower()
        label = "Динамики" if "speaker" in kind else "Наушники" if "headphone" in kind and "bluez" not in kind \
            else s["description"]
        out.append({"id": s["name"], "name": label, "active": s["name"] == current})
    return out


def set_output(name):
    if name not in [o["id"] for o in outputs()]:
        raise ValueError("Устройство не найдено")
    pactl("set-default-sink", name)


def backlight():
    return next(iter(glob.glob("/sys/class/backlight/*")), None)


def brightness():
    d = backlight()
    return int(deck.read(d + "/brightness")) / int(deck.read(d + "/max_brightness")) if d else None


def set_brightness(value, steam):
    value = max(0.05, min(1.0, desktop.clamp(value, 1)))  # экран не должен погаснуть совсем
    if not desktop.kde():
        return steam("brightness", str(round(value, 3)))
    d = backlight()
    try:
        with open(d + "/brightness", "w") as f:
            f.write(str(int(value * int(deck.read(d + "/max_brightness")))))
    except (OSError, TypeError):
        raise DesktopError("Не удалось изменить яркость")


# ---- «Не спать» и таймер сна ----

class Sleep:
    def __init__(self, keyboard, steam):
        self.keyboard, self.steam = keyboard, steam
        self.awake, self.deadline, self.pressed = False, None, 0.0
        threading.Thread(target=self._loop, daemon=True).start()

    def state(self):
        d = self.deadline
        return {"awake": self.awake, "timer": max(0, round(d - time.time())) if d else None}

    def set_timer(self, minutes):
        minutes = desktop.clamp(minutes, 720)
        self.deadline = time.time() + minutes * 60 if minutes > 0 else None

    def _loop(self):
        while True:
            time.sleep(2)
            try:
                if self.awake and time.monotonic() - self.pressed > 40:
                    self.pressed = time.monotonic()
                    self.keyboard.nudge()
                d = self.deadline
                if d and time.time() >= d:
                    self.deadline = None
                    # Если Deck уже спал и проснулся после срока, второй раз не усыпляем.
                    if time.time() - d < 30:
                        self.awake = False
                        deck.power("suspend", self.steam)
            except Exception as e:
                print(f"sleep: {e}", flush=True, file=__import__("sys").stderr)


# ---- телефоны ----

class Devices:
    """У каждого телефона свой ключ; на диске хранятся только хеши."""

    def __init__(self, path, code, on_code):
        self.path, self.code, self.on_code = path, code, on_code
        self.lock = threading.Lock()
        try:
            with open(path, encoding="utf-8") as f:
                self.items = json.load(f)
        except (FileNotFoundError, ValueError):
            self.items = []

    def _save(self):
        tmp = self.path + ".tmp"
        with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w", encoding="utf-8") as f:
            json.dump(self.items, f, ensure_ascii=False)
        os.replace(tmp, self.path)

    def check(self, token):
        h = hashlib.sha256(token.encode()).hexdigest()
        with self.lock:
            for d in self.items:
                if d["hash"] == h:
                    now = int(time.time())
                    if now - d["last"] > 60:
                        d["last"] = now
                        self._save()
                    return d["id"]
        return None

    def add(self, name):
        token = os.urandom(24).hex()
        with self.lock:
            if len(self.items) >= 50:
                raise DesktopError("Слишком много телефонов: удалите лишние")
            names, base, n = {d["name"] for d in self.items}, name, 1
            while name in names:
                n += 1
                name = f"{base} {n}"
            now = int(time.time())
            self.items.append({"id": os.urandom(6).hex(), "name": name, "created": now, "last": now,
                               "hash": hashlib.sha256(token.encode()).hexdigest()})
            self._save()
        return token, name

    def listing(self, me):
        with self.lock:
            return [{k: d[k] for k in ("id", "name", "created", "last")} | {"me": d["id"] == me} for d in self.items]

    def revoke(self, ident):
        with self.lock:
            left = [d for d in self.items if d["id"] != ident]
            if len(left) == len(self.items):
                raise ValueError("Телефон не найден")
            self.items = left
            self._save()
            # Старый QR-код мог остаться на отключённом телефоне, поэтому меняем и его.
            self.code = os.urandom(16).hex()
        self.on_code(self.code)
