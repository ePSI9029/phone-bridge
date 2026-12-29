"""Состояние Deck, игры, файлы, снимок экрана, ссылки и питание."""
import glob
import os
import re
import shutil
import struct
import subprocess
import time

import desktop
from desktop import DesktopError

HOME = os.path.expanduser("~")
STEAM = os.path.join(HOME, ".local/share/Steam")
SHOTS = os.path.join(HOME, "Pictures", "Screenshots")


def read(path, default=""):
    try:
        with open(path) as f:
            return f.read().strip()
    except OSError:
        return default


# ---- состояние ----

_cpu = (0, 0)


def cpu_load():
    global _cpu
    v = [int(x) for x in read("/proc/stat").split("\n")[0].split()[1:9]]
    now = (sum(v), v[3] + v[4])
    total, idle = now[0] - _cpu[0], now[1] - _cpu[1]
    _cpu = now
    return round(100 * (total - idle) / total) if total > 0 else 0


def status():
    out = {"cpu": cpu_load(), "battery": None}
    for d in glob.glob("/sys/class/power_supply/*"):
        if read(d + "/type") == "Battery" and read(d + "/scope") != "Device" and read(d + "/capacity"):
            out["battery"] = int(read(d + "/capacity"))
            out["charging"] = read(d + "/status") in ("Charging", "Full", "Not charging")
    for d in glob.glob("/sys/class/hwmon/*"):
        name = read(d + "/name")
        temp = read(d + "/temp1_input")
        if name in ("k10temp", "amdgpu") and temp:
            out["cpu_temp" if name == "k10temp" else "gpu_temp"] = round(int(temp) / 1000)
        if name == "steamdeck_hwmon" and read(d + "/fan1_input"):
            out["fan"] = int(read(d + "/fan1_input"))
    gpu = next(iter(glob.glob("/sys/class/drm/card*/device/gpu_busy_percent")), "")
    out["gpu"] = int(read(gpu) or 0) if gpu else 0
    mem = dict(re.findall(r"(\w+):\s+(\d+)", read("/proc/meminfo")))
    out["mem_total"] = int(mem["MemTotal"]) * 1024
    out["mem_used"] = out["mem_total"] - int(mem["MemAvailable"]) * 1024
    disk = shutil.disk_usage(HOME)
    out["disk_total"], out["disk_free"] = disk.total, disk.free
    out.update(wifi())
    warn = []
    if out["battery"] is not None and out["battery"] <= 15 and not out["charging"]:
        warn.append(f"Заряд {out['battery']}%: подключите зарядку")
    hot = max(out.get("cpu_temp", 0), out.get("gpu_temp", 0))
    if hot >= 92:
        warn.append(f"Deck перегревается: {hot}°")
    if disk.free < 10_000_000_000:
        warn.append("На Deck осталось меньше 10 ГБ")
    if out["signal"] is not None and out["signal"] < -75:
        warn.append("Слабый сигнал Wi-Fi на Deck")
    out["warnings"] = warn
    return out


def wifi():
    """Сигнал в dBm и скорость соединения Deck с роутером."""
    out = {"signal": None, "rate": None}
    for line in read("/proc/net/wireless").splitlines()[2:]:
        dev, _, rest = line.strip().partition(":")
        level = float(rest.split()[2])
        out["signal"] = int(level if level < 0 else level - 256)
        try:
            r = subprocess.run(["iw", "dev", dev, "link"], capture_output=True, text=True, timeout=2)
            m = re.search(r"tx bitrate: ([\d.]+)", r.stdout)
            out["rate"] = round(float(m[1])) if m else None
        except (OSError, subprocess.SubprocessError):
            pass
        break
    return out


# ---- игры ----

TOOLS = re.compile(r"^(Proton|Steam Linux Runtime|Steamworks|SteamVR|Lossless Scaling$)")


def shortcuts(path):
    try:
        with open(path, "rb") as f:
            return parse_shortcuts(f.read())
    except (OSError, ValueError, struct.error):
        return []


def parse_shortcuts(b):
    """Двоичный shortcuts.vdf: сторонние программы в библиотеке. Непонятный файл вызывает ошибку."""
    pos = 0

    def cstr():
        nonlocal pos
        end = b.index(b"\0", pos)
        s = b[pos:end].decode("utf-8", "replace")
        pos = end + 1
        return s

    def obj():
        nonlocal pos
        out = {}
        while pos < len(b):
            kind = b[pos]
            pos += 1
            if kind == 8:
                break
            key = cstr().lower()
            if kind == 0:
                out[key] = obj()
            elif kind == 1:
                out[key] = cstr()
            elif kind == 2:
                out[key] = struct.unpack_from("<I", b, pos)[0]
                pos += 4
            else:
                raise ValueError("неизвестный тип")
        return out

    data = obj()
    if b and "shortcuts" not in data:
        raise ValueError("неизвестный формат")
    return [x for x in data.get("shortcuts", {}).values() if isinstance(x, dict)]


def account_dir():
    """Папка userdata текущего аккаунта: в ней Steam последним обновлял настройки."""
    users = [d for d in glob.glob(STEAM + "/userdata/*") if os.path.isfile(d + "/config/localconfig.vdf")]
    return max(users, key=lambda d: os.path.getmtime(d + "/config/localconfig.vdf")) if users else None


def games():
    """{id: {name, played, art}}; id подходит для steam://rungameid/."""
    libs = re.findall(r'"path"\s+"([^"]+)"', read(STEAM + "/steamapps/libraryfolders.vdf")) or [STEAM]
    found = {}
    for lib in libs:
        for f in glob.glob(glob.escape(lib) + "/steamapps/appmanifest_*.acf"):
            v = dict(re.findall(r'^\t"(\w+)"\s+"([^"]*)"', read(f), re.M))
            name, appid = v.get("name", ""), v.get("appid", "")
            if not appid.isdigit() or not int(v.get("StateFlags", 0)) & 4 or TOOLS.match(name):
                continue
            base = f"{STEAM}/appcache/librarycache/{appid}"
            art = next((p for n in ("library_600x900.jpg", "library_capsule.jpg", "library_header.jpg", "header.jpg")
                        for p in glob.glob(f"{base}/**/{n}", recursive=True)), None)
            found[appid] = {"name": name, "played": int(v.get("LastPlayed", 0)), "art": art}
    # Ярлыки берём только у текущего аккаунта: чужие Steam не запустит.
    account = account_dir()
    if account:
        f = account + "/config/shortcuts.vdf"
        for s in shortcuts(f):
            appid = s.get("appid", 0)
            if not appid or s.get("ishidden"):
                continue
            art = next(iter(glob.glob(f"{glob.escape(os.path.dirname(f))}/grid/{appid}p.*")), None)
            found[str(appid << 32 | 0x02000000)] = {
                "name": s.get("appname", "?"), "played": int(s.get("lastplaytime", 0)), "art": art}
    return found


# ---- файлы ----

HIDDEN = {"homebrew"}  # там лежит ключ доступа самого плагина


def roots():
    out = {"Домашняя папка": HOME}
    media = f"/run/media/{os.path.basename(HOME)}"
    for d in sorted(os.listdir(media)) if os.path.isdir(media) else []:
        if os.path.ismount(os.path.join(media, d)):
            out[d] = os.path.join(media, d)
    return out


def resolve(path):
    """Проверяет, что путь внутри разрешённых папок, без скрытых файлов и без выхода по ссылкам."""
    real = os.path.realpath(path)
    for root in roots().values():
        base = os.path.realpath(root)
        if real == base:
            return real
        if real.startswith(base + "/"):
            parts = real[len(base) + 1:].split("/")
            if any(p.startswith(".") for p in parts) or (base == os.path.realpath(HOME) and parts[0] in HIDDEN):
                break
            return real
    raise ValueError("Эта папка недоступна")


def list_dir(path):
    if not path:
        return {"path": "", "parent": None, "items": [
            {"name": n, "path": p, "dir": True} for n, p in roots().items()]}
    real = resolve(path)
    items = []
    try:
        entries = list(os.scandir(real))
    except OSError as e:
        raise DesktopError(f"Не удалось открыть папку: {e.strerror}")
    for e in entries:
        try:
            resolve(e.path)
            st = e.stat()
        except (ValueError, OSError):
            continue
        if e.name.startswith("."):
            continue
        items.append({"name": e.name, "path": e.path, "dir": e.is_dir(), "size": st.st_size, "time": int(st.st_mtime)})
    items.sort(key=lambda i: (not i["dir"], i["name"].lower()))
    top = real in map(os.path.realpath, roots().values())
    return {"path": real, "name": os.path.basename(real), "parent": "" if top else os.path.dirname(real),
            "items": items[:1000], "more": len(items) > 1000}


# ---- экран, ссылки, питание ----

def screenshot():
    os.makedirs(SHOTS, exist_ok=True)
    path = os.path.join(SHOTS, time.strftime("phone-%Y-%m-%d_%H-%M-%S") + f"-{os.urandom(2).hex()}.png")
    capture(path)
    return path


def capture(path):
    if desktop.kde():
        cmd = ["systemd-run", "--user", "--wait", "--collect", "-q", "spectacle", "-b", "-n", "-f", "-o", path]
        env = None
    else:
        cmd = ["gamescopectl", "screenshot", path]
        env = {**os.environ, "GAMESCOPE_WAYLAND_DISPLAY": "gamescope-0"}
    try:
        subprocess.run(cmd, env=env, capture_output=True, timeout=15)
    except subprocess.TimeoutExpired:
        pass
    end, last = time.monotonic() + 6, -1
    while time.monotonic() < end:  # gamescope пишет файл уже после ответа
        size = os.path.getsize(path) if os.path.exists(path) else 0
        if size and size == last:
            with open(path, "rb") as f:
                f.seek(-8, 2)
                if f.read() == b"IEND\xaeB`\x82":
                    return
        last = size
        time.sleep(0.04)
    raise DesktopError("Не удалось сделать снимок экрана")


def clean_url(url):
    url = str(url).strip()
    if not re.match(r"^[a-z][a-z0-9+.-]*:", url, re.I) or re.match(r"^[\w.-]+:\d", url):
        url = "https://" + url
    if not re.match(r"^https?://[^\s/]+\S*$", url, re.I) or len(url) > 4000:
        raise ValueError("Это не похоже на ссылку")
    return url


def open_url(url, steam):
    url = clean_url(url)
    if desktop.kde():
        subprocess.run(["systemd-run", "--user", "--collect", "-q", "xdg-open", url],
                       capture_output=True, timeout=10, check=True)
    else:
        steam("url", "steam://openurl/" + url)


def power(action, steam):
    if action not in ("suspend", "restart", "shutdown"):
        raise ValueError("Неизвестное действие")
    if not desktop.kde():
        return steam(action)
    if action == "suspend":
        base = "org.kde.Solid.PowerManagement"
        desktop.bus_call(base, "/org/kde/Solid/PowerManagement/Actions/SuspendSession",
                         base + ".Actions.SuspendSession", "suspendToRam")
    else:
        try:
            import dbus
            bus = dbus.bus.BusConnection(os.environ["DBUS_SESSION_BUS_ADDRESS"])
            bus.start_service_by_name("org.kde.Shutdown")
            bus.close()
        except Exception as e:
            raise DesktopError(f"KDE не отвечает: {e}")
        desktop.bus_call("org.kde.Shutdown", "/Shutdown", "org.kde.Shutdown",
                         "logoutAndReboot" if action == "restart" else "logoutAndShutdown")
