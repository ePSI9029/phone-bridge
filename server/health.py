"""Состояние батареи, накопителя, файловой системы и охлаждения. Только чтение, без root."""
import glob
import json
import os
import re
import shutil
import subprocess
import threading
import time

import extra
import pad
from desktop import DesktopError


def read(path, default=""):
    try:
        with open(path) as f:
            return f.read().strip()
    except OSError:
        return default


def number(path):
    try:
        return int(read(path))
    except ValueError:
        return None


def part(ident, level, **values):
    """level: ok, warn, bad или info (данных нет или судить рано)."""
    return {"id": ident, "level": level, **values}


# ---- батарея ----

def battery_data():
    for d in glob.glob("/sys/class/power_supply/BAT*"):
        for kind in ("charge", "energy"):
            full, design = number(f"{d}/{kind}_full"), number(f"{d}/{kind}_full_design")
            if full and design:
                return {"percent": round(100 * full / design), "cycles": number(d + "/cycle_count") or None}
    return None


def battery(data):
    if not data:
        return part("battery", "info")
    p = data["percent"]
    return part("battery", "ok" if p >= 80 else "warn" if p >= 65 else "bad", percent=min(p, 100), cycles=data["cycles"])


# ---- накопитель ----

def busctl(*args):
    r = subprocess.run(["/usr/bin/busctl", "--system", "--json=short", "--timeout=5", *args], capture_output=True, text=True, timeout=8)
    if r.returncode:
        raise OSError(r.stderr.strip()[:200])
    return json.loads(r.stdout)


def ssd_data():
    """SMART накопителя отдаёт служба UDisks2."""
    name, iface = "org.freedesktop.UDisks2", "org.freedesktop.UDisks2.NVMe.Controller"
    try:
        objects = busctl("call", name, "/" + name.replace(".", "/"), "org.freedesktop.DBus.ObjectManager", "GetManagedObjects")["data"][0]
        path = next(p for p, i in objects.items() if iface in i)
        model = objects[path].get("org.freedesktop.UDisks2.Drive", {}).get("Model", {}).get("data", "")
        attrs = busctl("call", name, path, iface, "SmartGetAttributes", "a{sv}", "0")["data"][0]
        out = {k: v["data"] for k, v in attrs.items()}
        out["warning"] = objects[path][iface].get("SmartCriticalWarning", {}).get("data") or []
        out["hours"] = objects[path][iface].get("SmartPowerOnHours", {}).get("data")
        return {"model": model.strip(), **out}
    except (OSError, ValueError, KeyError, IndexError, StopIteration, subprocess.TimeoutExpired):
        return None


def ssd(d):
    if not d or "percent_used" not in d:
        return part("ssd", "info")
    used, errors = d["percent_used"], d.get("media_errors", 0)
    if d["warning"] or errors or d.get("avail_spare", 100) <= d.get("spare_thresh", 0) or used >= 100:
        level = "bad"
    else:
        level = "warn" if used >= 80 else "ok"
    return part("ssd", level, used=used, errors=errors, model=d["model"], written=round(d.get("total_data_written", 0) / 1e12, 1), hours=d.get("hours"),
                offs=d.get("unsafe_shutdowns"))


# ---- файлы и место ----

def files():
    errors = sum(number(p) or 0 for p in glob.glob("/sys/fs/ext4/*/errors_count"))
    for p in glob.glob("/sys/fs/btrfs/*/devinfo/*/error_stats"):
        errors += sum(int(x) for x in re.findall(r"_errs (\d+)", read(p)))
    return part("files", "bad" if errors else "ok", errors=errors)


def space(home):
    u = shutil.disk_usage(home)
    left = u.free / u.total
    return part("space", "ok" if left > 0.1 else "warn" if left > 0.03 else "bad", free=round(u.free / 1e9), total=round(u.total / 1e9))


# ---- охлаждение ----

def hwmon(name):
    return next((d for d in glob.glob("/sys/class/hwmon/hwmon*") if read(d + "/name") == name), None)


def heat():
    cpu, gpu, deck = hwmon("k10temp"), hwmon("amdgpu"), hwmon("steamdeck_hwmon")
    temps = [number(d + "/temp1_input") or 0 for d in (cpu, gpu) if d]
    return max(temps, default=0) / 1000, number(deck + "/fan1_input") if deck else None


def cooling(samples):
    """Вывод по замерам под нагрузкой: [(секунда, температура, обороты)]."""
    if not samples or samples[-1][2] is None:
        return part("cooling", "info")
    top, fan = max(s[1] for s in samples), max(s[2] for s in samples)
    if fan < 500:  # вентилятор так и не раскрутился
        level = "bad" if top >= 75 else "info"
    else:
        level = "ok" if top < 92 else "warn" if top < 98 else "bad"
    return part("cooling", level, top=round(top), fan=fan, start=round(samples[0][1]))


def load_test(progress, seconds=40):
    """Грузит процессор и следит за температурой и вентилятором. При 98° останавливается сама."""
    code = "import time\nend=time.time()+%d\nwhile time.time()<end: pass" % (seconds + 2)
    procs, samples = [], []
    try:
        procs = [subprocess.Popen(["/usr/bin/nice", "-n", "15", "/usr/bin/python3", "-I", "-c", code]) for _ in range(os.cpu_count() or 4)]
        began = time.monotonic()
        while (t := time.monotonic() - began) < seconds:
            temp, fan = heat()
            samples.append((round(t, 1), temp, fan))
            progress(round(100 * t / seconds), round(temp), fan)
            if temp >= 98:
                break
            time.sleep(1)
    finally:
        for p in procs:
            p.kill()
        for p in procs:
            p.wait()
    return cooling(samples)


class Checks:
    """Отчёт и две проверки по кнопке. Последние результаты и ёмкость батареи по месяцам хранятся в checks.json."""

    def __init__(self, path, ask_steam, steam):
        self.path, self.ask_steam, self.steam = path, ask_steam, steam
        self.lock, self.load, self.reader = threading.Lock(), None, None
        self.saved = {"battery": {}, "cooling": None, "controls": None}
        try:
            with open(path) as f:
                self.saved.update(json.load(f))
        except (OSError, ValueError):
            pass

    def save(self):
        with open(self.path + ".tmp", "w") as f:
            json.dump(self.saved, f)
        os.replace(self.path + ".tmp", self.path)

    def report(self):
        parts = [battery(battery_data()), ssd(ssd_data()), files(), space(os.path.expanduser("~"))]
        percent, month = parts[0].get("percent"), time.strftime("%Y-%m")
        with self.lock:
            if percent and self.saved["battery"].get(month) != percent:
                self.saved["battery"][month] = percent
                self.save()
            first = min(self.saved["battery"], default=None)
        return {"parts": parts, "first": [first, self.saved["battery"][first]] if first and first != month else None,
                "cooling": self.saved["cooling"], "controls": self.saved["controls"]}

    def start(self):
        """Общая проверка перед запуском. Вызывается под self.lock."""
        if self.load or self.reader and not self.reader.stop.is_set():
            raise DesktopError("Проверка уже идёт")
        if extra.running():
            raise DesktopError("Сначала закройте игру")

    def start_cooling(self):
        with self.lock:
            self.start()
            self.load = {"percent": 0}

        def run():
            result = None
            try:
                result = load_test(lambda percent, temp, fan: self.load.update(percent=percent, temp=temp, fan=fan))
            finally:
                with self.lock:
                    self.load = None
                    if result:
                        self.saved["cooling"] = {**result, "time": int(time.time())}
                        self.save()
        threading.Thread(target=run, daemon=True).start()

    def start_pad(self):
        with self.lock:
            self.start()
            # Заставка на Deck перехватывает кнопки, иначе они нажимались бы в меню Steam.
            if not (self.ask_steam("pad", more=":on") or {}).get("ok"):
                raise DesktopError("Проверка кнопок работает только в игровом режиме")
            self.reader = pad.Reader(lambda: self.steam("pad", ":on"), lambda: self.steam("pad", ":off"))

    def view_pad(self):
        reader = self.reader
        if reader and reader.stop.is_set():
            reader = None
        return reader.get() if reader else {"step": "error"}

    def stop_pad(self):
        with self.lock:
            reader, self.reader = self.reader, None
            if not reader:
                return
            reader.stop.set()
            reader.thread.join(2)
            result = reader.test.result()
            # Если закрыли сразу, прошлый результат не затираем.
            if result["buttons"]["level"] != "info":
                self.saved["controls"] = {**result, "time": int(time.time())}
                self.save()
