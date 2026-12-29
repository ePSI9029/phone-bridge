"""Что занимает место: игры, папки и остатки удалённых игр."""
import glob
import os
import re
import shutil
import subprocess
import threading
import time

import deck
import extra
from desktop import DesktopError

BIG = 500_000_000
KINDS = {"shader": "steamapps/shadercache", "compat": "steamapps/compatdata", "common": "steamapps/common"}
_lock = threading.Lock()
_du = {"time": 0, "busy": False, "folders": [], "left": {}}


def libraries():
    return re.findall(r'"path"\s+"([^"]+)"', deck.read(deck.STEAM + "/steamapps/libraryfolders.vdf"))


def installed():
    """Все известные id и папки игр. Если хоть что-то не читается, считать остатки нельзя."""
    libs = libraries()
    if not libs or not all(os.path.isdir(p + "/steamapps") for p in libs):
        raise DesktopError("Не все библиотеки Steam доступны: вставьте карту памяти")
    ids, dirs, games = {"0"}, set(), []
    for lib in libs:
        for f in glob.glob(glob.escape(lib) + "/steamapps/appmanifest_*.acf"):
            v = dict(re.findall(r'^\t"(\w+)"\s+"([^"]*)"', deck.read(f), re.M))
            if not v.get("appid") or not v.get("installdir"):
                raise DesktopError("Не удалось прочитать список игр Steam")
            ids.add(v["appid"])
            dirs.add(v["installdir"].lower())
            if not deck.TOOLS.match(v.get("name", "")):
                games.append({"id": v["appid"], "name": v.get("name", ""), "size": int(v.get("SizeOnDisk", 0))})
    for f in glob.glob(deck.STEAM + "/userdata/*/config/shortcuts.vdf"):
        try:
            with open(f, "rb") as h:
                ids |= {str(s.get("appid", 0)) for s in deck.parse_shortcuts(h.read())}
        except Exception:
            raise DesktopError("Не удалось прочитать список сторонних игр")
    ids |= {str(r["appid"]) for r in extra.running()}
    return ids, dirs, sorted(games, key=lambda g: -g["size"])


def leftovers():
    """{(вид, id): путь} для папок, у которых больше нет игры."""
    ids, dirs, _ = installed()
    out = {}
    for lib in libraries():
        for kind, sub in KINDS.items():
            base = os.path.join(lib, sub)
            for name in os.listdir(base) if os.path.isdir(base) else []:
                path = os.path.join(base, name)
                if os.path.islink(path) or not os.path.isdir(path):
                    continue
                if kind == "common":
                    if name.lower() in dirs or re.match(r"(steam|proton)", name, re.I):
                        continue
                elif not name.isdigit() or name in ids:
                    continue
                out[(kind, name)] = path
    return out


def du(*args):
    r = subprocess.run(["nice", "-n", "15", "du", "-xk", *args], capture_output=True, text=True, timeout=300,
                       errors="surrogateescape")
    return {p: int(n) * 1024 for n, _, p in (line.partition("\t") for line in r.stdout.splitlines())}


def big_folders(sizes, root):
    """Непересекающийся список: из папки вычитаются крупные вложенные, показанные отдельно."""
    own = {p: n for p, n in sizes.items() if n >= BIG and p != root}
    for p in sorted(own, key=lambda p: -p.count("/")):  # от вложенных к верхним
        shown = sizes[p]
        if own[p] < BIG:  # остаток мелкий: сама папка не показывается, он остаётся у родителя
            shown, own[p] = sizes[p] - own[p], 0
        up = os.path.dirname(p)
        if up in own:
            own[up] -= shown
    return [{"path": os.path.relpath(p, root), "size": n} for p, n in sorted(own.items(), key=lambda x: -x[1]) if n >= BIG]


def scan():
    try:
        folders = big_folders(du("--max-depth=3", deck.HOME), deck.HOME)
        paths = list(leftovers().values())
        left = du("-s", "--", *paths) if paths else {}
        with _lock:
            _du.update(folders=folders, left=left, time=time.time(), error=None)
    except Exception as e:
        with _lock:
            _du.update(time=time.time(), folders=[], left={}, error=str(e) if isinstance(e, DesktopError) else "Не удалось посчитать место")
    finally:
        _du["busy"] = False


def report(names, fresh=False):
    with _lock:
        if not _du["busy"] and (fresh or time.time() - _du["time"] > 900):
            _du["busy"] = True
            threading.Thread(target=scan, daemon=True).start()
        if _du["busy"]:
            return {"busy": True}
        data = dict(_du)
    if data.get("error"):
        raise DesktopError(data["error"])
    items = [{"kind": k, "id": i, "size": data["left"][p]} for (k, i), p in leftovers().items()
             if data["left"].get(p, 0) >= 1_000_000]
    items.sort(key=lambda x: -x["size"])
    known = names([x["id"] for x in items if x["kind"] != "common"])
    for x in items:
        x["name"] = x["id"] if x["kind"] == "common" else known.get(x["id"]) or f"Приложение {x['id']}"
    return {"busy": False, "games": installed()[2], "folders": data["folders"][:20], "left": items}


def remove(kind, ident):
    """Остатки проверяются заново в момент удаления."""
    path = leftovers().get((kind, ident))
    if not path:
        raise ValueError("Эта папка уже удалена или снова нужна игре")
    note = None
    if kind == "common":
        r = subprocess.run(["gio", "trash", "--", path], capture_output=True, text=True, timeout=60)
        if r.returncode:
            raise DesktopError("Не удалось переместить в корзину")
        note = "Папка в корзине. Место освободится, когда вы её очистите."
    else:
        if kind == "compat":
            users = os.path.join(path, "pfx/drive_c/users")
            if os.path.isdir(users) and extra.save_files(ident):
                note = "Сохранения скопированы: " + os.path.basename(
                    extra.pack_saves(ident, f"Приложение {ident}", extra.BACKUPS))
        shutil.rmtree(path)
    _du["left"].pop(path, None)
    return {"note": note or "Удалено"}
