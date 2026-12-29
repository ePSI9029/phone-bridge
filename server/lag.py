"""«Почему тормозит?»: 10 секунд замеров во время игры и вывод о причине. Права root не нужны."""
import glob
import os
import re
import struct
import subprocess
import threading
import time

import deck
import extra
import frames
from desktop import DesktopError

TICKS = os.sysconf("SC_CLK_TCK")
SELF = os.getpid()
_lock = threading.Lock()


def number(path, scale=1.0):
    try:
        return int(deck.read(path)) / scale
    except ValueError:
        return None


def throttle(card):
    """Почему видеокарта сбросила частоту: (перегрев, мощность). Формат gpu_metrics v2.2 и новее."""
    try:
        with open(card + "/gpu_metrics", "rb") as f:
            d = f.read(256)
        if len(d) < 128 or d[2] != 2 or d[3] < 2:
            return False, False
        bits = struct.unpack_from("<Q", d, 120)[0]
    except OSError:
        return False, False
    if bits == 2**64 - 1:  # датчик не поддерживается
        return False, False
    return bool(bits >> 32 & 0xFFFFFF), bool(bits & 0xFFFF)


def processes():
    """{pid: (родитель, имя, такты процессора)}"""
    out = {}
    for pid in filter(str.isdigit, os.listdir("/proc")):
        s = deck.read(f"/proc/{pid}/stat")
        if ")" in s:
            f = s.rsplit(")", 1)[1].split()
            out[int(pid)] = (int(f[1]), s[s.index("(") + 1:s.rindex(")")], int(f[11]) + int(f[12]))
    return out


def tree(procs, root):
    children = {}
    for pid, p in procs.items():
        children.setdefault(p[0], []).append(pid)
    out, queue = set(), [root]
    while queue:
        pid = queue.pop()
        if pid not in out:
            out.add(pid)
            queue += children.get(pid, [])
    return out


def threads(pids):
    out = {}
    for pid in pids:
        for path in glob.glob(f"/proc/{pid}/task/*/stat"):
            s = deck.read(path)
            if ")" in s:
                f = s.rsplit(")", 1)[1].split()
                out[path] = int(f[11]) + int(f[12])
    return out


def counters():
    """Счётчики ожидания памяти и диска (мкс) и обмена с подкачкой (страницы)."""
    def psi(name, kind):
        m = re.search(rf"^{kind} .*total=(\d+)", deck.read("/proc/pressure/" + name), re.M)
        return int(m[1]) if m else 0
    vm = deck.read("/proc/vmstat")
    return {"mem": psi("memory", "some"), "io": psi("io", "full"),
            "swap": sum(int(x) for x in re.findall(r"^pswp(?:in|out) (\d+)", vm, re.M))}


def fps_limit():
    try:
        r = subprocess.run(["xprop", "-display", ":0", "-root", "GAMESCOPE_FPS_LIMIT"], capture_output=True, text=True, timeout=2)
        m = re.search(r"= (\d+)", r.stdout)
        return int(m[1]) if m else 0
    except (OSError, subprocess.TimeoutExpired):
        return 0


BACKGROUND = {"steamwebhelper": "Steam", "steam": "Steam", "PluginLoader": "Decky Loader"}
SYSTEM = re.compile(r"^(gamescope|Xwayland|mangoapp|pipewire|wireplumber|kworker|ksoftirqd|irq/|kswapd|kcompactd|systemd$)")


def measure(seconds=10):
    games = extra.running()
    if not games:
        raise DesktopError("Сначала запустите игру")
    game = max(games, key=lambda g: -g["seconds"])  # запущенная последней
    card = next((d for d in sorted(glob.glob("/sys/class/drm/card*/device")) if os.path.exists(d + "/gpu_busy_percent")), None)
    if not card:
        raise DesktopError("Датчики видеокарты не найдены")
    hw = next(iter(glob.glob(card + "/hwmon/hwmon*")), "")
    cpu_hw = next((d for d in glob.glob("/sys/class/hwmon/hwmon*") if deck.read(d + "/name") == "k10temp"), "")

    p0 = processes()
    t0, c0, began = threads(tree(p0, game["pid"])), counters(), time.monotonic()
    rec = frames.Frames(game["appid"])
    gpu, watts, clock, temps, hot, limited, n = [], [], [], [], 0, 0, 0
    while time.monotonic() - began < seconds:
        gpu.append(number(card + "/gpu_busy_percent") or 0)
        watts.append(number(hw + "/power1_average", 1e6) or 0)
        clock.append(number(hw + "/freq1_input", 1e6) or 0)
        temps.append(max(number(hw + "/temp1_input", 1000) or 0, number(cpu_hw + "/temp1_input", 1000) or 0))
        a, b = throttle(card)
        hot, limited, n = hot + a, limited + b, n + 1
        time.sleep(0.1)
    span = time.monotonic() - began
    fps = frames.summary(rec.stop(), span)
    p1, c1 = processes(), counters()
    inside = tree(p1, game["pid"])
    if len(inside) < 2:
        raise DesktopError("Игра закрылась во время проверки")
    t1 = threads(inside)
    load = {pid: 100 * (p[2] - p0.get(pid, (0, "", p[2]))[2]) / TICKS / span for pid, p in p1.items()}
    other = {}
    for pid, p in p1.items():
        if pid not in inside and pid != SELF and p[0] != 2 and not SYSTEM.match(p[1]):
            name = BACKGROUND.get(p[1], p[1])
            other[name] = other.get(name, 0) + load[pid]
    shaders = sum(v for k, v in other.items() if k.startswith("fossilize"))
    other = {k: v for k, v in other.items() if not k.startswith("fossilize")}
    top = max(other.items(), key=lambda x: x[1], default=("", 0))
    mem = dict(re.findall(r"^(\w+):\s+(\d+)", deck.read("/proc/meminfo"), re.M))
    levels = [int(x) for x in re.findall(r"(\d+)Mhz", deck.read(card + "/pp_dpm_sclk"), re.I)]
    wifi = deck.wifi() or {}
    return {
        "game": game["name"], "gpu": sum(gpu) / n, "watts": sum(watts) / n, "cap": number(hw + "/power1_cap", 1e6) or 0,
        "clock": sum(clock) / n, "clock_max": max(levels, default=0), "manual": deck.read(card + "/power_dpm_force_performance_level") == "manual",
        "temp": max(temps), "hot": hot / n, "limited": limited / n,
        "thread": max((100 * (v - t0.get(k, v)) / TICKS / span for k, v in t1.items()), default=0),
        "cpu": sum(load.values()) / (os.cpu_count() or 1),
        "free": int(mem.get("MemAvailable", 0)) * 1024, "mem_wait": (c1["mem"] - c0["mem"]) / 1e4 / span,
        "swap": (c1["swap"] - c0["swap"]) * 4096 / span, "io_wait": (c1["io"] - c0["io"]) / 1e4 / span,
        "shaders": shaders, "other": top[0], "other_cpu": top[1], "limit": fps_limit(), "fps": fps, "signal": wifi.get("signal"),
    }


def is_smooth(m):
    return bool(m["fps"]) and m["fps"]["fps"] >= min(m["limit"] or 60, 60) * 0.93 and m["fps"]["jerks"] < 2


def diagnose(m, download=False):
    """Причины по убыванию важности: код и значения для текста. Сами тексты лежат на странице."""
    out = []

    def add(code, *v):
        out.append({"code": code, "v": v})
    if m["hot"] > 0.1 or m["temp"] >= 97:
        add("heat", round(m["temp"]))
    if m["mem_wait"] > 5 or m["swap"] > 8e6 or m["free"] < 6e8:
        add("memory", round(m["free"] / 1e9, 1))
    if m["shaders"] > 50:
        add("shaders")
    if download:
        add("download")
    if m["other_cpu"] > 70:
        add("background", m["other"], round(m["other_cpu"]))
    smooth = is_smooth(m)
    at_cap = m["cap"] and (m["watts"] > m["cap"] * 0.93 or m["limited"] > 0.3 and m["watts"] > m["cap"] * 0.8)
    if at_cap and m["cap"] < 14.5:
        add("tdp", round(m["cap"]))
    elif m["manual"] and m["gpu"] > 85 and m["clock"] < m["clock_max"] * 0.8 and not at_cap:
        add("clock", round(m["clock"]))
    # Полная загрузка сама по себе не беда: если кадры идут в срок, жаловаться не на что.
    if not smooth and m["gpu"] > 90:
        add("gpu", round(m["gpu"]))
    if not smooth and (m["thread"] > 85 or m["cpu"] > 90):
        add("cpu", min(100, round(max(m["thread"], m["cpu"]))))
    if not smooth and at_cap and m["cap"] >= 14.5:
        add("power", round(m["cap"]))
    if m["io_wait"] > 12:
        add("disk")
    if 0 < m["limit"] <= 40:
        add("limit", m["limit"])
    if m["fps"] and m["fps"]["jerks"] >= 2 and not out:
        add("jerks", m["fps"]["jerks"])
    if m["signal"] is not None and m["signal"] <= -75:
        add("wifi")
    return out


def check(ask_steam, seconds=10):
    if not _lock.acquire(blocking=False):
        raise DesktopError("Проверка уже идёт")
    try:
        m = measure(seconds)
        d = ((ask_steam("state") or {}).get("downloads") or {})
        found = diagnose(m, bool(d.get("active")) and not d.get("paused"))
        fps = m["fps"] and {k: round(v) for k, v in m["fps"].items()}
        return {"game": m["game"], "found": found, "smooth": is_smooth(m), "fps": fps, "temp": round(m["temp"]), "gpu": round(m["gpu"]), "thread": min(100, round(m["thread"])),
                "watts": round(m["watts"], 1), "cap": round(m["cap"]), "free": m["free"]}
    finally:
        _lock.release()
